import type { Telegraf } from 'telegraf';
import { message } from 'telegraf/filters';
import type { BotContext } from '../../core/context';
import type { Plugin } from '../../core/plugin';
import { isBotOwner } from '../../utils/permissions';
import { createLogger } from '../../core/logger';

/**
 * /gensession — owner-only, phone-based SESSION_STRING generator, driven THROUGH
 * this one management bot (no separate bot). The actual Telegram user login runs
 * on the streamer service (Pyrogram); this command just relays the owner's phone
 * / login code / 2FA password to it over the existing HTTP API and shows the
 * resulting SESSION_STRING.
 *
 * Safety: owner-only AND private-chat-only (so a login code is never typed in a
 * group), and the HTTP call carries the shared STREAMER_TOKEN. This generates a
 * session for the OWNER's OWN account — never a tool to collect others' codes.
 */
const log = createLogger('plugin:sessiongen');

const STREAMER_URL = (process.env.STREAMER_URL || '').replace(/\/+$/, '');
const STREAMER_TOKEN = process.env.STREAMER_TOKEN || '';

// Owner ids currently mid-flow (so the text handler only intercepts their
// messages while a generation is active). In-memory is fine: a single bot
// instance, and an interrupted flow is simply restarted with /gensession.
const active = new Set<number>();

const esc = (s: string): string =>
  String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

const isOwner = (ctx: BotContext): boolean => !!ctx.from && isBotOwner(ctx.from.id);
const isPrivate = (ctx: BotContext): boolean => ctx.chat?.type === 'private';

interface SgResult {
  ok: boolean;
  step?: string; // phone | code | password | done | idle
  message?: string;
  session?: string;
  name?: string;
  var?: string; // env var the session belongs in (SESSION_STRING | TG_STRING_SESSION)
  error?: string;
}

async function sg(path: string, body: Record<string, unknown>): Promise<SgResult | null> {
  if (!STREAMER_URL) return null;
  try {
    const c = new AbortController();
    const t = setTimeout(() => c.abort(), 45000);
    const res = await fetch(`${STREAMER_URL}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(STREAMER_TOKEN ? { 'X-Token': STREAMER_TOKEN } : {}) },
      body: JSON.stringify(body),
      signal: c.signal,
    }).finally(() => clearTimeout(t));
    return (await res.json().catch(() => null)) as SgResult | null;
  } catch (err) {
    log.warn({ err, path }, 'sessiongen streamer call failed');
    return null;
  }
}

const UNREACHABLE =
  '⚠️ تعذّر الوصول لخدمة المساعد. تأكّد إنها شغّالة (غير موقوفة) وإن STREAMER_URL/STREAMER_TOKEN مضبوطين، وأعد المحاولة.';

async function deliverResult(ctx: BotContext, r: SgResult | null): Promise<void> {
  const uid = ctx.from?.id;
  if (!r) {
    if (uid) active.delete(uid);
    await ctx.reply(UNREACHABLE).catch(() => undefined);
    return;
  }
  if (r.step === 'done' && r.session) {
    if (uid) active.delete(uid);
    const varName = r.var || 'SESSION_STRING';
    const body =
      `✅ ${esc(r.name || 'تم تسجيل الدخول')}\n\n` +
      `انسخ السطر التالي كامل — هو قيمة <code>${esc(varName)}</code>:\n\n` +
      `<code>${esc(r.session)}</code>\n\n` +
      '⚠️ هذا مفتاح وصول كامل لحسابك. بعد ما تنسخه أو تبعتهولي لأحدّثه، <b>احذف هالرسالة فوراً</b>.';
    await ctx.reply(body, { parse_mode: 'HTML' }).catch(() => undefined);
    return;
  }
  if (r.step === 'idle' || r.ok === false) {
    if (uid) active.delete(uid);
  }
  await ctx.reply(r.message || 'تعذّرت العملية. أعد /gensession.').catch(() => undefined);
}

export const sessionGenPlugin: Plugin = {
  name: 'sessiongen',
  description: 'Owner-only phone-based SESSION_STRING generator (relayed to the streamer)',
  commands: [
    {
      command: 'gensession',
      description: '🔐 توليد جلسة المساعد من التلفون — /gensession (صوت) أو /gensession telethon (لفحص الكول) (مالك)',
      staffOnly: true,
    },
  ],

  register(bot: Telegraf<BotContext>) {
    bot.command('gensession', async (ctx) => {
      if (!isOwner(ctx)) return;
      if (!isPrivate(ctx)) {
        await ctx.reply('🔒 لأمان حسابك، شغّل /gensession بمحادثة خاصة مع البوت — مش بمجموعة.').catch(() => undefined);
        return;
      }
      if (!STREAMER_URL) {
        await ctx.reply(UNREACHABLE).catch(() => undefined);
        return;
      }
      const uid = ctx.from!.id;
      // "/gensession telethon" → TG_STRING_SESSION (for /call_inspect); default → SESSION_STRING.
      const arg = (ctx.message.text || '').trim().split(/\s+/)[1]?.toLowerCase() || '';
      const kind = arg.startsWith('tele') ? 'telethon' : 'pyrogram';
      active.add(uid);
      const r = await sg('/sessiongen/start', { uid, kind });
      await deliverResult(ctx, r);
    });

    bot.command('cancel', async (ctx, next) => {
      const uid = ctx.from?.id;
      if (!uid || !active.has(uid)) return next();
      active.delete(uid);
      await sg('/sessiongen/cancel', { uid });
      await ctx.reply('تم إلغاء توليد السيشن.').catch(() => undefined);
    });

    // Capture the owner's phone / code / password ONLY while a flow is active and
    // only in private chat. Otherwise pass through to other handlers untouched.
    bot.on(message('text'), async (ctx, next) => {
      const uid = ctx.from?.id;
      if (!uid || !active.has(uid) || !isPrivate(ctx)) return next();
      const text = (ctx.message.text || '').trim();
      if (!text || text.startsWith('/')) return next();
      const r = await sg('/sessiongen/submit', { uid, value: text });
      await deliverResult(ctx, r);
    });
  },
};
