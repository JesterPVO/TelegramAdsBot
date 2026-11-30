from __future__ import annotations

import asyncio
import os
import random
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

from telethon import TelegramClient
from telethon.errors import ChatWriteForbiddenError, FloodWaitError, PeerFloodError
from telethon.sessions import StringSession

from db import (
    get_campaign_target_ids,
    get_due_campaigns,
    list_accounts,
    list_targets,
    log_dispatch,
    mark_account_sent,
    set_account_cooldown,
    update_campaign_after_dispatch,
    update_target_status,
)

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()

_SPINTAX_PATTERN = re.compile(r"\{([^{}]+)\}")


def render_spintax(template: str) -> str:
    """Resolves {option A|option B|option C} spintax variations."""
    text = template
    while True:
        match = _SPINTAX_PATTERN.search(text)
        if not match:
            break
        choices = match.group(1).split("|")
        text = text[: match.start()] + random.choice(choices) + text[match.end() :]
    return text


def is_valid_media_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def parse_chat_entity(raw_id: str) -> int | str:
    cleaned = raw_id.strip()
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return cleaned


class UserbotPool:
    """Manages Telethon userbot clients and optional bot-sender dispatch across myids."""

    def __init__(self) -> None:
        self._clients: dict[int, TelegramClient] = {}
        self._bot_client: Optional[TelegramClient] = None
        self._running_campaigns: set[int] = set()

    def attach_bot_client(self, bot: TelegramClient) -> None:
        self._bot_client = bot

    async def get_client(self, account: dict[str, Any]) -> TelegramClient:
        account_id = int(account["id"])
        client = self._clients.get(account_id)
        if client is None:
            client = TelegramClient(
                StringSession(account["session_string"]),
                API_ID,
                API_HASH,
                connection_retries=3,
            )
            self._clients[account_id] = client

        if not client.is_connected():
            await client.connect()
        return client

    async def disconnect_all(self) -> None:
        for client in self._clients.values():
            if client.is_connected():
                await client.disconnect()
        self._clients.clear()

    async def sync_dialogs_to_targets(self, account: dict[str, Any], limit: int = 80) -> list[tuple[str, str]]:
        client = await self.get_client(account)
        dialogs = await client.get_dialogs(limit=limit)
        found: list[tuple[str, str]] = []
        for dialog in dialogs:
            if dialog.is_group or dialog.is_channel:
                chat_id = str(dialog.id)
                title = dialog.name or chat_id
                found.append((chat_id, title))
        return found

    async def send_via_userbot(
        self,
        account: dict[str, Any],
        target_chat_id: str,
        message_text: str,
        media_url: str = "",
    ) -> tuple[bool, str]:
        client = await self.get_client(account)
        entity = parse_chat_entity(target_chat_id)
        try:
            if is_valid_media_url(media_url):
                await client.send_file(entity, media_url, caption=message_text, parse_mode="md")
            else:
                await client.send_message(entity, message_text, parse_mode="md")
            return True, ""
        except FloodWaitError as exc:
            await set_account_cooldown(int(account["id"]), exc.seconds + 15, f"FloodWait {exc.seconds}s")
            return False, f"FloodWait ({exc.seconds}s)"
        except PeerFloodError:
            await set_account_cooldown(int(account["id"]), 3600, "PeerFlood limit")
            return False, "PeerFlood limit — cooled down 1h"
        except ChatWriteForbiddenError:
            return False, "Write forbidden in target chat"
        except Exception as exc:
            return False, str(exc)

    async def send_via_bot(
        self,
        target_chat_id: str,
        message_text: str,
        media_url: str = "",
    ) -> tuple[bool, str]:
        if self._bot_client is None or not self._bot_client.is_connected():
            return False, "Bot client is not connected"
        entity = parse_chat_entity(target_chat_id)
        try:
            if is_valid_media_url(media_url):
                await self._bot_client.send_file(entity, media_url, caption=message_text, parse_mode="md")
            else:
                await self._bot_client.send_message(entity, message_text, parse_mode="md")
            return True, ""
        except FloodWaitError as exc:
            await asyncio.sleep(min(exc.seconds, 60))
            return False, f"Bot FloodWait ({exc.seconds}s)"
        except Exception as exc:
            return False, str(exc)

    def _pick_account(
        self,
        eligible: list[dict[str, Any]],
        rotation_index: int,
    ) -> tuple[Optional[dict[str, Any]], int]:
        if not eligible:
            return None, rotation_index
        chosen = eligible[rotation_index % len(eligible)]
        return chosen, rotation_index + 1

    async def run_campaign_once(self, campaign: dict[str, Any]) -> tuple[int, int]:
        cid = int(campaign["id"])
        if cid in self._running_campaigns:
            return 0, 0
        self._running_campaigns.add(cid)

        sent_count = 0
        failed_count = 0
        rot_idx = int(campaign["rotation_index"])
        mode = campaign["sender_mode"]

        try:
            all_targets = await list_targets(only_enabled=True)
            configured_ids = await get_campaign_target_ids(cid)
            targets = [t for t in all_targets if not configured_ids or t["chat_id"] in configured_ids]

            for target in targets:
                rendered = render_spintax(campaign["message_template"]).replace(
                    "{{title}}", target.get("title") or target["chat_id"]
                )

                use_bot = mode == "bot"
                if mode == "hybrid" and rot_idx % 2 == 1 and self._bot_client is not None:
                    use_bot = True

                if use_bot:
                    ok, err = await self.send_via_bot(
                        target_chat_id=target["chat_id"],
                        message_text=rendered,
                        media_url=campaign.get("media_url") or "",
                    )
                    rot_idx += 1
                    if ok:
                        sent_count += 1
                        await update_target_status(target["chat_id"], "sent")
                        await log_dispatch(cid, None, "Controller Bot", target["chat_id"], "sent")
                    else:
                        failed_count += 1
                        await update_target_status(target["chat_id"], "failed")
                        await log_dispatch(cid, None, "Controller Bot", target["chat_id"], "failed", err)
                else:
                    accounts = await list_accounts()
                    eligible = [
                        acc
                        for acc in accounts
                        if acc["status"] == "active" and int(acc["daily_sent"]) < int(acc["daily_limit"])
                    ]
                    account, rot_idx = self._pick_account(eligible, rot_idx)
                    if account is None:
                        await log_dispatch(
                            cid,
                            None,
                            "No healthy account",
                            target["chat_id"],
                            "failed",
                            "All userbot accounts are paused, in cooldown, or at daily limit",
                        )
                        failed_count += 1
                        break

                    ok, err = await self.send_via_userbot(
                        account=account,
                        target_chat_id=target["chat_id"],
                        message_text=rendered,
                        media_url=campaign.get("media_url") or "",
                    )
                    if ok:
                        sent_count += 1
                        await mark_account_sent(int(account["id"]))
                        await update_target_status(target["chat_id"], "sent")
                        await log_dispatch(cid, int(account["id"]), account["label"], target["chat_id"], "sent")
                    else:
                        failed_count += 1
                        await update_target_status(target["chat_id"], "failed")
                        await log_dispatch(cid, int(account["id"]), account["label"], target["chat_id"], "failed", err)

                delay = random.randint(int(campaign["delay_min_sec"]), int(campaign["delay_max_sec"]))
                await asyncio.sleep(delay)

            interval_min = int(campaign["cycle_interval_min"])
            if interval_min > 0:
                next_run = int(time.time()) + interval_min * 60
                await update_campaign_after_dispatch(cid, sent_count, failed_count, rot_idx, next_run, completed=False)
            else:
                await update_campaign_after_dispatch(cid, sent_count, failed_count, rot_idx, 0, completed=True)
        finally:
            self._running_campaigns.discard(cid)

        return sent_count, failed_count

    async def broadcast_now(self, message_template: str) -> tuple[int, int]:
        targets = await list_targets(only_enabled=True)
        sent = 0
        failed = 0
        rot = 0
        for target in targets:
            accounts = await list_accounts()
            eligible = [
                a for a in accounts if a["status"] == "active" and int(a["daily_sent"]) < int(a["daily_limit"])
            ]
            account, rot = self._pick_account(eligible, rot)
            rendered = render_spintax(message_template)

            if account is not None:
                ok, err = await self.send_via_userbot(account, target["chat_id"], rendered)
                if ok:
                    sent += 1
                    await mark_account_sent(int(account["id"]))
                    await log_dispatch(None, int(account["id"]), account["label"], target["chat_id"], "sent")
                else:
                    failed += 1
                    await log_dispatch(None, int(account["id"]), account["label"], target["chat_id"], "failed", err)
            elif self._bot_client is not None:
                ok, err = await self.send_via_bot(target["chat_id"], rendered)
                if ok:
                    sent += 1
                    await log_dispatch(None, None, "Controller Bot", target["chat_id"], "sent")
                else:
                    failed += 1
                    await log_dispatch(None, None, "Controller Bot", target["chat_id"], "failed", err)
            else:
                failed += 1
            await asyncio.sleep(random.randint(15, 30))
        return sent, failed

    async def scheduler_loop(self) -> None:
        while True:
            try:
                due = await get_due_campaigns()
                for campaign in due:
                    asyncio.create_task(self.run_campaign_once(campaign))
            except Exception as exc:
                print(f"[scheduler] error: {exc}")
            await asyncio.sleep(5)
