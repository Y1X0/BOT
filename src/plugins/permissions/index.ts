import type { Telegraf } from 'telegraf';
import { Markup } from 'telegraf';
import type { Prisma } from '@prisma/client';
import type { BotContext } from '../../core/context';
import type { Plugin } from '../../core/plugin';
import { prisma } from '../../core/database';
import { ensureChat, getSettings } from '../../services/settings.service';
import { createLogger } from '../../core/logger';

const log = createLogger('plugin:permissions');

/**
 * 🛡 «صلاحيات» — a live button panel for every protection + content lock.
 *
 * Each row is a toggle button that shows its current state; tapping it flips the
 * stored value and saves instantly (no need to type «حفظ»). Built for large
 * groups where an admin wants to set everything from one screen.
 *
 * Polarity differs per item, so each carries a `kind`:
 *   - 'protect'  → true means the protection is ON   (🟢 مفعّل / ⚪️ متوقّف)
 *   - 'lock'     → true means that content is BLOCKED (🔒 مقفول / 🔓 مفتوح)
 *   - 'idphoto'  → true means the id-card photo SHOWS (🖼 ظاهرة / 🚫 مخفية)
 */
type PermKind = 'protect' | 'lock' | 'idphoto';

// Only boolean columns of ChatSettings are listed here.
type PermCol =
  | 'antiRaidEnabled'
  | 'antispamEnabled'
  | 'floodEnabled'
  | 'antiLinkEnabled'
  | 'antiForwardEnabled'
  | 'badwordsEnabled'
  | 'filtersEnabled'
  | 'deleteEditedEnabled'
  | 'lockLongText'
  | 'nsfwGuardEnabled'
  | 'captchaEnabled'
  | 'cleanServiceEnabled'
  | 'lockPhoto'
  | 'lockVideo'
  | 'lockVoice'
  | 'lockAudio'
  | 'lockSticker'
  | 'lockGif'
  | 'lockDocument'
  | 'lockVideoNote'
  | 'lockPoll'
  | 'lockContact'
  | 'lockLocation'
  | 'idCardPhoto';

interface PermItem {
  col: PermCol;
  label: string;
  kind: PermKind;
}

interface PermSection {
  title: string;
  items: PermItem[];
}

const SECTIONS: PermSection[] = [
  {
    title: '🛡 الحمايات',
    items: [
      { col: 'antiRaidEnabled', label: 'مكافحة الغارات', kind: 'protect' },
      { col: 'antispamEnabled', label: 'منع السبام', kind: 'protect' },
      { col: 'floodEnabled', label: 'منع التكرار', kind: 'protect' },
      { col: 'antiLinkEnabled', label: 'منع الروابط', kind: 'protect' },
      { col: 'antiForwardEnabled', label: 'منع التوجيه', kind: 'protect' },
      { col: 'badwordsEnabled', label: 'منع السب والشتم', kind: 'protect' },
      { col: 'filtersEnabled', label: 'منع الكلمات الممنوعة', kind: 'protect' },
      { col: 'deleteEditedEnabled', label: 'منع التعديل', kind: 'protect' },
      { col: 'lockLongText', label: 'منع الكليشات الطويلة', kind: 'protect' },
      { col: 'nsfwGuardEnabled', label: 'منع المحتوى الإباحي', kind: 'protect' },
      { col: 'captchaEnabled', label: 'تحقّق الأعضاء الجدد', kind: 'protect' },
      { col: 'cleanServiceEnabled', label: 'حذف رسائل الانضمام', kind: 'protect' },
    ],
  },
  {
    title: '🔒 أقفال المحتوى',
    items: [
      { col: 'lockPhoto', label: 'الصور', kind: 'lock' },
      { col: 'lockVideo', label: 'الفيديو', kind: 'lock' },
      { col: 'lockVoice', label: 'الفويس (البصمة)', kind: 'lock' },
      { col: 'lockAudio', label: 'المقاطع الصوتية', kind: 'lock' },
      { col: 'lockSticker', label: 'الملصقات', kind: 'lock' },
      { col: 'lockGif', label: 'المتحرك (GIF)', kind: 'lock' },
      { col: 'lockDocument', label: 'الملفات', kind: 'lock' },
      { col: 'lockVideoNote', label: 'الفيديو المدوّر', kind: 'lock' },
      { col: 'lockPoll', label: 'الاستفتاءات', kind: 'lock' },
      { col: 'lockContact', label: 'جهات الاتصال', kind: 'lock' },
      { col: 'lockLocation', label: 'المواقع', kind: 'lock' },
    ],
  },
  {
    title: '🪪 بطاقة الآيدي',
    items: [{ col: 'idCardPhoto', label: 'صورة العضو في الآيدي', kind: 'idphoto' }],
  },
];

const ALL_ITEMS = new Map<string, PermItem>();
for (const s of SECTIONS) for (const it of s.items) ALL_ITEMS.set(it.col, it);

const TRIGGER_RE = /^(صلاحيات|الصلاحيات|لوحة الصلاحيات|لوحة الحماية|لوحه الحمايه|لوحة التحكم)$/;

const isGroup = (ctx: BotContext): boolean =>
  !!ctx.chat && (ctx.chat.type === 'group' || ctx.chat.type === 'supergroup');

/** Button face for one item given its current stored value. */
function buttonText(it: PermItem, value: boolean): string {
  if (it.kind === 'protect') return `${value ? '🟢' : '⚪️'} ${it.label} — ${value ? 'مفعّل' : 'متوقّف'}`;
  if (it.kind === 'idphoto') return `${value ? '🖼' : '🚫'} ${it.label} — ${value ? 'ظاهرة' : 'مخفية'}`;
  // lock
  return `${value ? '🔒' : '🔓'} ${it.label} — ${value ? 'مقفول' : 'مفتوح'}`;
}

/** Short word describing the NEW state, for the tap confirmation toast. */
function stateWord(it: PermItem, value: boolean): string {
  if (it.kind === 'protect') return value ? 'تم التفعيل ✅' : 'تم التعطيل ⛔️';
  if (it.kind === 'idphoto') return value ? 'صارت ظاهرة 🖼' : 'صارت مخفية 🚫';
  return value ? 'صار مقفول 🔒' : 'صار مفتوح 🔓';
}

type SettingsRow = Record<PermCol, boolean | null | undefined> & Record<string, unknown>;

function buildKeyboard(settings: SettingsRow): ReturnType<typeof Markup.inlineKeyboard> {
  const rows: ReturnType<typeof Markup.button.callback>[][] = [];
  for (const section of SECTIONS) {
    rows.push([Markup.button.callback(`— ${section.title} —`, 'pm:x')]);
    for (const it of section.items) {
      const val = !!settings[it.col];
      rows.push([Markup.button.callback(buttonText(it, val), `pm:t:${it.col}`)]);
    }
  }
  rows.push([Markup.button.callback('🔄 تحديث', 'pm:r'), Markup.button.callback('✖️ إغلاق', 'pm:close')]);
  return Markup.inlineKeyboard(rows);
}

const PANEL_TEXT =
  '🛡 <b>لوحة الصلاحيات والحماية</b>\n\n' +
  'اضغط أي زر ليتبدّل بين مفعّل/متوقّف (أو مقفول/مفتوح) — ويُحفظ فوراً.\n' +
  '🟢 مفعّل · ⚪️ متوقّف · 🔒 مقفول · 🔓 مفتوح';

export const permissionsPlugin: Plugin = {
  name: 'permissions',
  description: 'Live button panel (صلاحيات) to toggle every protection + content lock',
  commands: [{ command: 'perms', description: '🛡 لوحة الصلاحيات والحماية (أزرار)', staffOnly: true }],
  register(bot: Telegraf<BotContext>) {
    const open = async (ctx: BotContext): Promise<void> => {
      if (!isGroup(ctx) || !ctx.chat) return;
      const settings = (await ensureChat(ctx.chat.id).catch(() => null)) as SettingsRow | null;
      if (!settings) {
        await ctx.reply('⚠️ تعذّر فتح اللوحة. حاول لاحقاً.').catch(() => undefined);
        return;
      }
      await ctx
        .reply(PANEL_TEXT, { parse_mode: 'HTML', ...buildKeyboard(settings) })
        .catch(() => undefined);
    };

    bot.command('perms', async (ctx, next) => {
      if (!ctx.state.isStaff) return next();
      await open(ctx);
    });

    bot.hears(TRIGGER_RE, async (ctx, next) => {
      if (!isGroup(ctx)) return next();
      if (!ctx.state.isStaff) return next(); // silently ignore for non-staff in big groups
      await open(ctx);
    });

    // Header taps + refresh + close.
    bot.action('pm:x', async (ctx) => {
      await ctx.answerCbQuery().catch(() => undefined);
    });
    bot.action('pm:close', async (ctx) => {
      await ctx.answerCbQuery('تم الإغلاق').catch(() => undefined);
      await ctx.deleteMessage().catch(() => undefined);
    });
    bot.action('pm:r', async (ctx) => {
      await ctx.answerCbQuery('تم التحديث 🔄').catch(() => undefined);
      if (!ctx.chat) return;
      const settings = (await getSettings(ctx.chat.id)) as SettingsRow | null;
      if (settings) await ctx.editMessageReplyMarkup(buildKeyboard(settings).reply_markup).catch(() => undefined);
    });

    // Toggle a single setting.
    bot.action(/^pm:t:(.+)$/, async (ctx) => {
      const col = ctx.match[1] as PermCol;
      const it = ALL_ITEMS.get(col);
      if (!it || !ctx.chat) {
        await ctx.answerCbQuery().catch(() => undefined);
        return;
      }
      if (!ctx.state.isStaff) {
        await ctx.answerCbQuery('⛔️ هذه اللوحة للمشرفين فقط').catch(() => undefined);
        return;
      }
      try {
        const current = (await ensureChat(ctx.chat.id)) as SettingsRow;
        const next = !current[col];
        await prisma.chatSettings.update({
          where: { chatId: BigInt(ctx.chat.id) },
          data: { [col]: next } as unknown as Prisma.ChatSettingsUpdateInput,
        });
        await ctx.answerCbQuery(`${it.label}: ${stateWord(it, next)}`).catch(() => undefined);
        const fresh = (await getSettings(ctx.chat.id)) as SettingsRow | null;
        if (fresh) await ctx.editMessageReplyMarkup(buildKeyboard(fresh).reply_markup).catch(() => undefined);
      } catch (err) {
        log.error({ err, col }, 'permission toggle failed');
        await ctx.answerCbQuery('⚠️ تعذّر الحفظ').catch(() => undefined);
      }
    });
  },
};
