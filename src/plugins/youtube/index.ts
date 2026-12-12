import type { Telegraf } from 'telegraf';
import { Input, Markup } from 'telegraf';
import { stat } from 'node:fs/promises';
import type { BotContext } from '../../core/context';
import type { Plugin } from '../../core/plugin';
import { env } from '../../config/env';
import { requireRole } from '../../utils/permissions';
import type { SearchItem, YtError } from '../../services/youtube/ytdlp';
import { resolveSearch, resolveDownload } from '../../services/youtube/resolver';
import { youtubeQueue } from '../../services/youtube/queue';
import { youtubeConfig, setConfig, TELEGRAM_SEND_LIMIT, type YoutubeConfig } from '../../services/youtube/config';
import { shrinkAudioToLimit } from '../../services/youtube/media';
import { getCachedAudio, cacheAudio, bumpCacheHit, dropCachedAudio } from '../../services/youtube/cache';
import { githubDlEnabled, dispatchGithubDownload } from '../../services/githubDl';
import { MUSIC_LOCKED } from '../soundcloud';
import { createLogger } from '../../core/logger';

const log = createLogger('plugin:youtube');

// Search results kept briefly so a tapped number maps back to a video.
const resultCache = new Map<string, SearchItem[]>();
const MAX_CACHE = 500;

const ERRORS: Record<YtError, string> = {
  notinstalled: '⚠️ خدمة الصوت غير مهيّأة على الخادم بعد.',
  notfound: '❌ ما لقيت نتيجة، جرّب اسم أوضح.',
  toolarge: '❌ الملف تجاوز الحد المسموح.',
  blocked:
    '⚠️ يوتيوب حجب الطلب بعد تجربة عدة طرق.\nجرّب لاحقاً، أو (للمطوّر) أضف YT_COOKIES أو YT_PROXY لتجاوز الحجب.',
  failed: '⚠️ تعذّر جلب الصوت الآن، حاول مرة ثانية.',
  timeout: '⌛ انتهى وقت التحميل (الفيديو طويل جداً؟)، حاول مرة ثانية.',
  drm: '🔒 هذا المقطع محمي (DRM) ولا يمكن تحميله. جرّب نتيجة ثانية من القائمة.',
};

function cacheResults(chatId: number, msgId: number, items: SearchItem[]): void {
  if (resultCache.size >= MAX_CACHE) {
    const oldest = resultCache.keys().next().value;
    if (oldest) resultCache.delete(oldest);
  }
  resultCache.set(`${chatId}:${msgId}`, items);
}

/** "m:ss" with no surrounding parens — for the result badge. */
function clock(sec: number | null): string {
  if (sec == null) return '';
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, '0')}`;
}

// Pretty keycap numbers (1-10) that mirror the inline buttons; plain beyond 10.
const KEYCAPS = ['1️⃣', '2️⃣', '3️⃣', '4️⃣', '5️⃣', '6️⃣', '7️⃣', '8️⃣', '9️⃣', '🔟'];
const keycap = (i: number): string => KEYCAPS[i] ?? `${i + 1}.`;

/** Trim long YouTube titles so the result list stays tidy and uniform. */
function clipTitle(t: string, max = 58): string {
  const clean = t.replace(/\s+/g, ' ').trim();
  return clean.length > max ? `${clean.slice(0, max - 1).trimEnd()}…` : clean;
}

const RESULT_DIVIDER = '━━━━━━━━━━━━━';

/** Build the pretty, numbered search-results message. */
function renderResults(query: string, items: { title: string; duration: number | null }[]): string {
  const lines = items.map((it, i) => {
    const dur = it.duration != null ? `  ·  ${clock(it.duration)}` : '';
    return `${keycap(i)}  ${clipTitle(it.title)}${dur}`;
  });
  return [
    `🎧 نتائج «${query}»`,
    RESULT_DIVIDER,
    lines.join('\n'),
    RESULT_DIVIDER,
    '👇 اضغط الرقم لاختيار المقطع',
  ].join('\n');
}

/** Escape text for Telegram HTML captions. */
function esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

/** YouTube's thumbnail URL — Telegram fetches it itself, so no load on us. */
function thumbUrl(videoId: string): string {
  return `https://i.ytimg.com/vi/${videoId}/hqdefault.jpg`;
}

/**
 * Send each result as its own rich photo card (thumbnail + title + duration +
 * a «play» button), so results read as distinct, premium cards instead of a
 * cramped text list. Returns how many cards were sent; 0 means the caller should
 * fall back to the plain text list.
 */
async function sendResultCards(
  ctx: BotContext,
  query: string,
  items: SearchItem[],
  token: number,
): Promise<number> {
  const chatId = ctx.chat!.id;
  let sent = 0;
  for (let i = 0; i < items.length; i++) {
    const it = items[i];
    const dur = it.duration != null ? `\n⏱ ${clock(it.duration)}` : '';
    const head = i === 0 ? `🎧 نتائج «${esc(query)}»\n\n` : '';
    const caption = `${head}${keycap(i)}  <b>${esc(clipTitle(it.title, 80))}</b>${dur}`;
    try {
      await ctx.telegram.sendPhoto(chatId, thumbUrl(it.videoId), {
        caption,
        parse_mode: 'HTML',
        ...Markup.inlineKeyboard([Markup.button.callback('🎧 تشغيل', `ytp:${token}:${i}`)]),
      });
      sent++;
    } catch (err) {
      log.warn({ err: String(err).slice(0, 80), videoId: it.videoId }, 'result card send failed');
    }
  }
  return sent;
}

export const youtubePlugin: Plugin = {
  name: 'youtube',
  description: 'YouTube audio: multi-result search, per-chat queue, live status',
  commands: [
    { command: 'yt', description: '🎵 بحث صوت: /yt اسم الأغنية' },
    { command: 'ytnow', description: '⚡ أغنية يوتيوب فورية: /ytnow اسم الأغنية' },
    { command: 'ytconfig', description: '⚙️ إعدادات اليوتيوب', staffOnly: true },
    { command: 'ytset', description: '🔧 تعديل حد يوتيوب', staffOnly: true },
  ],

  register(bot: Telegraf<BotContext>) {
    // --- Search → show numbered results ---
    bot.command('yt', async (ctx) => {
      if (!env.YT_ENABLED) return void ctx.reply('🎵 خدمة الصوت غير مفعّلة.');
      if (ctx.state.settings?.musicBlocked) return void ctx.reply(MUSIC_LOCKED);
      const query = ctx.message.text.split(' ').slice(1).join(' ').trim();
      if (!query) return void ctx.reply('🎵 اكتب اسم الأغنية.\nمثال: يوت باب الحارة');
      if (query.length > 150) return void ctx.reply('🎵 البحث طويل جداً.');

      const status = await ctx.reply(`🔎 جاري البحث عن «${query}» …`);
      const found = await resolveSearch(query, youtubeConfig.maxResults);
      if ('error' in found) {
        await editText(ctx, status.message_id, ERRORS[found.error]);
        return;
      }

      // A token (not the message id) keys the cached results, since the fancy
      // card flow sends new messages whose ids we don't know up front.
      const token = Date.now();
      cacheResults(ctx.chat.id, token, found);

      // Fancy path: one rich photo card per result. Falls back to the text list.
      const sent = await sendResultCards(ctx, query, found, token);
      if (sent > 0) {
        await ctx.telegram.deleteMessage(ctx.chat.id, status.message_id).catch(() => undefined);
        return;
      }

      const buttons = found.map((_, i) => Markup.button.callback(keycap(i), `ytp:${token}:${i}`));
      const rows: (typeof buttons)[] = [];
      for (let i = 0; i < buttons.length; i += 5) rows.push(buttons.slice(i, i + 5));
      await editText(ctx, status.message_id, renderResults(query, found), {
        reply_markup: { inline_keyboard: rows.map((r) => r.map((b) => b)) },
      });
    });

    // --- «يوت» → instant top YouTube result (no list), delivered right away. ---
    bot.command('ytnow', async (ctx) => {
      if (!ctx.chat) return;
      if (!env.YT_ENABLED) return void ctx.reply('🎵 خدمة الصوت غير مفعّلة.');
      if (ctx.state.settings?.musicBlocked) return void ctx.reply(MUSIC_LOCKED);
      const query = ctx.message.text.split(' ').slice(1).join(' ').trim();
      if (!query) return void ctx.reply('⚡ اكتب اسم الأغنية وبتوصلك فوراً:\nيوت اسم الأغنية');
      if (query.length > 150) return void ctx.reply('🎵 البحث طويل جداً.');

      const status = await ctx.reply(`🔎 جاري البحث عن: ${query} ...`).catch(() => undefined);
      const found = await resolveSearch(query, 1);
      if ('error' in found || !found.length) {
        const msg = 'error' in found ? ERRORS[found.error] : '❌ ما لقيت نتيجة، جرّب اسم ثاني.';
        if (status) await editText(ctx, status.message_id, msg);
        else await ctx.reply(msg).catch(() => undefined);
        return;
      }
      if (status) await ctx.telegram.deleteMessage(ctx.chat.id, status.message_id).catch(() => undefined);
      await deliverItem(ctx.telegram, ctx.chat.id, found[0]);
    });

    // --- Pick a result → enqueue a download job ---
    bot.action(/^ytp:(\d+):(\d+)$/, async (ctx) => {
      const chatId = ctx.chat!.id;
      const msgId = Number(ctx.match[1]);
      const index = Number(ctx.match[2]);
      const items = resultCache.get(`${chatId}:${msgId}`);
      const item = items?.[index];
      if (!item) {
        await ctx.answerCbQuery('انتهت صلاحية النتائج، ابحث من جديد.', { show_alert: true });
        return;
      }
      await ctx.answerCbQuery(`تمت الإضافة: ${item.title.slice(0, 40)}`);
      await deliverItem(ctx.telegram, chatId, item);
    });

    // --- Admin: view/adjust limits ---
    bot.command('ytconfig', requireRole('manager'), async (ctx) => {
      const c = youtubeConfig;
      await ctx.reply(
        '⚙️ إعدادات اليوتيوب:\n' +
          `• maxDuration: ${c.maxDuration ?? 'بدون حد'}${c.maxDuration ? ' ث' : ''}\n` +
          `• maxSize: ${c.maxSize ? (c.maxSize / 1024 / 1024).toFixed(0) + ' MB' : 'بدون حد'}\n` +
          `• maxResults: ${c.maxResults}\n` +
          `• concurrentDownloadsPerGroup: ${c.concurrentDownloadsPerGroup}\n\n` +
          'للتعديل: /ytset <المفتاح> <القيمة|off>\n' +
          'مثال: /ytset maxResults 15  •  /ytset maxDuration off',
      );
    });

    bot.command('ytset', requireRole('manager'), async (ctx) => {
      const [, key, raw] = ctx.message.text.split(/\s+/);
      const valid: Array<keyof YoutubeConfig> = [
        'maxDuration',
        'maxSize',
        'maxResults',
        'concurrentDownloadsPerGroup',
      ];
      if (!key || !raw || !valid.includes(key as keyof YoutubeConfig)) {
        await ctx.reply('🔧 استخدم: /ytset <maxDuration|maxSize|maxResults|concurrentDownloadsPerGroup> <رقم|off>');
        return;
      }
      let value: number | null;
      if (raw === 'off' || raw === 'none' || raw === 'null') value = null;
      else if (/^\d+$/.test(raw)) value = key === 'maxSize' ? Number(raw) * 1024 * 1024 : Number(raw);
      else return void ctx.reply('❌ القيمة غير صحيحة.');

      const ok = setConfig(key as keyof YoutubeConfig, value);
      await ctx.reply(ok ? `✅ تم ضبط ${key}.` : '❌ تعذّر الضبط (لا يمكن إلغاء هذا الحد).');
    });
  },
};

/**
 * Deliver one YouTube item: serve instantly from the archive if cached, else
 * queue a download (via cobalt → yt-dlp → piped → invidious), send the audio, and
 * cache its file_id. Shared by the numbered picker and the instant «يوت».
 */
/** Split a raw YouTube title into a performer + clean track name, stripping the
 *  usual "(Official Video)" / "[Lyrics]" noise so the audio card looks tidy. */
function parseMeta(raw: string): { performer?: string; title: string } {
  const clean = String(raw).replace(/\s+/g, ' ').trim();
  const stripped = clean
    .replace(/[([][^)\]]*(official|lyric|audio|video|visualizer|hd|4k|remaster|cover|مترجم|كلمات|بدون\s*موسيقى|اغنية|أغنية)[^)\]]*[)\]]/gi, '')
    .replace(/\s+/g, ' ')
    .trim();
  const parts = stripped.split(/\s*[-–—|]\s*/).map((p) => p.trim()).filter(Boolean);
  if (parts.length >= 2) return { performer: parts[0], title: parts.slice(1).join(' — ') };
  return { title: stripped || clean };
}

function fmtDur(sec: number | null | undefined): string {
  if (!sec || sec <= 0) return '';
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

/** Best-effort YouTube cover for the audio thumbnail (small JPEG). null on fail. */
async function fetchThumb(videoId: string): Promise<Buffer | null> {
  try {
    const res = await fetch(`https://i.ytimg.com/vi/${videoId}/mqdefault.jpg`, {
      signal: AbortSignal.timeout(8000),
    });
    if (!res.ok) return null;
    const buf = Buffer.from(await res.arrayBuffer());
    return buf.length > 0 && buf.length < 200 * 1024 ? buf : null;
  } catch {
    return null;
  }
}

/** Build pretty sendAudio options: clean title/performer, cover art, nice caption. */
async function audioExtra(
  videoId: string,
  rawTitle: string,
  duration: number | null | undefined,
): Promise<Record<string, unknown>> {
  const { performer, title } = parseMeta(rawTitle);
  const dur = fmtDur(duration);
  const caption =
    `🎧 <b>${esc(title)}</b>` +
    (performer ? `\n🎤 <i>${esc(performer)}</i>` : '') +
    (dur ? `\n⏱️ <code>${dur}</code>` : '');
  const extra: Record<string, unknown> = {
    title,
    performer: performer || 'YouTube',
    caption,
    parse_mode: 'HTML',
  };
  const thumb = await fetchThumb(videoId);
  if (thumb) extra.thumbnail = Input.fromBuffer(thumb, 'cover.jpg');
  return extra;
}

async function deliverItem(
  telegram: BotContext['telegram'],
  chatId: number,
  item: SearchItem,
): Promise<void> {
  // Cache hit → re-send instantly, no YouTube request, no queue.
  const cached = await getCachedAudio(item.videoId).catch(() => null);
  if (cached) {
    const s = await telegram.sendMessage(chatId, `⚡️ من الأرشيف: ${item.title}`).catch(() => undefined);
    try {
      await telegram.sendAudio(
        chatId,
        cached.fileId,
        (await audioExtra(item.videoId, cached.title, item.duration)) as Parameters<typeof telegram.sendAudio>[2],
      );
      await bumpCacheHit(item.videoId);
      if (s) await telegram.deleteMessage(chatId, s.message_id).catch(() => undefined);
      return;
    } catch {
      await dropCachedAudio(item.videoId);
      if (s) await telegram.deleteMessage(chatId, s.message_id).catch(() => undefined);
    }
  }

  const status = await telegram.sendMessage(chatId, `⏳ في قائمة الانتظار: ${item.title}`).catch(() => undefined);
  const statusId = status?.message_id;

  const job = async () => {
    try {
      if (statusId) await telegram.editMessageText(chatId, statusId, undefined, `⬇️ جاري التحميل: ${item.title}`).catch(() => undefined);
      await telegram.sendChatAction(chatId, 'upload_voice').catch(() => undefined);

      // Balanced speed/quality: short tracks (<6 min) download at full 128k,
      // longer ones use the compact ~48k stream (~1/3 the size) so they don't
      // crawl through the WARP tunnel's throughput ceiling on the free tier.
      const lowBitrate = (item.duration ?? 0) > 6 * 60;
      const result = await resolveDownload(
        item.videoId,
        (engine) => {
          if (statusId && engine !== 'yt-dlp') {
            void telegram.editMessageText(chatId, statusId, undefined, `🔁 محاولة عبر محرك بديل (${engine}): ${item.title}`).catch(() => undefined);
          }
        },
        { lowBitrate },
      );
      if ('error' in result) {
        // Local (in-process) download failed — most often because YouTube now
        // returns no downloadable formats to the light mobile clients without a
        // PO-token ("Requested format is not available"). Offload to the strong
        // GitHub Actions runner: fresh WARP IP, IP rotation, and the resources
        // to solve the nsig challenge. It delivers the audio straight to this
        // chat via the bot token, so the user still gets the song (~1 min) and
        // is never left in silence.
        if (githubDlEnabled()) {
          const dispatched = await dispatchGithubDownload({
            url: `https://www.youtube.com/watch?v=${item.videoId}`,
            mode: 'audio',
            chatId,
          });
          if (dispatched) {
            if (statusId)
              await telegram
                .editMessageText(chatId, statusId, undefined, `⏳ جاري التحضير، بتوصلك خلال دقيقة تقريباً:\n🎧 ${item.title}`)
                .catch(() => undefined);
            return;
          }
        }
        if (statusId) await telegram.editMessageText(chatId, statusId, undefined, ERRORS[result.error]).catch(() => undefined);
        return;
      }
      try {
        let sendPath = result.filePath;
        const { size } = await stat(result.filePath);
        if (size > TELEGRAM_SEND_LIMIT) {
          // Too big for Telegram's 50MB bot cap (a long lecture at full bitrate).
          // Re-compress to a lower bitrate that fits instead of rejecting it.
          if (statusId)
            await telegram.editMessageText(chatId, statusId, undefined, `🗜️ المقطع طويل — جاري ضغط الصوت ليناسب تيليجرام…`).catch(() => undefined);
          const fit = await shrinkAudioToLimit(result.filePath, TELEGRAM_SEND_LIMIT);
          if (!fit) {
            if (statusId)
              await telegram
                .editMessageText(chatId, statusId, undefined, `❌ المقطع طويل جداً ولا يصغر تحت 50MB. جرّب مقطعاً أقصر.`)
                .catch(() => undefined);
            return;
          }
          sendPath = fit;
        }
        const sent = await telegram.sendAudio(
          chatId,
          Input.fromLocalFile(sendPath),
          (await audioExtra(item.videoId, result.title, item.duration)) as Parameters<typeof telegram.sendAudio>[2],
        );
        const fileId = (sent as { audio?: { file_id?: string } }).audio?.file_id;
        if (fileId) await cacheAudio(item.videoId, fileId, result.title, item.duration).catch(() => undefined);
        if (statusId) await telegram.deleteMessage(chatId, statusId).catch(() => undefined);
      } finally {
        await result.cleanup();
      }
    } catch (err) {
      log.error({ err, chatId }, 'download job error');
      if (statusId) await telegram.editMessageText(chatId, statusId, undefined, ERRORS.failed).catch(() => undefined);
    }
  };

  const position = youtubeQueue.enqueue(chatId, job, youtubeConfig.concurrentDownloadsPerGroup, youtubeConfig.maxQueuePerGroup);
  if (position === -1) {
    if (statusId) await telegram.editMessageText(chatId, statusId, undefined, '⚠️ قائمة الانتظار ممتلئة، حاول لاحقاً.').catch(() => undefined);
  } else if (position > youtubeConfig.concurrentDownloadsPerGroup && statusId) {
    await telegram.editMessageText(chatId, statusId, undefined, `⏳ في قائمة الانتظار (ترتيبك: ${position}): ${item.title}`).catch(() => undefined);
  }
}

async function editText(
  ctx: BotContext,
  messageId: number,
  text: string,
  extra?: { reply_markup?: { inline_keyboard: unknown[][] } },
): Promise<void> {
  await ctx.telegram
    .editMessageText(ctx.chat!.id, messageId, undefined, text, extra as never)
    .catch(() => undefined);
}
