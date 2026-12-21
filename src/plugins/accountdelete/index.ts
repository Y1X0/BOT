import type { Telegraf } from 'telegraf';
import { Markup } from 'telegraf';
import type { BotContext } from '../../core/context';
import type { Plugin } from '../../core/plugin';

/**
 * Safe "how do I delete my Telegram account" helper.
 *
 * It does the OPPOSITE of the account-stealing "deletion bots": it never asks
 * for a phone number, a login code, or a 2FA password. It just points the user
 * to Telegram's OWN official self-service deletion page (where they log in with
 * their own account, on telegram.org, not here) and warns them never to hand a
 * login code to any bot — because that is exactly how accounts get hijacked.
 */
const OFFICIAL_DELETE_URL = 'https://my.telegram.org/auth?to=delete';

const MESSAGE =
  '🗑️ <b>حذف حساب تيليجرام — رسمياً وبأمان</b>\n' +
  '✦ ┈┈┈┈┈┈┈┈┈┈ ✦\n\n' +
  '⚠️ <b>تحذير مهم:</b> أي «بوت حذف حساب» يطلب منك <b>رقمك أو كود الدخول أو كلمة 2FA</b> = بوت <b>سرقة حسابات</b>، مش حذف. تيليجرام <b>أبداً</b> ما بيطلب كود الدخول بأي صفحة حذف. لا تعطي الكود لأي بوت أو شخص.\n\n' +
  '✅ <b>الطريقة الرسمية الوحيدة (إنت بنفسك):</b>\n\n' +
  '① <b>حذف فوري:</b>\n' +
  '   افتح الرابط الرسمي تحت → سجّل دخول بحسابك (على موقع تيليجرام نفسه) → اضغط <b>Delete Account</b>.\n\n' +
  '② <b>حذف تلقائي عند الغياب:</b>\n' +
  '   من التطبيق: <b>Settings → Privacy &amp; Security → Delete my account → If away for</b> → اختار المدة (شهر مثلاً). إذا ما دخلت خلالها، بينحذف تلقائياً.\n\n' +
  '🔒 كل هذا بتعمله <b>إنت بحسابك</b>، على موقع تيليجرام الرسمي — بدون ما تعطي أي كود لأي طرف.';

export const accountDeletePlugin: Plugin = {
  name: 'accountdelete',
  description: 'Safe official account-deletion guidance (never collects codes)',
  commands: [{ command: 'deleteaccount', description: '🗑️ كيف تحذف حسابك رسمياً وبأمان' }],

  register(bot: Telegraf<BotContext>) {
    bot.command('deleteaccount', async (ctx) => {
      await ctx
        .reply(MESSAGE, {
          parse_mode: 'HTML',
          link_preview_options: { is_disabled: true },
          ...Markup.inlineKeyboard([[Markup.button.url('🔗 صفحة الحذف الرسمية', OFFICIAL_DELETE_URL)]]),
        })
        .catch(() => undefined);
    });
  },
};
