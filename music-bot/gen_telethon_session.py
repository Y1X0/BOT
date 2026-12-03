"""
Generate the assistant account's TELETHON string session for /call_inspect.

Pyrogram's SESSION_STRING (gen_session.py) is NOT compatible with Telethon, so
assistant_ip_resolver.py needs its own session. Run this ONCE, locally, logged
in as the ASSISTANT account (the same extra number that joins voice chats —
NOT your main account, and NOT the bot):

    pip install telethon
    python gen_telethon_session.py

It asks for API_ID / API_HASH (from my.telegram.org), the assistant's phone
number, the login code Telegram sends, and the 2FA password if enabled. It
prints a string — put it in Render as TG_STRING_SESSION.
"""
import asyncio

from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    print("=== توليد جلسة Telethon للحساب المساعد (لأمر /call_inspect) ===")
    api_id = int(input("API_ID: ").strip())
    api_hash = input("API_HASH: ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    # start() يطلب رقم الهاتف وكود الدخول وكلمة 2FA إن وُجدت
    await client.start()
    try:
        me = await client.get_me()
        print(f"\n✅ تم تسجيل الدخول كـ: {me.first_name} (id={me.id})")
        print("\nTG_STRING_SESSION (انسخه كامل إلى Render):\n")
        print(client.session.save())
        print("\n⚠️ لا تشاركه مع أحد — يعطي وصولاً كاملاً لحساب المساعد.")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
