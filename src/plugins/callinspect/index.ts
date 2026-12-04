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
import { runGithubCapture, runCaptureViaCallback, type CaptureResult } from './ghCapture';

function formatCaptureMessage(target: string, cap: CaptureResult): string {
  const lines = [`[ /call_inspect — ${target} ]`, ''];
  if (cap.status === 'done' && cap.CALL_MEDIA_IP && cap.CALL_MEDIA_IP !== 'NOT_AVAILABLE') {
    lines.push(
      'حالة المكالمة : نشطة ✅ (المساعد انضم والتقط وسائط)',
      '',
      '[ عنوان مسار الصوت ]',
      `• CALL_MEDIA_IP : ${cap.CALL_MEDIA_IP}`,
      `• النوع         : ${cap.endpoint_kind ?? 'TELEGRAM_MEDIA_SERVER'} — سيرفر تيليجرام، ليس عنوان أي مشارك`,
      `• نطاق تيليجرام : ${cap.telegram_cidr ?? 'NOT_AVAILABLE'}`,
      `• حزم ملتقطة    : ${cap.packets_matched ?? 0}`,
      '',
      '[ قياسات حقيقية من الكول (استقبال حساب الالتقاط) ]',
      `• Bitrate وارد  : ${cap.incoming_bitrate_kbps ?? 'NOT_AVAILABLE'} kbps`,
      `• Jitter الوصول : ${cap.incoming_jitter_ms ?? 'NOT_AVAILABLE'} ms`,
      `• معدّل الحزم   : ${cap.incoming_pps ?? 'NOT_AVAILABLE'} pps`,
      `• Real Media Packet Loss : NOT_AVAILABLE (مشفّر — لا أرقام تسلسل)`,
    );
  } else if (cap.status === 'done') {
    lines.push(
      'حالة المكالمة : لم تُرصد وسائط',
      '• CALL_MEDIA_IP : NOT_AVAILABLE',
      `• ${cap.note ?? 'تأكد أن الكول مفتوح والمساعد عضو بالقروب'}`,
    );
  } else {
    const why =
      cap.status === 'not_configured'
        ? 'GH_TOKEN غير مضبوط'
        : cap.status === 'timeout'
          ? 'انتهت المهلة بانتظار Actions'
          : cap.status === 'dispatch_failed'
            ? `فشل تشغيل Actions${cap.error ? ` (${cap.error})` : ''}`
            : cap.status === 'no_artifact'
              ? 'انتهى التشغيل بدون نتيجة'
              : `خطأ${cap.error ? ` (${cap.error})` : ''}`;
    lines.push(`⚠️ تعذّر الالتقاط: ${why}`);
    if (cap.runUrl) lines.push(`السجل: ${cap.runUrl}`);
  }
  return lines.join('\n');
}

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

      const captureOn = process.env.CAPTURE_ENABLED === 'true' && Boolean(process.env.GH_TOKEN);

      void (async () => {
        // When capture is ON, the capture session (SESSION_STRING1) joins the
        // call and measures everything, so the Render stage must NOT also join
        // the same call with the same account (that collides). So: capture-only.
        if (captureOn) {
          await edit(
            `[ /call_inspect — ${parsed.target} ]\n⏳ المساعد بينضم للكول ويلتقط العنوان عبر GitHub Actions… (2–3 دقائق)`,
          );
          // Prefer the callback path (Actions POSTs the result to us) when the
          // bot's public URL is known; otherwise fall back to artifact polling.
          const botUrl = process.env.RENDER_EXTERNAL_URL || process.env.PUBLIC_URL || '';
          const cap = botUrl
            ? await runCaptureViaCallback(parsed.target, parsed.windowSec, botUrl)
            : await runGithubCapture(parsed.target, parsed.windowSec);
          await edit(formatCaptureMessage(parsed.target, cap));
          return;
        }

        // Capture off → Render-only (call state + local media), with autojoin.
        try {
          const res = await inspectTargetInput(parsed.target, parsed.windowSec, undefined, ctx.chat!.id);
          await edit(
            `${formatCallInspectMessage(res)}\n\n[ العنوان البعيد ]\n` +
              '• الالتقاط التلقائي متوقف (CAPTURE_ENABLED=true + GH_TOKEN لتفعيله).',
          );
        } catch (err) {
          log.error({ err }, 'call_inspect render stage failed');
          await edit('⚠️ تعذّر تنفيذ الفحص.');
        }
      })();
    });
  },
};
