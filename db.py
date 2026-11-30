from __future__ import annotations

import os
import time
from typing import Any, Optional

import aiosqlite

DB_PATH = os.getenv("DB_PATH", "adbot.db")


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                phone TEXT UNIQUE NOT NULL,
                username TEXT DEFAULT '',
                telegram_id INTEGER DEFAULT 0,
                session_string TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                cooldown_until INTEGER DEFAULT 0,
                daily_sent INTEGER NOT NULL DEFAULT 0,
                daily_limit INTEGER NOT NULL DEFAULT 80,
                last_reset_date TEXT NOT NULL DEFAULT '',
                last_error TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_sent_at INTEGER DEFAULT 0,
                last_status TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                message_template TEXT NOT NULL,
                media_url TEXT DEFAULT '',
                sender_mode TEXT NOT NULL DEFAULT 'userbot',
                delay_min_sec INTEGER NOT NULL DEFAULT 20,
                delay_max_sec INTEGER NOT NULL DEFAULT 45,
                cycle_interval_min INTEGER NOT NULL DEFAULT 60,
                status TEXT NOT NULL DEFAULT 'paused',
                next_run_at INTEGER DEFAULT 0,
                last_run_at INTEGER DEFAULT 0,
                rotation_index INTEGER NOT NULL DEFAULT 0,
                total_sent INTEGER NOT NULL DEFAULT 0,
                total_failed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS campaign_targets (
                campaign_id INTEGER NOT NULL,
                chat_id TEXT NOT NULL,
                PRIMARY KEY (campaign_id, chat_id),
                FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS dispatch_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER,
                account_id INTEGER,
                account_label TEXT NOT NULL,
                target_chat_id TEXT NOT NULL,
                status TEXT NOT NULL,
                error_message TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """
        )
        await db.commit()


def _today_utc() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


async def upsert_account(
    label: str,
    phone: str,
    username: str,
    telegram_id: int,
    session_string: str,
    daily_limit: int = 80,
) -> int:
    now = int(time.time())
    today = _today_utc()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO accounts (
                label, phone, username, telegram_id, session_string,
                status, cooldown_until, daily_sent, daily_limit, last_reset_date, created_at
            ) VALUES (?, ?, ?, ?, ?, 'active', 0, 0, ?, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET
                label = excluded.label,
                username = excluded.username,
                telegram_id = excluded.telegram_id,
                session_string = excluded.session_string,
                status = 'active',
                cooldown_until = 0,
                last_error = ''
            """,
            (label, phone, username, telegram_id, session_string, daily_limit, today, now),
        )
        await db.commit()
        async with db.execute("SELECT id FROM accounts WHERE phone = ?", (phone,)) as cur:
            row = await cur.fetchone()
            return int(row[0]) if row else 0


async def list_accounts() -> list[dict[str, Any]]:
    today = _today_utc()
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "UPDATE accounts SET daily_sent = 0, last_reset_date = ? WHERE last_reset_date != ?",
            (today, today),
        )
        await db.execute(
            "UPDATE accounts SET status = 'active', cooldown_until = 0 WHERE status = 'cooldown' AND cooldown_until <= ?",
            (now,),
        )
        await db.commit()
        async with db.execute("SELECT * FROM accounts ORDER BY id ASC") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_account_status(account_id: int, status: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE accounts SET status = ?, cooldown_until = 0 WHERE id = ?",
            (status, account_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def set_account_cooldown(account_id: int, seconds: int, reason: str) -> None:
    until = int(time.time()) + max(10, seconds)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE accounts SET status = 'cooldown', cooldown_until = ?, last_error = ? WHERE id = ?",
            (until, reason[:300], account_id),
        )
        await db.commit()


async def mark_account_sent(account_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE accounts SET daily_sent = daily_sent + 1, last_error = '' WHERE id = ?",
            (account_id,),
        )
        await db.commit()


async def add_target(chat_id: str, title: str = "") -> None:
    now = int(time.time())
    clean_id = chat_id.strip()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO targets (chat_id, title, enabled, created_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE targets.title END,
                enabled = 1
            """,
            (clean_id, title.strip(), now),
        )
        await db.commit()


async def remove_target(chat_id: str) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM targets WHERE chat_id = ?", (chat_id.strip(),))
        await db.commit()
        return cur.rowcount > 0


async def list_targets(only_enabled: bool = True) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        query = (
            "SELECT * FROM targets WHERE enabled = 1 ORDER BY id ASC"
            if only_enabled
            else "SELECT * FROM targets ORDER BY id ASC"
        )
        async with db.execute(query) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def update_target_status(chat_id: str, status: str) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE targets SET last_sent_at = ?, last_status = ? WHERE chat_id = ?",
            (now, status, chat_id),
        )
        await db.commit()


async def create_campaign(
    name: str,
    message_template: str,
    cycle_interval_min: int = 60,
    delay_min_sec: int = 20,
    delay_max_sec: int = 45,
    sender_mode: str = "userbot",
    media_url: str = "",
    target_ids: Optional[list[str]] = None,
) -> int:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO campaigns (
                name, message_template, media_url, sender_mode,
                delay_min_sec, delay_max_sec, cycle_interval_min, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'paused', ?)
            """,
            (
                name.strip(),
                message_template,
                media_url.strip(),
                sender_mode,
                max(5, delay_min_sec),
                max(delay_min_sec, delay_max_sec),
                max(0, cycle_interval_min),
                now,
            ),
        )
        campaign_id = int(cur.lastrowid or 0)
        for chat_id in target_ids or []:
            clean_id = chat_id.strip()
            if clean_id:
                await db.execute(
                    "INSERT OR IGNORE INTO campaign_targets (campaign_id, chat_id) VALUES (?, ?)",
                    (campaign_id, clean_id),
                )
        await db.commit()
        return campaign_id


async def get_campaign_target_ids(campaign_id: int) -> set[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT chat_id FROM campaign_targets WHERE campaign_id = ?",
            (campaign_id,),
        ) as cur:
            rows = await cur.fetchall()
            return {str(r[0]) for r in rows}


async def set_campaign_mode(campaign_id: int, sender_mode: str) -> bool:
    if sender_mode not in ("userbot", "bot", "hybrid"):
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE campaigns SET sender_mode = ? WHERE id = ?",
            (sender_mode, campaign_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def list_campaigns() -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM campaigns ORDER BY id ASC") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_due_campaigns() -> list[dict[str, Any]]:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM campaigns WHERE status = 'active' AND (next_run_at = 0 OR next_run_at <= ?)",
            (now,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def set_campaign_status(campaign_id: int, status: str, run_immediately: bool = False) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        if run_immediately:
            cur = await db.execute(
                "UPDATE campaigns SET status = ?, next_run_at = 0 WHERE id = ?",
                (status, campaign_id),
            )
        else:
            cur = await db.execute(
                "UPDATE campaigns SET status = ? WHERE id = ?",
                (status, campaign_id),
            )
        await db.commit()
        return cur.rowcount > 0


async def update_campaign_after_dispatch(
    campaign_id: int,
    sent_delta: int,
    failed_delta: int,
    rotation_index: int,
    next_run_at: int,
    completed: bool = False,
) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        status_clause = ", status = 'completed'" if completed else ""
        await db.execute(
            f"""
            UPDATE campaigns SET
                total_sent = total_sent + ?,
                total_failed = total_failed + ?,
                rotation_index = ?,
                last_run_at = ?,
                next_run_at = ?
                {status_clause}
            WHERE id = ?
            """,
            (sent_delta, failed_delta, rotation_index, now, next_run_at, campaign_id),
        )
        await db.commit()


async def log_dispatch(
    campaign_id: Optional[int],
    account_id: Optional[int],
    account_label: str,
    target_chat_id: str,
    status: str,
    error_message: str = "",
) -> None:
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO dispatch_logs (
                campaign_id, account_id, account_label, target_chat_id, status, error_message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (campaign_id, account_id, account_label, target_chat_id, status, error_message[:400], now),
        )
        await db.commit()


async def list_recent_logs(limit: int = 15) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM dispatch_logs ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 50)),),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
