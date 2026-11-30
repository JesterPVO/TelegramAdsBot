from __future__ import annotations

import asyncio
import os

from dotenv import load_dotenv

load_dotenv()

from bot_controller import create_bot_controller  # noqa: E402
from db import init_db, list_accounts  # noqa: E402
from engine import UserbotPool  # noqa: E402


async def main() -> None:
    await init_db()
    accounts = await list_accounts()
    print(f"[RelayCast] Loaded {len(accounts)} userbot account(s).")

    pool = UserbotPool()
    bot = create_bot_controller(pool)
    bot_token = os.getenv("BOT_TOKEN", "").strip()

    await bot.start(bot_token=bot_token)
    print("[RelayCast] Bot controller online. Send /help to your bot on Telegram.")

    scheduler_task = asyncio.create_task(pool.scheduler_loop())
    try:
        await bot.run_until_disconnected()
    finally:
        scheduler_task.cancel()
        await pool.disconnect_all()


if __name__ == "__main__":
    asyncio.run(main())
