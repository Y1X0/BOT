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

      // Don't block the update handler: the Python run can take up to ~55s.
      // Pass the current chat so the streamer can autojoin its call before
      // inspecting (so the ntgcalls worker exists), then leave.
      void inspectTargetInput(parsed.target, parsed.windowSec, undefined, ctx.chat.id)
        .then((res) =>
          ctx.telegram
            .editMessageText(chatId, sent.message_id, undefined, formatCallInspectMessage(res))
            .catch(() => undefined),
        )
        .catch(async (err) => {
          log.error({ err }, 'call_inspect failed');
          await ctx.telegram
            .editMessageText(chatId, sent.message_id, undefined, '⚠️ تعذّر تنفيذ الفحص.')
            .catch(() => undefined);
        });
    });
  },
};
