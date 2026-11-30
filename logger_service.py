from __future__ import annotations

import asyncio
import html
import os
from typing import Optional

from telethon import TelegramClient
from telethon.sessions import StringSession

from db import get_all_settings, set_setting

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()


def _parse_chat_entity(raw_id: str) -> int | str:
    cleaned = raw_id.strip()
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    if cleaned.startswith("https://t.me/"):
        cleaned = "@" + cleaned[len("https://t.me/") :].strip("/")
    elif cleaned.startswith("t.me/"):
        cleaned = "@" + cleaned[len("t.me/") :].strip("/")
    return cleaned


class LoggerService:
    """Dedicated Logger Bot service with live hot-reload & fallback to controller bot."""

    def __init__(self) -> None:
        self._fallback_bot: Optional[TelegramClient] = None
        self._logger_client: Optional[TelegramClient] = None
        self._active_token: str = ""
        self._lock = asyncio.Lock()
        self.last_error: str = ""

    def attach_fallback_bot(self, bot: TelegramClient) -> None:
        self._fallback_bot = bot

    async def get_config(self) -> dict[str, str]:
        db_cfg = await get_all_settings()
        env_token = os.getenv("LOGGER_BOT_TOKEN", "").strip()
        env_chat = os.getenv("LOG_CHAT_ID", "").strip()

        custom_token = db_cfg.get("logger_bot_token", "").strip()
        effective_token = custom_token or env_token
        token_source = "custom" if custom_token else ("env" if env_token else "fallback")

        log_chat_id = db_cfg.get("log_chat_id", "").strip() or env_chat
        enabled_default = "1" if log_chat_id else "0"
        enabled = db_cfg.get("logger_enabled", enabled_default) == "1"
        verbosity = db_cfg.get("logger_verbosity", "all")

        return {
            "enabled": "1" if enabled else "0",
            "custom_token": custom_token,
            "effective_token": effective_token,
            "token_source": token_source,
            "log_chat_id": log_chat_id,
            "verbosity": verbosity,
        }

    async def start_or_reload(self) -> tuple[bool, str]:
        async with self._lock:
            cfg = await self.get_config()
            token = cfg["effective_token"]

            if not token:
                await self._disconnect_dedicated()
                self.last_error = ""
                return True, "Using Controller Bot as logger fallback"

            if self._logger_client and self._logger_client.is_connected() and self._active_token == token:
                return True, "Logger Bot already connected"

            await self._disconnect_dedicated()
            try:
                client = TelegramClient(StringSession(), API_ID, API_HASH, connection_retries=2)
                await client.start(bot_token=token)
                self._logger_client = client
                self._active_token = token
                self.last_error = ""
                me = await client.get_me()
                uname = f"@{me.username}" if getattr(me, "username", None) else str(me.id)
                return True, f"Connected as {uname}"
            except Exception as exc:
                self._logger_client = None
                self._active_token = ""
                self.last_error = str(exc)
                return False, str(exc)

    async def _disconnect_dedicated(self) -> None:
        if self._logger_client is not None:
            try:
                if self._logger_client.is_connected():
                    await self._logger_client.disconnect()
            except Exception:
                pass
            self._logger_client = None
            self._active_token = ""

    async def shutdown(self) -> None:
        async with self._lock:
            await self._disconnect_dedicated()

    async def _get_sender_client(self) -> Optional[TelegramClient]:
        cfg = await self.get_config()
        if cfg["effective_token"]:
            if not self._logger_client or not self._logger_client.is_connected():
                await self.start_or_reload()
            if self._logger_client and self._logger_client.is_connected():
                return self._logger_client
        if self._fallback_bot and self._fallback_bot.is_connected():
            return self._fallback_bot
        return None

    async def send_raw(self, html_text: str, force: bool = False) -> tuple[bool, str]:
        cfg = await self.get_config()
        if not force and cfg["enabled"] != "1":
            return False, "Logger disabled"
        if not cfg["log_chat_id"]:
            return False, "Log Chat ID not configured"

        client = await self._get_sender_client()
        if client is None:
            return False, "No connected bot available for logging"

        entity = _parse_chat_entity(cfg["log_chat_id"])
        try:
            await client.send_message(entity, html_text, parse_mode="html", link_preview=False)
            self.last_error = ""
            return True, "Sent"
        except Exception as exc:
            self.last_error = str(exc)
            return False, str(exc)

    async def send_test_log(self) -> tuple[bool, str]:
        cfg = await self.get_config()
        source = "Dedicated Logger Bot" if cfg["effective_token"] else "Controller Bot (Fallback)"
        msg = (
            "🧪 <b>RelayCast Logger Test</b>\n"
            f"• <b>Sender:</b> {html.escape(source)}\n"
            f"• <b>Log Chat:</b> <code>{html.escape(cfg['log_chat_id'] or 'unset')}</code>\n"
            f"• <b>Verbosity:</b> <code>{html.escape(cfg['verbosity'])}</code>\n"
            "✅ Logger integration is working properly."
        )
        return await self.send_raw(msg, force=True)

    async def log_event(self, title: str, details: str, icon: str = "📡") -> None:
        msg = f"{icon} <b>{html.escape(title)}</b>\n{details}"
        await self.send_raw(msg)

    async def log_dispatch(
        self,
        campaign_label: str,
        account_label: str,
        target_label: str,
        ok: bool,
        error: str = "",
    ) -> None:
        cfg = await self.get_config()
        if cfg["enabled"] != "1" or not cfg["log_chat_id"]:
            return
        if ok and cfg["verbosity"] == "summary_error":
            return

        status_line = "✅ <b>SENT</b>" if ok else "❌ <b>FAILED</b>"
        msg = (
            f"{status_line} | <b>{html.escape(campaign_label)}</b>\n"
            f"• <b>Sender:</b> {html.escape(account_label)}\n"
            f"• <b>Target:</b> <code>{html.escape(target_label)}</code>"
        )
        if error:
            msg += f"\n• <b>Error:</b> <code>{html.escape(error[:250])}</code>"
        await self.send_raw(msg)

    async def log_campaign_summary(
        self,
        campaign_name: str,
        sent: int,
        failed: int,
        duration_sec: int,
        next_run_min: int,
    ) -> None:
        schedule_txt = f"Next cycle in {next_run_min}m" if next_run_min > 0 else "One-shot completed"
        msg = (
            f"📊 <b>Campaign Cycle Finished: {html.escape(campaign_name)}</b>\n"
            f"• <b>Sent:</b> {sent}  |  <b>Failed:</b> {failed}\n"
            f"• <b>Duration:</b> {duration_sec}s\n"
            f"• <b>Schedule:</b> {html.escape(schedule_txt)}"
        )
        await self.send_raw(msg)

    async def set_token_and_reload(self, token: str) -> tuple[bool, str]:
        await set_setting("logger_bot_token", token.strip())
        return await self.start_or_reload()
