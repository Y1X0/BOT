import type { MiddlewareFn } from 'telegraf';
import type { BotContext } from '../core/context';
import { matchFilter } from '../services/filters.service';
import { containsBadword } from '../services/badwords';
import { addWarning } from '../services/moderation.service';
import { logAction } from '../services/moderation.service';
import { deleteMessage, muteUser, applyWarnAction } from '../utils/moderation-actions';
import { displayName } from '../utils/format';
import { classifyImage, type NsfwResult } from '../services/nsfw';
import { createLogger } from '../core/logger';

const log = createLogger('antispam-mw');

/** Sliding window of recent message timestamps + last text, per user+chat. */
interface FloodState {
  timestamps: number[];
  lastText?: string;
  repeatCount: number;
  lastWarnAt?: number; // throttle anti-flood warnings so they don't spam
}
const floodMap = new Map<string, FloodState>();
const WARN_COOLDOWN_MS = 15_000;

setInterval(() => {
  const cutoff = Date.now() - 60_000;
  for (const [key, state] of floodMap) {
    state.timestamps = state.timestamps.filter((t) => t > cutoff);
    if (state.timestamps.length === 0) floodMap.delete(key);
  }
}, 60_000).unref?.();

const URL_REGEX = /(https?:\/\/|www\.|t\.me\/|telegram\.me\/)/i;

/**
 * Anti-spam pipeline. Runs before command handling for group text messages.
 * Skips staff. Enforces (in order): banned words, anti-link, flood/repeat.
 * Returns early (dropping the update) when it takes a moderation action.
 */
export const antispamMiddleware: MiddlewareFn<BotContext> = async (ctx, next) => {
  const chat = ctx.chat;
  const from = ctx.from;
  const settings = ctx.state.settings;
  const t = ctx.state.t!;

  if (
    !chat ||
    !from ||
    !settings ||
    (chat.type !== 'group' && chat.type !== 'supergroup')
  ) {
    return next();
  }

  if (from.is_bot) return next();

  // Handle both fresh messages AND edits: editing is a common evasion (post
  // something clean, then edit it into porn/spam/a link after it's been seen),
  // so the text/link/word checks below must see the edited content too.
  const msg = (ctx.message ?? ctx.editedMessage) as Record<string, unknown> | undefined;
  const text = (msg as { text?: string; caption?: string } | undefined)?.text
    ?? (msg as { caption?: string } | undefined)?.caption;

  // Exempt members (💎 vip and up) skip all automatic protection — words,
  // flood and links alike.
  if (ctx.state.isExempt) return next();

  // --- EDIT-GUARD: an edit by a non-staff member -----------------------------
  // When enabled, any edited message is deleted outright and we announce only
  // WHO edited — never the old or new content. When disabled, we let the edit
  // fall through so the word/link/nsfw filters below still inspect it.
  if (ctx.editedMessage) {
    if ((settings as { deleteEditedEnabled?: boolean }).deleteEditedEnabled) {
      const ok = await deleteMessage(ctx);
      await logAction(chat.id, 'edit_delete', ctx.botInfo?.id ?? 0, from.id, 'edited');
      if (ok) await ctx.reply(`✏️ قام ${displayName(from)} بتعديل رسالته — تم حذفها.`).catch(() => undefined);
      return; // handled
    }
  }

  // 0) Profanity/insult filter (opt-in, independent of antispamEnabled).
  if ((settings as { badwordsEnabled?: boolean }).badwordsEnabled && text && containsBadword(text)) {
    await deleteMessage(ctx);
    await handleWarn(ctx, from, settings, t, 'insult');
    await ctx.reply('🚫 يُمنع السب والشتم والألفاظ المسيئة في المجموعة.').catch(() => undefined);
    return; // handled
  }

  if (!settings.antispamEnabled) return next();

  // 1) Banned words filter.
  if (settings.filtersEnabled && text) {
    const hit = await matchFilter(chat.id, text);
    if (hit) {
      await deleteMessage(ctx);
      if (hit.action === 'warn') {
        await handleWarn(ctx, from, settings, t, 'banned word');
      } else if (hit.action === 'mute') {
        const oneHour = Math.floor(Date.now() / 1000) + 3600;
        await muteUser(ctx, from.id, oneHour);
      }
      await ctx.reply(t('mod.filter_hit')).catch(() => undefined);
      return; // handled
    }
  }

  // 2) Anti-link.
  if (settings.antiLinkEnabled && text && URL_REGEX.test(text)) {
    await deleteMessage(ctx);
    await ctx.reply(t('mod.antilink')).catch(() => undefined);
    return;
  }

  // 3) Anti-forward.
  if (
    settings.antiForwardEnabled &&
    (msg as { forward_origin?: unknown } | undefined)?.forward_origin
  ) {
    await deleteMessage(ctx);
    return;
  }

  // 3b) Long-text / copypasta guard: delete walls of pasted text from members.
  if ((settings as { lockLongText?: boolean }).lockLongText && text) {
    const max = Math.max(50, (settings as { maxTextLen?: number }).maxTextLen || 1200);
    if (text.length > max) {
      await deleteMessage(ctx);
      await logAction(chat.id, 'longtext_delete', ctx.botInfo?.id ?? 0, from.id, `${text.length} chars`);
      if (guardWarnOk(chat.id, from.id)) {
        await ctx.reply(`✂️ تم حذف رسالة طويلة من ${displayName(from)} (أطول من ${max} حرف).`).catch(() => undefined);
      }
      return; // handled
    }
  }

  // 3c) NSFW image guard: score images/stickers with an external classifier and
  // delete the explicit ones. Runs in the BACKGROUND (never blocks the pipeline)
  // and is fail-open — a classifier outage never deletes normal images.
  if ((settings as { nsfwGuardEnabled?: boolean }).nsfwGuardEnabled && msg) {
    const fileId = nsfwFileIdOf(msg);
    if (fileId) {
      void (async () => {
        const verdict = await classifyTelegramFile(ctx, fileId);
        if (verdict?.nsfw) {
          const ok = await deleteMessage(ctx);
          await logAction(chat.id, 'nsfw_delete', ctx.botInfo?.id ?? 0, from.id, `score=${verdict.score.toFixed(2)}`);
          if (ok && guardWarnOk(chat.id, from.id)) {
            await ctx.reply(`🔞 تم حذف محتوى غير لائق من ${displayName(from)}.`).catch(() => undefined);
          }
        }
      })();
    }
  }

  // 4) Flood + repeated-message detection (fresh messages only, never edits).
  if (settings.floodEnabled && !ctx.editedMessage) {
    const key = `${chat.id}:${from.id}`;
    const now = Date.now();
    const windowMs = settings.floodWindowSec * 1000;
    const state = floodMap.get(key) ?? { timestamps: [], repeatCount: 0 };

    state.timestamps = state.timestamps.filter((ts) => now - ts < windowMs);
    state.timestamps.push(now);

    if (text && text === state.lastText) {
      state.repeatCount += 1;
    } else {
      state.repeatCount = 0;
      state.lastText = text;
    }
    floodMap.set(key, state);

    const flooding = state.timestamps.length > settings.floodLimit;
    const repeating = state.repeatCount >= 3;

    if (flooding || repeating) {
      state.timestamps = [];
      state.repeatCount = 0;
      // Policy: never auto-mute for flood/repeat — only delete the offending
      // message and warn. Muting stays a manual admin action. Warn at most once
      // per short cooldown so the bot doesn't spam the chat with warnings.
      await deleteMessage(ctx);
      await logAction(chat.id, 'antiflood_delete', ctx.botInfo?.id ?? 0, from.id, flooding ? 'flood' : 'repeat');
      if (now - (state.lastWarnAt ?? 0) > WARN_COOLDOWN_MS) {
        state.lastWarnAt = now;
        await ctx.reply(t('mod.flood_warning', { name: displayName(from) })).catch(() => undefined);
      }
      floodMap.set(key, state);
      log.info({ chatId: chat.id, userId: from.id }, 'anti-flood: deleted + warned (no mute)');
      return;
    }
  }

  return next();
};

// Throttle guard warnings (long-text / nsfw) so a burst of removals doesn't spam
// the chat — at most one notice per user per chat every 15s.
const guardWarnMap = new Map<string, number>();
function guardWarnOk(chatId: number, userId: number): boolean {
  const key = `${chatId}:${userId}`;
  const now = Date.now();
  if (now - (guardWarnMap.get(key) ?? 0) < WARN_COOLDOWN_MS) return false;
  guardWarnMap.set(key, now);
  return true;
}
setInterval(() => {
  const cutoff = Date.now() - 60_000;
  for (const [k, v] of guardWarnMap) if (v < cutoff) guardWarnMap.delete(k);
}, 120_000).unref?.();

/** The file_id to send to the NSFW classifier for this message, or null if the
 *  message carries nothing an image classifier can score. Prefers a lightweight
 *  raster: a mid-size photo, a static sticker, or a video/animation thumbnail. */
function nsfwFileIdOf(msg: Record<string, unknown>): string | null {
  const photo = msg.photo as Array<{ file_id: string }> | undefined;
  if (photo?.length) return (photo[Math.min(1, photo.length - 1)] ?? photo[photo.length - 1]).file_id;

  const sticker = msg.sticker as
    | { file_id: string; is_animated?: boolean; is_video?: boolean; thumbnail?: { file_id: string } }
    | undefined;
  if (sticker) {
    if (sticker.is_animated || sticker.is_video) return sticker.thumbnail?.file_id ?? null;
    return sticker.file_id; // static webp
  }

  for (const k of ['animation', 'video', 'video_note'] as const) {
    const m = msg[k] as { thumbnail?: { file_id: string } } | undefined;
    if (m) return m.thumbnail?.file_id ?? null;
  }

  const doc = msg.document as { mime_type?: string; file_id?: string; thumbnail?: { file_id: string } } | undefined;
  if (doc) {
    if (doc.mime_type?.startsWith('image/')) return doc.file_id ?? null;
    return doc.thumbnail?.file_id ?? null;
  }
  return null;
}

/** Download a Telegram file and classify it. Fail-open (null on any error). */
async function classifyTelegramFile(ctx: BotContext, fileId: string): Promise<NsfwResult | null> {
  try {
    const link = await ctx.telegram.getFileLink(fileId);
    const res = await fetch(link.toString(), { signal: AbortSignal.timeout(6000) });
    if (!res.ok) return null;
    const buf = Buffer.from(await res.arrayBuffer());
    if (!buf.length || buf.length > 5_000_000) return null; // skip empty / very large files
    return await classifyImage(buf, res.headers.get('content-type') ?? 'image/jpeg');
  } catch {
    return null;
  }
}

/** Add a warning and escalate if the configured limit is exceeded. */
async function handleWarn(
  ctx: BotContext,
  from: { id: number; first_name?: string },
  settings: { maxWarnings: number; warnAction: string },
  t: (k: string, v?: Record<string, string | number>) => string,
  reason: string,
): Promise<void> {
  const count = await addWarning(ctx.chat!.id, from.id, ctx.botInfo?.id ?? 0, reason);
  if (count >= settings.maxWarnings) {
    const applied = await applyWarnAction(ctx, from.id, settings.warnAction);
    if (applied !== 'none') {
      await ctx
        .reply(t(`mod.action_${applied}`, { name: displayName(from) }))
        .catch(() => undefined);
    }
  }
}
