"""
Backend for the OWNER's phone-based session-string generator — driven over the
streamer's HTTP API by the EXISTING management bot (NOT a separate bot).

Two kinds of session can be generated (same phone -> code -> 2FA flow):
  * "pyrogram" (default) -> SESSION_STRING   (the assistant's voice/music login)
  * "telethon"           -> TG_STRING_SESSION (used by /call_inspect's resolver)

The management bot owns the Telegram UI (it already talks to this service over
HTTP with the shared STREAMER_TOKEN). It collects the owner's phone / login code
/ 2FA password and relays each step here; this module performs the actual login
and returns the session string.

SAFETY
    * The management bot gates this to the OWNER only (owner id + private chat);
      the HTTP routes are additionally protected by STREAMER_TOKEN.
    * Self-service generator for the owner's OWN account — never a collector of
      other people's login codes.
    * Phone / code / password / resulting session are never logged.

A step function returns a plain dict the bot can relay:
    {"ok": bool, "step": "phone"|"code"|"password"|"done"|"idle",
     "message": str, "session": <only when done>, "name": <only when done>,
     "var": <only when done: the env var name to store it in>}
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

import config

log = logging.getLogger("sessiongen")

_PHONE_RE = re.compile(r"^\+?[1-9]\d{6,14}$")
_CODE_RE = re.compile(r"^\d{4,8}$")

# Which env var each session kind belongs in.
_VAR = {"pyrogram": "SESSION_STRING", "telethon": "TG_STRING_SESSION"}


@dataclass
class _Login:
    kind: str  # "pyrogram" | "telethon"
    step: str  # phone | code | password
    client: Any
    phone: Optional[str] = None
    phone_code_hash: Optional[str] = None


# uid -> in-flight login. Only the owner ever reaches here (bot-gated).
_states: Dict[int, _Login] = {}


async def cancel(uid: int) -> None:
    st = _states.pop(uid, None)
    if st is None:
        return
    try:
        await st.client.disconnect()
    except Exception:  # noqa: BLE001 — best-effort teardown
        pass


async def start(uid: int, kind: str = "pyrogram") -> dict:
    kind = "telethon" if str(kind).lower().startswith("tele") else "pyrogram"
    await cancel(uid)
    if not config.API_ID or not config.API_HASH:
        return {"ok": False, "step": "idle", "message": "الخدمة غير مهيّأة (API_ID/API_HASH)."}
    try:
        if kind == "telethon":
            from telethon import TelegramClient
            from telethon.sessions import StringSession

            client: Any = TelegramClient(StringSession(), config.API_ID, config.API_HASH)
            await client.connect()
        else:
            from pyrogram import Client

            client = Client("sessiongen_tmp", api_id=config.API_ID, api_hash=config.API_HASH, in_memory=True)
            await client.connect()
    except Exception as exc:  # noqa: BLE001
        log.warning("sessiongen start failed (%s): %s", kind, type(exc).__name__)
        return {"ok": False, "step": "idle", "message": f"تعذّر بدء العملية ({type(exc).__name__})."}
    _states[uid] = _Login(kind=kind, step="phone", client=client)
    label = "TG_STRING_SESSION (لأمر /call_inspect)" if kind == "telethon" else "SESSION_STRING"
    return {
        "ok": True,
        "step": "phone",
        "message": (
            f"🔐 توليد {label} لحسابك.\n\n"
            "أرسل رقم هاتف الحساب المساعد بصيغة دولية (مثال: +9627XXXXXXXX).\n"
            "للإلغاء: /cancel\n\n"
            "⚠️ لحسابك إنت فقط — لا تستعمله لحساب غيرك."
        ),
    }


async def submit(uid: int, value: str) -> dict:
    st = _states.get(uid)
    if not st:
        return {"ok": False, "step": "idle", "message": "ما في عملية نشطة. ابدأ بأمر /gensession."}
    if st.step == "phone":
        return await _do_phone(uid, st, value)
    if st.step == "code":
        return await _do_code(uid, st, value)
    if st.step == "password":
        return await _do_password(uid, st, value)
    return {"ok": False, "step": "idle", "message": "حالة غير معروفة. ابدأ من جديد بـ/gensession."}


async def _do_phone(uid: int, st: _Login, raw: str) -> dict:
    phone = re.sub(r"[\s\-()]", "", (raw or "").strip())
    if phone and not phone.startswith("+") and phone.isdigit():
        phone = "+" + phone
    if not _PHONE_RE.match(phone):
        return {"ok": True, "step": "phone", "message": "صيغة الرقم غير صحيحة. أرسلها دولية مثل +9627XXXXXXXX."}
    try:
        if st.kind == "telethon":
            sent = await st.client.send_code_request(phone)
        else:
            sent = await st.client.send_code(phone)
        st.phone = phone
        st.phone_code_hash = sent.phone_code_hash
        st.step = "code"
        return {"ok": True, "step": "code", "message": "تم طلب كود الدخول من Telegram. أرسل الكود هون (أرقام فقط)."}
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if "PhoneNumberInvalid" in name:
            return {"ok": True, "step": "phone", "message": "الرقم غير صالح وفق Telegram. جرّب رقم صحيح بصيغة دولية."}
        log.warning("send_code failed: %s", name)
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": f"تعذّر إرسال الكود ({name}). أعد /gensession."}


async def _do_code(uid: int, st: _Login, raw: str) -> dict:
    if not st.phone or not st.phone_code_hash:
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": "انقطعت العملية. أعد /gensession."}
    code = re.sub(r"[\s\-]", "", (raw or "").strip())
    if not _CODE_RE.match(code):
        return {"ok": True, "step": "code", "message": "الكود أرقام فقط (مثال: 12345). أعد إرساله."}
    try:
        if st.kind == "telethon":
            await st.client.sign_in(phone=st.phone, code=code, phone_code_hash=st.phone_code_hash)
        else:
            await st.client.sign_in(st.phone, st.phone_code_hash, code)
        return await _finalize(uid, st)
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if "SessionPasswordNeeded" in name:
            st.step = "password"
            return {"ok": True, "step": "password", "message": "الحساب محمي بكلمة مرور (2FA). أرسل كلمة المرور الآن."}
        if "PhoneCodeInvalid" in name:
            return {"ok": True, "step": "code", "message": "الكود غير صحيح. تأكّد منه وأعد إرساله."}
        if "PhoneCodeExpired" in name:
            await cancel(uid)
            return {"ok": False, "step": "idle", "message": "انتهت صلاحية الكود. أرسل /gensession لطلب كود جديد."}
        log.warning("sign_in failed: %s", name)
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": f"فشل إكمال الدخول ({name}). أعد /gensession."}


async def _do_password(uid: int, st: _Login, raw: str) -> dict:
    pw = (raw or "").strip()
    try:
        if st.kind == "telethon":
            await st.client.sign_in(password=pw)
        else:
            await st.client.check_password(pw)
        return await _finalize(uid, st)
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if "Password" in name and ("Invalid" in name or "Empty" in name):
            return {"ok": True, "step": "password", "message": "كلمة مرور 2FA غير صحيحة. أعد المحاولة أو /cancel."}
        log.warning("password step failed: %s", name)
        return {"ok": True, "step": "password", "message": "تعذّر التحقق. أعد المحاولة أو /cancel."}


async def _finalize(uid: int, st: _Login) -> dict:
    try:
        if st.kind == "telethon":
            session_str = st.client.session.save()
        else:
            session_str = await st.client.export_session_string()
        me = await st.client.get_me()
        name = getattr(me, "first_name", "") or "حساب"
        uname = f"@{me.username}" if getattr(me, "username", None) else "بدون يوزر"
        return {
            "ok": True,
            "step": "done",
            "name": f"{name} ({uname})",
            "session": session_str,
            "var": _VAR[st.kind],
            "message": f"✅ تم تسجيل الدخول: {name} ({uname})",
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("finalize failed: %s", type(exc).__name__)
        return {"ok": False, "step": "idle", "message": f"تعذّر إنهاء العملية ({type(exc).__name__}). أعد /gensession."}
    finally:
        await cancel(uid)
