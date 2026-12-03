"""
Owner-only, phone-usable STRING SESSION generator — as a small Telegram bot.

WHY THIS EXISTS
    gen_session.py does the same job but must be run in a terminal
    (laptop / Termux). This module lets the OWNER generate the assistant
    account's Pyrogram SESSION_STRING straight from the phone: send
    /gensession, then the phone number, then the login code Telegram sends,
    then the 2FA password if the account has one — and get back a
    SESSION_STRING to paste into the SESSION_STRING env var.

HARD SAFETY RULES (do not relax these)
    * Runs ONLY if BOTH SESSION_GEN_BOT_TOKEN and SESSION_GEN_OWNER_ID are set.
    * Responds ONLY to SESSION_GEN_OWNER_ID, in private chat — fail-closed:
      an unset / zero owner id means the bot is NOT built at all, and any
      other user is ignored. This is a self-service generator for YOUR OWN
      account. It is deliberately NOT a service that collects other people's
      phone numbers / login codes: doing that is account theft, and Telegram
      explicitly forbids ever sharing a login code.
    * Nothing sensitive (phone / code / password / resulting session) is ever
      written to the logs.

Output is a Pyrogram session string (export_session_string) so it is
compatible with clients.py / SESSION_STRING — not a Telethon string.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Dict, Optional

from pyrogram import Client, filters
from pyrogram.errors import (
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberInvalid,
    SessionPasswordNeeded,
)

import config

log = logging.getLogger("session_gen_bot")

_PHONE_RE = re.compile(r"^\+?[1-9]\d{6,14}$")
_CODE_RE = re.compile(r"^\d{4,8}$")


@dataclass
class _Login:
    step: str  # AWAITING_PHONE | AWAITING_CODE | AWAITING_PASSWORD
    client: Client
    phone: Optional[str] = None
    phone_code_hash: Optional[str] = None


# Keyed by user id. Only ever holds the owner (handlers are owner-locked), but
# we still key by id so a fresh /gensession cleanly replaces a stale attempt.
_states: Dict[int, _Login] = {}


async def _cleanup(uid: int) -> None:
    st = _states.pop(uid, None)
    if st is None:
        return
    try:
        if st.client.is_connected:
            await st.client.disconnect()
    except Exception:  # noqa: BLE001 — best-effort teardown
        pass


async def _start_login(uid: int) -> str:
    await _cleanup(uid)
    temp = Client(
        "session_gen_tmp",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        in_memory=True,
    )
    await temp.connect()
    _states[uid] = _Login(step="AWAITING_PHONE", client=temp)
    return (
        "🔐 <b>توليد SESSION_STRING لحسابك</b>\n\n"
        "أرسل رقم هاتف <b>الحساب المساعد</b> بصيغة دولية (مثال: <code>+9627XXXXXXXX</code>).\n"
        "للإلغاء بأي وقت: /cancel\n\n"
        "⚠️ هذا بيولّد جلسة دخول كاملة لحسابك — استعمله لحسابك إنت فقط."
    )


async def _handle_phone(uid: int, raw: str) -> str:
    st = _states.get(uid)
    if not st or st.step != "AWAITING_PHONE":
        return "ما في عملية نشطة. أرسل /gensession للبدء."
    phone = re.sub(r"[\s\-()]", "", raw.strip())
    if phone and not phone.startswith("+") and phone.isdigit():
        phone = "+" + phone
    if not _PHONE_RE.match(phone):
        return "صيغة الرقم غير صحيحة. أرسلها دولية مثل <code>+9627XXXXXXXX</code>."
    try:
        sent = await st.client.send_code(phone)
        st.phone = phone
        st.phone_code_hash = sent.phone_code_hash
        st.step = "AWAITING_CODE"
        return (
            "تم طلب كود الدخول من Telegram لرقمك.\n"
            "أرسل الكود هون (أرقام فقط). /cancel للإلغاء."
        )
    except PhoneNumberInvalid:
        return "الرقم غير صالح وفق Telegram. جرّب رقم صحيح بصيغة دولية."
    except Exception as exc:  # noqa: BLE001
        log.warning("send_code failed: %s", type(exc).__name__)
        await _cleanup(uid)
        return f"تعذّر إرسال الكود ({type(exc).__name__}). أعد /gensession."


async def _handle_code(uid: int, raw: str) -> str:
    st = _states.get(uid)
    if not st or st.step != "AWAITING_CODE" or not st.phone or not st.phone_code_hash:
        return "ما في خطوة بانتظار كود. أرسل /gensession."
    code = re.sub(r"[\s\-]", "", raw.strip())
    if not _CODE_RE.match(code):
        return "الكود أرقام فقط (مثال: <code>12345</code>). أعد إرساله."
    try:
        await st.client.sign_in(st.phone, st.phone_code_hash, code)
        return await _finalize(uid, st)
    except PhoneCodeInvalid:
        return "الكود غير صحيح. تأكّد منه وأعد إرساله."
    except PhoneCodeExpired:
        await _cleanup(uid)
        return "انتهت صلاحية الكود. أرسل /gensession لطلب كود جديد."
    except SessionPasswordNeeded:
        st.step = "AWAITING_PASSWORD"
        return "الحساب محمي بكلمة مرور التحقق بخطوتين (2FA). أرسل كلمة المرور الآن."
    except Exception as exc:  # noqa: BLE001
        log.warning("sign_in failed: %s", type(exc).__name__)
        await _cleanup(uid)
        return f"فشل إكمال الدخول ({type(exc).__name__}). أعد /gensession."


async def _handle_password(uid: int, raw: str) -> str:
    st = _states.get(uid)
    if not st or st.step != "AWAITING_PASSWORD":
        return "ما في خطوة بانتظار كلمة مرور."
    try:
        await st.client.check_password(raw.strip())
        return await _finalize(uid, st)
    except PasswordHashInvalid:
        return "كلمة مرور 2FA غير صحيحة. أعد المحاولة أو /cancel."
    except Exception as exc:  # noqa: BLE001
        log.warning("check_password failed: %s", type(exc).__name__)
        return "تعذّر التحقق من كلمة المرور. أعد المحاولة أو /cancel."


async def _finalize(uid: int, st: _Login) -> str:
    try:
        session_str = await st.client.export_session_string()
        me = await st.client.get_me()
        name = getattr(me, "first_name", "") or "حساب"
        uname = f"@{me.username}" if getattr(me, "username", None) else "بدون يوزر"
        return (
            f"✅ تم تسجيل الدخول: <b>{name}</b> ({uname})\n\n"
            "انسخ السطر التالي كامل وحطّه بمتغيّر البيئة <code>SESSION_STRING</code>:\n\n"
            f"<code>{session_str}</code>\n\n"
            "⚠️ هذا مفتاح وصول كامل لحسابك. بعد ما تنسخه: <b>احذف هالرسالة فوراً</b> "
            "ولا تشاركه مع أي حدا."
        )
    finally:
        await _cleanup(uid)


def maybe_build() -> Optional[Client]:
    """Build the owner-locked generator bot, or return None when it is disabled
    (missing token / owner id / API credentials). Fail-closed by design."""
    token = (config.SESSION_GEN_BOT_TOKEN or "").strip()
    owner = config.SESSION_GEN_OWNER_ID
    if not token or owner <= 0:
        log.info(
            "session-gen bot disabled "
            "(set SESSION_GEN_BOT_TOKEN and SESSION_GEN_OWNER_ID to enable)."
        )
        return None
    if not config.API_ID or not config.API_HASH:
        log.info("session-gen bot disabled (API_ID / API_HASH missing).")
        return None

    bot = Client(
        "session_gen_bot",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        bot_token=token,
        in_memory=True,
    )
    # Owner-locked, private chat only. This is the single safety gate.
    only_owner = filters.user(owner) & filters.private

    @bot.on_message(filters.command(["start", "gensession"]) & only_owner)
    async def _on_cmd(_: Client, m) -> None:
        if m.command and m.command[0] == "start":
            await m.reply(
                "أهلاً. أرسل /gensession لتوليد <code>SESSION_STRING</code> لحسابك خطوة بخطوة.",
                parse_mode=config_parse_mode(),
            )
            return
        await m.reply(await _start_login(m.from_user.id), parse_mode=config_parse_mode())

    @bot.on_message(filters.command("cancel") & only_owner)
    async def _on_cancel(_: Client, m) -> None:
        await _cleanup(m.from_user.id)
        await m.reply("تم الإلغاء ومسح الحالة المؤقتة.")

    @bot.on_message(filters.text & filters.private & only_owner)
    async def _on_text(_: Client, m) -> None:
        txt = (m.text or "").strip()
        if not txt or txt.startswith("/"):
            return
        uid = m.from_user.id
        st = _states.get(uid)
        if not st:
            return
        if st.step == "AWAITING_PHONE":
            reply = await _handle_phone(uid, txt)
        elif st.step == "AWAITING_CODE":
            reply = await _handle_code(uid, txt)
        elif st.step == "AWAITING_PASSWORD":
            reply = await _handle_password(uid, txt)
        else:
            return
        await m.reply(reply, parse_mode=config_parse_mode())

    return bot


def config_parse_mode():
    """HTML parse mode, imported lazily to avoid a hard dependency at import."""
    from pyrogram.enums import ParseMode

    return ParseMode.HTML


async def start(bot: Client) -> None:
    await bot.start()
    log.info("session-gen bot started (owner-locked, private only).")
