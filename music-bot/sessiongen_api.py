"""
Backend for the OWNER's phone-based SESSION_STRING generator — driven over the
streamer's HTTP API by the EXISTING management bot (NOT a separate bot).

The management bot owns the Telegram UI (it already talks to this service over
HTTP with the shared STREAMER_TOKEN). It collects the owner's phone / login code
/ 2FA password and relays each step here; this module performs the actual
Pyrogram user login and returns a SESSION_STRING compatible with
clients.py / SESSION_STRING.

SAFETY
    * The management bot gates this to the OWNER only (owner id + private chat);
      the HTTP routes are additionally protected by STREAMER_TOKEN.
    * This is a self-service generator for the owner's OWN account — never a
      collector of other people's login codes.
    * Phone / code / password / resulting session are never logged.

A step function returns a plain dict the bot can relay:
    {"ok": bool, "step": "phone"|"code"|"password"|"done"|"idle",
     "message": str, "session": <only when done>, "name": <only when done>}
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Dict, Optional

from pyrogram import Client
from pyrogram.errors import (
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberInvalid,
    SessionPasswordNeeded,
)

import config

log = logging.getLogger("sessiongen")

_PHONE_RE = re.compile(r"^\+?[1-9]\d{6,14}$")
_CODE_RE = re.compile(r"^\d{4,8}$")


@dataclass
class _Login:
    step: str  # phone | code | password
    client: Client
    phone: Optional[str] = None
    phone_code_hash: Optional[str] = None


# uid -> in-flight login. Only the owner ever reaches here (bot-gated).
_states: Dict[int, _Login] = {}


async def cancel(uid: int) -> None:
    st = _states.pop(uid, None)
    if st is None:
        return
    try:
        if st.client.is_connected:
            await st.client.disconnect()
    except Exception:  # noqa: BLE001 — best-effort teardown
        pass


async def start(uid: int) -> dict:
    await cancel(uid)
    if not config.API_ID or not config.API_HASH:
        return {"ok": False, "step": "idle", "message": "الخدمة غير مهيّأة (API_ID/API_HASH)."}
    try:
        temp = Client("sessiongen_tmp", api_id=config.API_ID, api_hash=config.API_HASH, in_memory=True)
        await temp.connect()
    except Exception as exc:  # noqa: BLE001
        log.warning("sessiongen start failed: %s", type(exc).__name__)
        return {"ok": False, "step": "idle", "message": f"تعذّر بدء العملية ({type(exc).__name__})."}
    _states[uid] = _Login(step="phone", client=temp)
    return {
        "ok": True,
        "step": "phone",
        "message": (
            "🔐 توليد SESSION_STRING لحسابك.\n\n"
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
        sent = await st.client.send_code(phone)
        st.phone = phone
        st.phone_code_hash = sent.phone_code_hash
        st.step = "code"
        return {"ok": True, "step": "code", "message": "تم طلب كود الدخول من Telegram. أرسل الكود هون (أرقام فقط)."}
    except PhoneNumberInvalid:
        return {"ok": True, "step": "phone", "message": "الرقم غير صالح وفق Telegram. جرّب رقم صحيح بصيغة دولية."}
    except Exception as exc:  # noqa: BLE001
        log.warning("send_code failed: %s", type(exc).__name__)
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": f"تعذّر إرسال الكود ({type(exc).__name__}). أعد /gensession."}


async def _do_code(uid: int, st: _Login, raw: str) -> dict:
    if not st.phone or not st.phone_code_hash:
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": "انقطعت العملية. أعد /gensession."}
    code = re.sub(r"[\s\-]", "", (raw or "").strip())
    if not _CODE_RE.match(code):
        return {"ok": True, "step": "code", "message": "الكود أرقام فقط (مثال: 12345). أعد إرساله."}
    try:
        await st.client.sign_in(st.phone, st.phone_code_hash, code)
        return await _finalize(uid, st)
    except PhoneCodeInvalid:
        return {"ok": True, "step": "code", "message": "الكود غير صحيح. تأكّد منه وأعد إرساله."}
    except PhoneCodeExpired:
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": "انتهت صلاحية الكود. أرسل /gensession لطلب كود جديد."}
    except SessionPasswordNeeded:
        st.step = "password"
        return {"ok": True, "step": "password", "message": "الحساب محمي بكلمة مرور (2FA). أرسل كلمة المرور الآن."}
    except Exception as exc:  # noqa: BLE001
        log.warning("sign_in failed: %s", type(exc).__name__)
        await cancel(uid)
        return {"ok": False, "step": "idle", "message": f"فشل إكمال الدخول ({type(exc).__name__}). أعد /gensession."}


async def _do_password(uid: int, st: _Login, raw: str) -> dict:
    try:
        await st.client.check_password((raw or "").strip())
        return await _finalize(uid, st)
    except PasswordHashInvalid:
        return {"ok": True, "step": "password", "message": "كلمة مرور 2FA غير صحيحة. أعد المحاولة أو /cancel."}
    except Exception as exc:  # noqa: BLE001
        log.warning("check_password failed: %s", type(exc).__name__)
        return {"ok": True, "step": "password", "message": "تعذّر التحقق. أعد المحاولة أو /cancel."}


async def _finalize(uid: int, st: _Login) -> dict:
    try:
        session_str = await st.client.export_session_string()
        me = await st.client.get_me()
        name = getattr(me, "first_name", "") or "حساب"
        uname = f"@{me.username}" if getattr(me, "username", None) else "بدون يوزر"
        return {
            "ok": True,
            "step": "done",
            "name": f"{name} ({uname})",
            "session": session_str,
            "message": f"✅ تم تسجيل الدخول: {name} ({uname})",
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("finalize failed: %s", type(exc).__name__)
        return {"ok": False, "step": "idle", "message": f"تعذّر إنهاء العملية ({type(exc).__name__}). أعد /gensession."}
    finally:
        await cancel(uid)
