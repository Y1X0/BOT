import type { Telegraf } from 'telegraf';
import type { BotContext } from '../../core/context';
import type { Plugin } from '../../core/plugin';
import { createLogger } from '../../core/logger';
import { isBotOwner } from '../../utils/permissions';
import {
  MAX_WINDOW_SEC,
  TELEGRAM_LINK_REGEX,
  formatCallInspectMessage,
  inspectTargetInput,
  isValidWindowSec,
} from './analyzer';
import { runGithubCapture } from './ghCapture';

const log = createLogger('plugin:callinspect');
const owner = (ctx: BotContext): boolean => !!ctx.from && isBotOwner(ctx.from.id);

const USAGE = `الاستعمال: /call_inspect <رابط_تيليجرام | IP:PORT> [مدة_بالثواني ≤ ${MAX_WINDOW_SEC}]`;

/** Parse "/call_inspect <target> [window]" → target + window, or an error message. */
export function parseCallInspectArgs(
  text: string,
): { target: string; windowSec: number } | { error: string } {
  const argsStr = text.replace(/^\/call_inspect(?:@\S+)?\s*/i, '').trim();
  if (!argsStr) return { error: USAGE };

  const parts = argsStr.split(/\s+/);
  if (parts.length >= 2 && TELEGRAM_LINK_REGEX.test(parts[0])) {
    const win = Number(parts[1]);
    if (!isValidWindowSec(win)) {
      return { error: `NOT_AVAILABLE: مدة الفحص غير صالحة (بين 0 و${MAX_WINDOW_SEC} ثوانٍ).` };
    }
    return { target: parts[0], windowSec: win };
  }
  // IP:PORT [win] is parsed inside inspectTargetInput.
  return { target: argsStr, windowSec: 2.0 };
}

/**
 * Owner-only diagnostics for the bot's OWN voice-chat connection:
 * is a group call active, which Telegram server the local media worker talks to,
 * and media metrics when measured. Never reports remote participants' addresses
 * (group calls are relayed via Telegram servers).
 */
export const callInspectPlugin: Plugin = {
  name: 'callinspect',
  description: 'Owner-only group-call diagnostics (MTProto state + local media-worker endpoint)',
  commands: [
    { command: 'call_inspect', description: '📡 فحص حالة الكول واتصال المساعد (مالك)', staffOnly: true },
  ],

  register(bot: Telegraf<BotContext>) {
    bot.command('call_inspect', async (ctx) => {
      if (!owner(ctx)) return;
      if (!ctx.chat) return;

      const parsed = parseCallInspectArgs(ctx.message.text ?? '');
      if ('error' in parsed) {
        await ctx.reply(parsed.error).catch(() => undefined);
        return;
      }

      const sent = await ctx.reply('⏳ جاري فحص الكول…').catch(() => undefined);
      if (!sent) return;
      const chatId = ctx.chat.id;

      // Two stages in one command, edited progressively:
      //  1) Render inspect (call state + local media) — fast.
      //  2) GitHub Actions packet capture → remote media endpoint — a few minutes.
      const edit = (text: string) =>
        ctx.telegram.editMessageText(chatId, sent.message_id, undefined, text).catch(() => undefined);

      void (async () => {
        let baseText = '⚠️ تعذّر تنفيذ الفحص.';
        try {
          const res = await inspectTargetInput(parsed.target, parsed.windowSec, undefined, ctx.chat!.id);
          baseText = formatCallInspectMessage(res);
        } catch (err) {
          log.error({ err }, 'call_inspect render stage failed');
          await edit(baseText);
          return;
        }

        // Remote capture is OFF unless explicitly enabled, because it joins the
        // call from GitHub Actions using a Telegram session. If that session is
        // the SAME account as the live streamer, Telegram invalidates it
        // (AUTH_KEY_DUPLICATED) — it must be a SEPARATE dedicated account.
        // Enable only after setting that up: CAPTURE_ENABLED=true + GH_TOKEN +
        // a distinct Actions SESSION_STRING secret.
        if (process.env.CAPTURE_ENABLED !== 'true' || !process.env.GH_TOKEN) {
          await edit(
            `${baseText}\n\n[ العنوان البعيد ]\n` +
              '• الالتقاط التلقائي متوقف. يحتاج حساب تيليجرام مخصّص (غير حساب البث)\n' +
              '  ثم CAPTURE_ENABLED=true و GH_TOKEN. والنتيجة تبقى عنوان سيرفر تيليجرام.',
          );
          return;
        }

        await edit(`${baseText}\n\n[ العنوان البعيد ]\n⏳ جاري الالتقاط عبر GitHub Actions… (قد ياخد 2–3 دقائق)`);

        const cap = await runGithubCapture(parsed.target, parsed.windowSec);
        let tail: string;
        if (cap.status === 'done' && cap.CALL_MEDIA_IP && cap.CALL_MEDIA_IP !== 'NOT_AVAILABLE') {
          tail =
            `• CALL_MEDIA_IP : ${cap.CALL_MEDIA_IP}\n` +
            `• النوع         : ${cap.endpoint_kind ?? 'TELEGRAM_MEDIA_SERVER'} (سيرفر تيليجرام، ليس مشاركاً)\n` +
            `• حزم ملتقطة    : ${cap.packets_matched ?? 0}`;
        } else if (cap.status === 'done') {
          tail = `• CALL_MEDIA_IP : NOT_AVAILABLE\n• ${cap.note ?? 'لم يُلتقط عنوان خلال النافذة'}`;
        } else {
          tail = `• تعذّر الالتقاط (${cap.status})${cap.note ? ` — ${cap.note}` : ''}`;
        }
        await edit(`${baseText}\n\n[ العنوان البعيد — Actions ]\n${tail}`);
      })();
    });
  },
};
