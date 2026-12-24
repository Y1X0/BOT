import type { Telegraf } from 'telegraf';
import type { BotContext } from '../../core/context';
import type { Plugin } from '../../core/plugin';
import { requireRole, resolveUserRole, canActOn, rankOf, isDeveloper, type Role } from '../../utils/permissions';
import {
  addWarning,
  countWarnings,
  removeWarning,
  resetWarnings,
  logAction,
} from '../../services/moderation.service';
import { addFilter, deleteFilter, listFilters } from '../../services/filters.service';
import {
  muteUser,
  unmuteUser,
  kickUser,
  banUser,
  unbanUser,
  liftRestrictions,
  applyWarnAction,
} from '../../utils/moderation-actions';
import { mention, resolveTargetUser } from '../../utils/format';
import { parseDuration, formatDuration } from '../../utils/duration';
import {
  recordRestriction,
  clearRestriction,
  listRestrictions,
  clearAllRestrictions,
  type RestrictionKind,
} from '../../services/restrictions.service';

const NEED_TARGET =
  '🎯 حدّد الشخص: <b>ردّ على رسالته</b>، أو اكتب الأمر و<b>منشن</b> اسمه (مثال: <code>كتم @اسم</code>)، أو ضع الآيدي.';

const NEED_CHANNEL =
  '🎯 حدّد القناة: <b>ردّ على رسالة القناة</b> داخل الجروب، أو اكتب الأمر و<b>يوزر القناة</b> (مثال: <code>حظر قناة @channel</code>) أو آيديها.';

/** Resolve the CHANNEL (sender chat) a ban/unban-channel command targets:
 *  by replying to a message the channel posted, or by a @username / id argument. */
async function resolveTargetChannel(
  ctx: BotContext,
): Promise<{ id: number; title?: string; username?: string } | null> {
  const msg = ctx.message as { reply_to_message?: { sender_chat?: { id: number; type: string; title?: string; username?: string } }; text?: string } | undefined;
  const sc = msg?.reply_to_message?.sender_chat;
  if (sc?.id) return { id: sc.id, title: sc.title, username: sc.username };

  const arg = msg?.text?.split(/\s+/).slice(1)[0]?.trim();
  if (arg) {
    let ref: string | number = arg;
    if (/^-?\d+$/.test(arg)) ref = Number(arg);
    else if (!arg.startsWith('@')) ref = '@' + arg;
    try {
      const chat = (await ctx.telegram.getChat(ref as string | number)) as {
        id: number;
        title?: string;
        username?: string;
      };
      if (chat?.id) return { id: chat.id, title: chat.title, username: chat.username };
    } catch {
      /* unresolvable — fall through to null */
    }
  }
  return null;
}

/** Human label for a channel in reply messages. */
function channelLabel(c: { id: number; title?: string; username?: string }): string {
  if (c.username) return `@${c.username}`;
  if (c.title) return `«${c.title}»`;
  return `<code>${c.id}</code>`;
}

export const moderationPlugin: Plugin = {
  name: 'moderation',
  description: 'Warnings, mute/kick/ban, word filters, promote',
  commands: [
    { command: 'warn', description: '⚠️ تحذير عضو (بالرد)', staffOnly: true },
    { command: 'unwarn', description: '✅ إزالة تحذير (بالرد)', staffOnly: true },
    { command: 'warns', description: '📊 عرض تحذيرات عضو (بالرد)', staffOnly: true },
    { command: 'mute', description: '🔇 كتم عضو (بالرد أو منشن)', staffOnly: true },
    { command: 'tmute', description: '⏳ كتم مؤقت: كتم 30m (بالرد/منشن)', staffOnly: true },
    { command: 'unmute', description: '🔊 رفع الكتم (بالرد أو منشن)', staffOnly: true },
    { command: 'muted', description: '📋 قائمة المكتومين', staffOnly: true },
    { command: 'clearmuted', description: '🧹 مسح كل الكتم (رفع الكتم عن الكل)', staffOnly: true },
    { command: 'kick', description: '👢 طرد عضو (بالرد أو منشن)', staffOnly: true },
    { command: 'ban', description: '🚫 حظر عضو (بالرد أو منشن)', staffOnly: true },
    { command: 'tban', description: '⏳ حظر مؤقت: حظر 2h (بالرد/منشن)', staffOnly: true },
    { command: 'unban', description: '✅ إلغاء حظر (بالرد أو منشن)', staffOnly: true },
    { command: 'banchannel', description: '📢🚫 حظر قناة من النشر بالجروب (بالرد على رسالتها أو يوزرها)', staffOnly: true },
    { command: 'unbanchannel', description: '📢✅ إلغاء حظر قناة (بالرد أو يوزرها)', staffOnly: true },
    { command: 'promote', description: '⬆️ ترقية عضو لمشرف (بالرد)', staffOnly: true },
    { command: 'demote', description: '⬇️ تنزيل مشرف (بالرد)', staffOnly: true },
    { command: 'restrict', description: '🔗 تقييد كامل (بالرد أو منشن)', staffOnly: true },
    { command: 'unrestrict', description: '✅ رفع كل القيود (بالرد أو منشن)', staffOnly: true },
    { command: 'restricted', description: '📋 قائمة المقيّدين', staffOnly: true },
    { command: 'clearrestricted', description: '🧹 مسح كل التقييد (رفع القيود عن الكل)', staffOnly: true },
    { command: 'addfilter', description: '🚫 إضافة كلمة ممنوعة', staffOnly: true },
    { command: 'delfilter', description: '➖ حذف كلمة ممنوعة', staffOnly: true },
    { command: 'filters', description: '📋 عرض الكلمات الممنوعة', staffOnly: true },
  ],

  register(bot: Telegraf<BotContext>) {
    // /warn (reply) [reason]
    bot.command('warn', requireRole('admin'), async (ctx) => {
      const t = ctx.state.t!;
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      if (await isProtected(ctx, target.id)) return void ctx.reply(t('mod.cant_target_admin'));

      const reason = ctx.message.text.split(' ').slice(1).join(' ').trim() || t('mod.warn_reason_default');
      const count = await addWarning(ctx.chat.id, target.id, ctx.from.id, reason);
      const settings = ctx.state.settings!;
      await logAction(ctx.chat.id, 'warn', ctx.from.id, target.id, reason);

      await ctx.reply(
        t('mod.warned', { name: mention(target), count, max: settings.maxWarnings, reason }),
      );

      if (count >= settings.maxWarnings) {
        const applied = await applyWarnAction(ctx, target.id, settings.warnAction);
        if (applied !== 'none') {
          await resetWarnings(ctx.chat.id, target.id);
          await ctx.reply(t(`mod.action_${applied}`, { name: mention(target) }));
          await logAction(ctx.chat.id, `auto_${applied}`, ctx.from.id, target.id, 'warn limit');
        }
      }
    });

    bot.command('unwarn', requireRole('admin'), async (ctx) => {
      const t = ctx.state.t!;
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      const count = await removeWarning(ctx.chat.id, target.id);
      await ctx.reply(t('mod.unwarn_done', { name: mention(target), count }));
    });

    bot.command('warns', requireRole('admin'), async (ctx) => {
      const t = ctx.state.t!;
      const target = (await resolveTargetUser(ctx)) ?? ctx.from;
      const count = await countWarnings(ctx.chat.id, target.id);
      if (count === 0) return void ctx.reply(t('mod.warns_none', { name: mention(target) }));
      await ctx.reply(
        t('mod.warns_list', { name: mention(target), count, max: ctx.state.settings!.maxWarnings }),
      );
    });

    // Direct actions
    bot.command('mute', requireRole('admin'), moderationAction('mute'));
    bot.command('unmute', requireRole('admin'), moderationAction('unmute'));
    bot.command('kick', requireRole('admin'), moderationAction('kick'));
    bot.command('ban', requireRole('admin'), moderationAction('ban'));
    bot.command('unban', requireRole('admin'), moderationAction('unban'));

    // 📢🚫 Ban a CHANNEL (sender chat) from posting in the group. A channel posts
    // in a group as a "sender chat", so this uses banChatSenderChat, not
    // banChatMember. Target it by replying to the channel's message, or by passing
    // its @username / id.
    bot.command('banchannel', requireRole('admin'), async (ctx) => {
      if (!ctx.chat || !ctx.from) return;
      const target = await resolveTargetChannel(ctx);
      if (!target) return void ctx.reply(NEED_CHANNEL);
      if (target.id === ctx.chat.id)
        return void ctx.reply('⛔️ هاي رسالة من «مشرف مجهول» أو الجروب نفسه، مش قناة خارجية — ما بتنحظر هيك.');
      const ok = await ctx.telegram
        .banChatSenderChat(ctx.chat.id, target.id)
        .then(() => true)
        .catch(() => false);
      if (!ok) return void ctx.reply(await botFailureReason(ctx));
      await logAction(ctx.chat.id, 'ban_channel', ctx.from.id, target.id);
      await ctx.reply(`🚫 تم حظر القناة ${channelLabel(target)} — ما عادت تقدر ترسل بالجروب.`);
    });

    bot.command('unbanchannel', requireRole('admin'), async (ctx) => {
      if (!ctx.chat || !ctx.from) return;
      const target = await resolveTargetChannel(ctx);
      if (!target) return void ctx.reply(NEED_CHANNEL);
      const ok = await ctx.telegram
        .unbanChatSenderChat(ctx.chat.id, target.id)
        .then(() => true)
        .catch(() => false);
      if (!ok) return void ctx.reply(await botFailureReason(ctx));
      await logAction(ctx.chat.id, 'unban_channel', ctx.from.id, target.id);
      await ctx.reply(`✅ تم إلغاء حظر القناة ${channelLabel(target)}.`);
    });

    // ⏳ Timed mute: /tmute 30m (reply). Auto-unmutes when the duration elapses.
    bot.command('tmute', requireRole('admin'), async (ctx) => {
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      { const blocked = await punishBlocked(ctx, target, 'mute'); if (blocked) return void ctx.reply(blocked); }
      const secs = parseDuration(ctx.message.text.split(/\s+/)[1]);
      if (!secs) return void ctx.reply('⏳ مدة غير صحيحة. أمثلة: 30m / 2h / 1d');
      const until = Math.floor(Date.now() / 1000) + secs;
      const ok = await muteUser(ctx, target.id, until);
      if (!ok) return void ctx.reply(await botFailureReason(ctx));
      await recordRestriction({
        chatId: ctx.chat.id,
        userId: target.id,
        kind: 'mute',
        name: target.first_name,
        username: target.username,
        until: new Date(until * 1000),
        createdBy: ctx.from.id,
      });
      await logAction(ctx.chat.id, 'tmute', ctx.from.id, target.id, `${secs}s`);
      await ctx.reply(`🔇 تم كتم ${mention(target)} لمدة ${formatDuration(secs)}.`);
    });

    // ⏳ Timed ban: /tban 2h (reply). Telegram auto-unbans when it elapses.
    bot.command('tban', requireRole('admin'), async (ctx) => {
      const t = ctx.state.t!;
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      { const blocked = await punishBlocked(ctx, target, 'ban'); if (blocked) return void ctx.reply(blocked); }
      const secs = parseDuration(ctx.message.text.split(/\s+/)[1]);
      if (!secs) return void ctx.reply('⏳ مدة غير صحيحة. أمثلة: 30m / 2h / 1d');
      const until = Math.floor(Date.now() / 1000) + secs;
      const ok = await ctx.telegram
        .banChatMember(ctx.chat.id, target.id, until)
        .then(() => true)
        .catch(() => false);
      if (!ok) return void ctx.reply(t('errors.generic'));
      await logAction(ctx.chat.id, 'tban', ctx.from.id, target.id, `${secs}s`);
      await ctx.reply(`🚫 تم حظر ${mention(target)} لمدة ${formatDuration(secs)}.`);
    });

    // Promote to Telegram admin (owner/admin only). Optional custom title:
    // /promote اللقب (reply).
    bot.command('promote', requireRole('manager'), async (ctx) => {
      const t = ctx.state.t!;
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      if (await isProtected(ctx, target.id)) return void ctx.reply(t('mod.cant_target_admin'));
      try {
        await ctx.telegram.promoteChatMember(ctx.chat.id, target.id, {
          can_delete_messages: true,
          can_restrict_members: true,
          can_pin_messages: true,
          can_invite_users: true,
          can_manage_video_chats: true,
        });
        // Optional custom admin title (max 16 chars, Telegram limit).
        const title = ctx.message.text.split(' ').slice(1).join(' ').trim().slice(0, 16);
        if (title) {
          await ctx.telegram
            .setChatAdministratorCustomTitle(ctx.chat.id, target.id, title)
            .catch(() => undefined);
        }
        await logAction(ctx.chat.id, 'promote', ctx.from.id, target.id, title || undefined);
        await ctx.reply(
          title
            ? `⬆️ تمت ترقية ${mention(target)} إلى مشرف بلقب «${title}».`
            : t('mod.promoted', { name: mention(target) }),
        );
      } catch {
        await ctx.reply('❌ تعذّرت الترقية. تأكد أن البوت مشرف ولديه صلاحية «إضافة مشرفين».');
      }
    });

    // Demote an admin back to a regular member (owner/admin only).
    bot.command('demote', requireRole('manager'), async (ctx) => {
      const t = ctx.state.t!;
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      if (await isProtected(ctx, target.id)) return void ctx.reply(t('mod.cant_target_admin'));
      try {
        await ctx.telegram.promoteChatMember(ctx.chat.id, target.id, {
          can_change_info: false,
          can_delete_messages: false,
          can_restrict_members: false,
          can_invite_users: false,
          can_pin_messages: false,
          can_promote_members: false,
          can_manage_video_chats: false,
          is_anonymous: false,
        });
        await logAction(ctx.chat.id, 'demote', ctx.from.id, target.id);
        await ctx.reply(`⬇️ تم تنزيل ${mention(target)} من الإشراف.`);
      } catch {
        await ctx.reply('❌ تعذّر التنزيل. لا يمكن تنزيل مشرف رقّاه شخص آخر أو مالك الجروب.');
      }
    });

    // Fully restrict a member — nothing at all can be sent (text included).
    // Optional duration: /restrict 2h (reply).
    bot.command('restrict', requireRole('admin'), async (ctx) => {
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      { const blocked = await punishBlocked(ctx, target, 'restrict'); if (blocked) return void ctx.reply(blocked); }
      const secs = parseDuration(ctx.message.text.split(/\s+/)[1]);
      const until = secs ? Math.floor(Date.now() / 1000) + secs : undefined;
      const ok = await ctx.telegram
        .restrictChatMember(ctx.chat.id, target.id, {
          permissions: {
            can_send_messages: false,
            can_send_audios: false,
            can_send_documents: false,
            can_send_photos: false,
            can_send_videos: false,
            can_send_video_notes: false,
            can_send_voice_notes: false,
            can_send_polls: false,
            can_send_other_messages: false,
            can_add_web_page_previews: false,
            can_invite_users: false,
            can_pin_messages: false,
            can_change_info: false,
            can_manage_topics: false,
          },
          until_date: until,
        })
        .then(() => true)
        .catch(() => false);
      if (!ok) return void ctx.reply(await botFailureReason(ctx));
      await recordRestriction({
        chatId: ctx.chat.id,
        userId: target.id,
        kind: 'restrict',
        name: target.first_name,
        username: target.username,
        until: until ? new Date(until * 1000) : null,
        createdBy: ctx.from.id,
      });
      await logAction(ctx.chat.id, 'restrict', ctx.from.id, target.id, secs ? `${secs}s` : undefined);
      await ctx.reply(
        `🔗 تم تقييد ${mention(target)} تقييداً كاملاً (ممنوع الكتابة أو إرسال أي شيء)${secs ? ` لمدة ${formatDuration(secs)}` : ''}.`,
      );
    });

    // Remove ALL restrictions — restore the member to normal.
    bot.command('unrestrict', requireRole('admin'), async (ctx) => {
      const target = await resolveTargetUser(ctx);
      if (!target) return void ctx.reply(NEED_TARGET);
      const ok = await liftRestrictions(ctx, target.id);
      if (!ok) return void ctx.reply(await botFailureReason(ctx));
      await clearRestriction(ctx.chat.id, target.id);
      await logAction(ctx.chat.id, 'unrestrict', ctx.from.id, target.id);
      await ctx.reply(`✅ تم رفع كل القيود عن ${mention(target)}.`);
    });

    // 📋 List / bulk-lift muted & restricted members.
    bot.command('muted', requireRole('admin'), listRestrictionsCmd('mute'));
    bot.command('restricted', requireRole('admin'), listRestrictionsCmd('restrict'));
    bot.command('clearmuted', requireRole('admin'), clearRestrictionsCmd('mute'));
    bot.command('clearrestricted', requireRole('admin'), clearRestrictionsCmd('restrict'));

    // Word filters
    bot.command('addfilter', requireRole('manager'), async (ctx) => {
      const t = ctx.state.t!;
      const word = ctx.message.text.split(' ').slice(1).join(' ').trim();
      if (!word) return void ctx.reply(t('filters.add_usage'));
      await addFilter(ctx.chat.id, word);
      await ctx.reply(t('filters.added', { word }));
    });

    bot.command('delfilter', requireRole('manager'), async (ctx) => {
      const t = ctx.state.t!;
      const word = ctx.message.text.split(' ').slice(1).join(' ').trim();
      if (!word) return void ctx.reply(t('filters.add_usage'));
      const ok = await deleteFilter(ctx.chat.id, word);
      await ctx.reply(ok ? t('filters.deleted', { word }) : t('filters.list_empty'));
    });

    bot.command('filters', requireRole('admin'), async (ctx) => {
      const t = ctx.state.t!;
      const filters = await listFilters(ctx.chat.id);
      if (!filters.length) return void ctx.reply(t('filters.list_empty'));
      const list = filters.map((f) => `• ${f.word} (${f.action})`).join('\n');
      await ctx.reply(t('filters.list_header', { list }));
    });
  },
};

/** Factory for reply-targeted mute/unmute/kick/ban/unban commands. */
function moderationAction(kind: 'mute' | 'unmute' | 'kick' | 'ban' | 'unban') {
  return async (ctx: BotContext) => {
    const t = ctx.state.t!;
    // Target by reply, @mention, mention-by-name, or numeric id.
    const target = await resolveTargetUser(ctx);
    if (!target) return void ctx.reply(NEED_TARGET);

    // Punishment shield — mute/kick/ban only ever hit plain members; any
    // rank-holder is immune (un-actions unmute/unban are exempt from the shield).
    if (kind === 'mute' || kind === 'kick' || kind === 'ban') {
      const blocked = await punishBlocked(ctx, target, kind);
      if (blocked) return void ctx.reply(blocked);
    }

    let ok = false;
    if (kind === 'mute') ok = await muteUser(ctx, target.id);
    else if (kind === 'unmute') ok = await unmuteUser(ctx, target.id);
    else if (kind === 'kick') ok = await kickUser(ctx, target.id);
    else if (kind === 'ban') ok = await banUser(ctx, target.id);
    else if (kind === 'unban') ok = await unbanUser(ctx, target.id);

    if (ok && ctx.chat && ctx.from) {
      // Keep the muted-users list in sync.
      if (kind === 'mute')
        await recordRestriction({
          chatId: ctx.chat.id,
          userId: target.id,
          kind: 'mute',
          name: target.first_name,
          username: target.username,
          createdBy: ctx.from.id,
        });
      else if (kind === 'unmute') await clearRestriction(ctx.chat.id, target.id);

      const replyKey: Record<typeof kind, string> = {
        mute: 'mod.muted',
        unmute: 'mod.unmuted',
        kick: 'mod.kicked',
        ban: 'mod.banned',
        unban: 'mod.unbanned',
      };
      await logAction(ctx.chat.id, kind, ctx.from.id, target.id);
      await ctx.reply(t(replyKey[kind], { name: mention(target) }));
    } else if (!ok) {
      // The bot API refused — surface the real reason (usually the bot isn't an
      // admin, or lacks the "ban/restrict members" right).
      await ctx.reply(await botFailureReason(ctx));
    }
  };
}

/** «المكتومين» / «المقيدين» — list who is currently muted/restricted. */
function listRestrictionsCmd(kind: RestrictionKind) {
  return async (ctx: BotContext) => {
    if (!ctx.chat) return;
    const rows = await listRestrictions(ctx.chat.id, kind);
    const label = kind === 'mute' ? 'المكتومين' : 'المقيّدين';
    if (!rows.length) return void ctx.reply(`✅ ما في حدا ${kind === 'mute' ? 'مكتوم' : 'مقيّد'} حالياً.`);
    const lines = rows.map((r, i) => {
      const name = mention({
        id: Number(r.userId),
        first_name: r.name ?? undefined,
        username: r.username ?? undefined,
      });
      const timed = r.until ? ` ⏳ ${r.until.toISOString().slice(0, 16).replace('T', ' ')}` : '';
      return `${i + 1}. ${name}${timed}`;
    });
    await ctx.reply(
      `🔇 <b>قائمة ${label}</b> (${rows.length}):\n${lines.join('\n')}\n\n💡 لمسح الكل: <code>${kind === 'mute' ? 'مسح المكتومين' : 'مسح المقيدين'}</code>`,
    );
  };
}

/** «مسح المكتومين» / «مسح المقيدين» — lift the restriction off everyone at once. */
function clearRestrictionsCmd(kind: RestrictionKind) {
  return async (ctx: BotContext) => {
    if (!ctx.chat || !ctx.from) return;
    const rows = await listRestrictions(ctx.chat.id, kind);
    if (!rows.length) return void ctx.reply(`✅ ما في ${kind === 'mute' ? 'مكتومين' : 'مقيّدين'} للمسح.`);
    const status = await ctx.reply(`⏳ عم ارفع ${kind === 'mute' ? 'الكتم' : 'التقييد'} عن ${rows.length}…`);
    let done = 0;
    let fail = 0;
    for (const r of rows) {
      const ok = await liftRestrictions(ctx, Number(r.userId));
      if (ok) {
        await clearRestriction(ctx.chat.id, r.userId);
        done++;
      } else {
        fail++;
      }
      await new Promise((res) => setTimeout(res, 60)); // stay under Telegram's flood limit
    }
    await clearAllRestrictions(ctx.chat.id, kind); // drop any leftovers
    await logAction(ctx.chat.id, kind === 'mute' ? 'clear_muted' : 'clear_restricted', ctx.from.id, ctx.from.id, `${done}/${rows.length}`);
    await ctx.telegram
      .editMessageText(
        ctx.chat.id,
        status.message_id,
        undefined,
        `✅ تم رفع ${kind === 'mute' ? 'الكتم' : 'التقييد'} عن <b>${done}</b>${fail ? ` (تعذّر ${fail} — غالباً غادروا الجروب)` : ''}.`,
        { parse_mode: 'HTML' } as never,
      )
      .catch(() => undefined);
  };
}

/** Rank badges for clear rejection messages. */
const ROLE_BADGE: Record<string, string> = {
  founder: '👑 مالك أساسي',
  owner: '⭐ مالك',
  manager: '🔰 مدير',
  admin: '🛡 أدمن',
  vip: '💎 مميز',
  member: '👤 عضو',
};
const roleBadge = (r: string): string => ROLE_BADGE[r] ?? r;

/** True if the sender may NOT act on the target: nobody can moderate someone of
 *  equal or higher rank (a Telegram admin counts as 🛡 أدمن, the creator as مالك أساسي). */
async function isProtected(ctx: BotContext, userId: number): Promise<boolean> {
  if (!ctx.chat) return false;
  const actor: Role = ctx.state.role ?? 'member';
  const targetRole = await resolveUserRole(ctx, userId);
  return !canActOn(actor, targetRole);
}

/**
 * Punishment shield: mute/kick/ban/restrict/tmute/tban can only target plain
 * members. Anyone holding a rank (💎 مميّز and above) is immune — to discipline
 * a rank-holder you must lower their rank first. Returns a rejection message, or
 * null if the target may be punished.
 */
const ACTION_VERB: Record<string, string> = {
  mute: 'أكتم',
  kick: 'أطرد',
  ban: 'أحظر',
  restrict: 'أقيّد',
};

async function punishBlocked(
  ctx: BotContext,
  target: { id: number; first_name?: string; username?: string },
  action: 'mute' | 'kick' | 'ban' | 'restrict' = 'mute',
): Promise<string | null> {
  const verb = ACTION_VERB[action] ?? 'أطبّق على';
  // The developer/owner accounts are protected everywhere, even in a group where
  // they hold no rank at all.
  if (isDeveloper(target.id)) return `⛔️ ما بقدر ${verb} حساب المطوّر 👨‍💻`;
  const targetRole = await resolveUserRole(ctx, target.id);
  if (targetRole === 'founder') return `⛔️ ما بقدر ${verb} المالك الأساسي للجروب 👑`;
  if (rankOf(targetRole) >= rankOf('vip')) return `⛔️ ما بقدر ${verb} صاحب رتبة ${roleBadge(targetRole)} — نزّل رتبته أول.`;
  return null;
}

/**
 * Explain why a Telegram moderation call failed. Almost always it's the BOT's
 * own rights, not the sender's — so say so plainly instead of "حدث خطأ".
 */
async function botFailureReason(ctx: BotContext): Promise<string> {
  if (!ctx.chat) return '⚠️ تعذّر تنفيذ الإجراء.';
  try {
    const meId = ctx.botInfo?.id ?? (await ctx.telegram.getMe()).id;
    const me = (await ctx.telegram.getChatMember(ctx.chat.id, meId)) as {
      status: string;
      can_restrict_members?: boolean;
    };
    if (me.status !== 'administrator' && me.status !== 'creator') {
      return '⚠️ البوت مش مشرف بالجروب. رقّي البوت مشرف وأعطيه صلاحية «حظر الأعضاء» عشان يكتم/يطرد/يحظر.';
    }
    if (me.can_restrict_members === false) {
      return '⚠️ البوت مشرف بس ما عندو صلاحية «حظر الأعضاء». فعّلها من: إعدادات المشرفين ← البوت ← حظر المستخدمين.';
    }
  } catch {
    /* couldn't check — fall through to a general hint */
  }
  return `⚠️ تعذّر تنفيذ الإجراء. غالباً الهدف مشرف في تيليجرام أعلى من البوت — البوت ما بيقدر يطبّق على مشرف مرتبته أعلى منه.`;
}
