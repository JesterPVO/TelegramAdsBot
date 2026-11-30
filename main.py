from __future__ import annotations

import asyncio
import html
import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = "9270545890:AAHu1VAbNmMhwezrN7SWB-T4D0SUJDLYeIU"
os.environ["BOT_TOKEN"] = BOT_TOKEN

from bot_controller import create_bot_controller  # noqa: E402
from db import init_db, list_accounts  # noqa: E402
from engine import UserbotPool  # noqa: E402
from logger_service import LoggerService  # noqa: E402


async def main() -> None:
    await init_db()
    accounts = await list_accounts()
    print(f"[RelayCast] Loaded {len(accounts)} userbot account(s).")

    logger_service = LoggerService()
    pool = UserbotPool(logger_service=logger_service)
    bot = create_bot_controller(pool)

    await bot.start(bot_token=BOT_TOKEN)
    ok_log, log_status = await logger_service.start_or_reload()
    print(f"[RelayCast] Logger status: {log_status}" if ok_log else f"[RelayCast] Logger warning: {log_status}")
    print("[RelayCast] Bot controller online. Send /start or /help to your bot on Telegram.")

    await logger_service.log_event(
        "RelayCast AdBot Online",
        f"• <b>Userbots Loaded:</b> {len(accounts)}\n• <b>Logger:</b> {html.escape(log_status)}",
        icon="🟢",
    )

    scheduler_task = asyncio.create_task(pool.scheduler_loop())
    try:
        await bot.run_until_disconnected()
    finally:
        scheduler_task.cancel()
        await asyncio.gather(scheduler_task, return_exceptions=True)
        await logger_service.shutdown()
        await pool.disconnect_all()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[RelayCast] Stopped cleanly.")
