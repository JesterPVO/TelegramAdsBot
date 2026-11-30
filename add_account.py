from __future__ import annotations

import asyncio
import getpass
import os

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

from db import init_db, list_accounts, upsert_account

load_dotenv()

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
DEFAULT_DAILY_LIMIT = int(os.getenv("DEFAULT_DAILY_LIMIT", "80"))


async def add_userbot_account() -> None:
    if not API_ID or not API_HASH:
        raise SystemExit("Missing API_ID or API_HASH in your .env file.")

    await init_db()

    label = input("Account label (e.g. Promo Acc 1): ").strip() or "Promo Account"
    phone = input("Phone number with country code (e.g. +15551234567): ").strip()
    daily_raw = input(f"Daily message limit [{DEFAULT_DAILY_LIMIT}]: ").strip()
    daily_limit = int(daily_raw) if daily_raw.isdigit() else DEFAULT_DAILY_LIMIT

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()

    try:
        if not await client.is_user_authorized():
            await client.send_code_request(phone)
            code = input("Enter the login code Telegram sent you: ").strip()
            try:
                await client.sign_in(phone=phone, code=code)
            except SessionPasswordNeededError:
                pwd = getpass.getpass("Two-Step Verification password: ")
                await client.sign_in(password=pwd)

        me = await client.get_me()
        session_str = client.session.save()
        username = f"@{me.username}" if getattr(me, "username", None) else ""
        account_id = await upsert_account(
            label=label,
            phone=phone,
            username=username,
            telegram_id=int(me.id),
            session_string=session_str,
            daily_limit=daily_limit,
        )
        print(f"Saved userbot #{account_id}: {label} ({username or me.id})")

        accounts = await list_accounts()
        print(f"Total userbot accounts in pool: {len(accounts)}")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(add_userbot_account())
