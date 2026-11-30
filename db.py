from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

import aiosqlite

DB_PATH = os.getenv("DB_PATH", "adbot.db")


@asynccontextmanager
async def get_db() -> AsyncIterator[aiosqlite.Connection]:
    db = await aiosqlite.connect(DB_PATH, timeout=15.0)
    try:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        yield db
    finally:
        await db.close()


async def _ensure_column(db: aiosqlite.Connection, table: str, column: str, ddl: str) -> None:
    async with db.execute(f"PRAGMA table_info({table})") as cur:
        cols = {row[1] for row in await cur.fetchall()}
    if column not in cols:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


async def init_db() -> None:
    async with get_db() as db:
        await db.execute("PRAGMA journal_mode = WAL")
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
                total_sent INTEGER NOT NULL DEFAULT 0,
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
                group_link TEXT NOT NULL DEFAULT '',
                invite_hash TEXT NOT NULL DEFAULT '',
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
                target_scope TEXT NOT NULL DEFAULT 'all',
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
                target_id INTEGER NOT NULL,
                PRIMARY KEY (campaign_id, target_id),
                FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE,
                FOREIGN KEY (target_id) REFERENCES targets(id) ON DELETE CASCADE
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
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            )
            """
        )

        # Safe migrations for pre-existing databases
        await _ensure_column(db, "accounts", "total_sent", "total_sent INTEGER NOT NULL DEFAULT 0")
        await _ensure_column(db, "targets", "group_link", "group_link TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "targets", "invite_hash", "invite_hash TEXT NOT NULL DEFAULT ''")
        await _ensure_column(db, "campaigns", "target_scope", "target_scope TEXT NOT NULL DEFAULT 'all'")

        async with db.execute("PRAGMA table_info(campaign_targets)") as cur:
            ct_cols = {row[1] for row in await cur.fetchall()}
        if "chat_id" in ct_cols and "target_id" not in ct_cols:
            await db.execute(
                """
                CREATE TABLE campaign_targets_v2 (
                    campaign_id INTEGER NOT NULL,
                    target_id INTEGER NOT NULL,
                    PRIMARY KEY (campaign_id, target_id),
                    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE,
                    FOREIGN KEY (target_id) REFERENCES targets(id) ON DELETE CASCADE
                )
                """
            )
            await db.execute(
                """
                INSERT OR IGNORE INTO campaign_targets_v2 (campaign_id, target_id)
                SELECT ct.campaign_id, t.id
                FROM campaign_targets ct
                JOIN targets t ON t.chat_id = ct.chat_id
                """
            )
            await db.execute("DROP TABLE campaign_targets")
            await db.execute("ALTER TABLE campaign_targets_v2 RENAME TO campaign_targets")
            await db.execute(
                """
                UPDATE campaigns
                SET target_scope = 'selected'
                WHERE id IN (SELECT DISTINCT campaign_id FROM campaign_targets)
                """
            )

        await db.commit()


def _today_utc() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


# ─────────────────────────── Settings ───────────────────────────

async def get_setting(key: str, default: str = "") -> str:
    async with get_db() as db:
        async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return str(row["value"]) if row else default


async def set_setting(key: str, value: str) -> None:
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await db.commit()


async def get_all_settings() -> dict[str, str]:
    async with get_db() as db:
        async with db.execute("SELECT key, value FROM settings") as cur:
            return {str(r["key"]): str(r["value"]) for r in await cur.fetchall()}


# ─────────────────────────── Accounts ───────────────────────────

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
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO accounts (
                label, phone, username, telegram_id, session_string,
                status, cooldown_until, daily_sent, daily_limit, total_sent, last_reset_date, created_at
            ) VALUES (?, ?, ?, ?, ?, 'active', 0, 0, ?, 0, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET
                label = excluded.label,
                username = excluded.username,
                telegram_id = excluded.telegram_id,
                session_string = excluded.session_string,
                daily_limit = excluded.daily_limit,
                status = 'active',
                cooldown_until = 0,
                last_error = ''
            """,
            (label, phone, username, telegram_id, session_string, daily_limit, today, now),
        )
        await db.commit()
        async with db.execute("SELECT id FROM accounts WHERE phone = ?", (phone,)) as cur:
            row = await cur.fetchone()
            return int(row["id"]) if row else 0


async def list_accounts() -> list[dict[str, Any]]:
    today = _today_utc()
    now = int(time.time())
    async with get_db() as db:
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


async def get_account(account_id: int) -> Optional[dict[str, Any]]:
    accounts = await list_accounts()
    for acc in accounts:
        if int(acc["id"]) == account_id:
            return acc
    return None


async def set_account_status(account_id: int, status: str) -> bool:
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE accounts SET status = ?, cooldown_until = 0 WHERE id = ?",
            (status, account_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def set_account_daily_limit(account_id: int, daily_limit: int) -> bool:
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE accounts SET daily_limit = ? WHERE id = ?",
            (max(1, daily_limit), account_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def delete_account(account_id: int) -> bool:
    async with get_db() as db:
        cur = await db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        await db.commit()
        return cur.rowcount > 0


async def set_account_cooldown(account_id: int, seconds: int, reason: str) -> None:
    until = int(time.time()) + max(10, seconds)
    async with get_db() as db:
        await db.execute(
            "UPDATE accounts SET status = 'cooldown', cooldown_until = ?, last_error = ? WHERE id = ?",
            (until, reason[:300], account_id),
        )
        await db.commit()


async def mark_account_sent(account_id: int) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE accounts SET daily_sent = daily_sent + 1, total_sent = total_sent + 1, last_error = '' WHERE id = ?",
            (account_id,),
        )
        await db.commit()


# ─────────────────────────── Targets / Group Links ───────────────────────────

async def add_target(
    chat_id: str,
    title: str = "",
    group_link: str = "",
    invite_hash: str = "",
) -> int:
    now = int(time.time())
    clean_id = chat_id.strip()
    clean_title = title.strip()
    clean_link = group_link.strip()
    clean_hash = invite_hash.strip()

    async with get_db() as db:
        if clean_link:
            async with db.execute(
                "SELECT id FROM targets WHERE chat_id = ? OR group_link = ?",
                (clean_id, clean_link),
            ) as cur:
                existing = await cur.fetchone()
                if existing:
                    tid = int(existing["id"])
                    await db.execute(
                        """
                        UPDATE targets SET
                            title = CASE WHEN ? != '' THEN ? ELSE title END,
                            group_link = CASE WHEN ? != '' THEN ? ELSE group_link END,
                            invite_hash = CASE WHEN ? != '' THEN ? ELSE invite_hash END,
                            enabled = 1
                        WHERE id = ?
                        """,
                        (clean_title, clean_title, clean_link, clean_link, clean_hash, clean_hash, tid),
                    )
                    await db.commit()
                    return tid

        await db.execute(
            """
            INSERT INTO targets (chat_id, title, group_link, invite_hash, enabled, created_at)
            VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE targets.title END,
                group_link = CASE WHEN excluded.group_link != '' THEN excluded.group_link ELSE targets.group_link END,
                invite_hash = CASE WHEN excluded.invite_hash != '' THEN excluded.invite_hash ELSE targets.invite_hash END,
                enabled = 1
            """,
            (clean_id, clean_title, clean_link, clean_hash, now),
        )
        await db.commit()
        async with db.execute("SELECT id FROM targets WHERE chat_id = ?", (clean_id,)) as cur:
            row = await cur.fetchone()
            return int(row["id"]) if row else 0


async def get_target(target_id: int) -> Optional[dict[str, Any]]:
    async with get_db() as db:
        async with db.execute("SELECT * FROM targets WHERE id = ?", (target_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def toggle_target_enabled(target_id: int) -> Optional[bool]:
    async with get_db() as db:
        async with db.execute("SELECT enabled FROM targets WHERE id = ?", (target_id,)) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            new_val = 0 if int(row["enabled"]) else 1
        await db.execute("UPDATE targets SET enabled = ? WHERE id = ?", (new_val, target_id))
        await db.commit()
        return bool(new_val)


async def reso
