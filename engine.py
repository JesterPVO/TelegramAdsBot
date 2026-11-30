from __future__ import annotations

import asyncio
import html
import os
import random
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

from telethon import TelegramClient, utils as tg_utils
from telethon.errors import (
    ChannelPrivateError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    PeerFloodError,
    UserAlreadyParticipantError,
    UserNotParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import ChatInviteAlready

from db import (
    get_campaign,
    get_campaign_target_ids,
    get_due_campaigns,
    get_setting,
    list_accounts,
    list_targets,
    log_dispatch,
    mark_account_sent,
    resolve_target_identity,
    set_account_cooldown,
    update_campaign_after_dispatch,
    update_target_status,
)
from logger_service import LoggerService

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()

_SPINTAX_PATTERN = re.compile(r"\{([^{}]+)\}")
_TG_INVITE_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)(?:[/?].*)?$",
    re.IGNORECASE,
)
_TG_PRIVATE_POST_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/c/(\d+)(?:/\d+)?(?:[/?].*)?$",
    re.IGNORECASE,
)
_TG_PUBLIC_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})(?:/\d+)?(?:[/?].*)?$",
    re.IGNORECASE,
)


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


def parse_target_input(raw_entry: str) -> Optional[dict[str, str]]:
    line = raw_entry.strip()
    if not line:
        return None

    title = ""
    if "|" in line:
        addr, custom_title = line.split("|", 1)
        line = addr.strip()
        title = custom_title.strip()

    if not line:
        return None

    m_inv = _TG_INVITE_RE.match(line)
    if m_inv:
        inv_hash = m_inv.group(1)
        link = f"https://t.me/+{inv_hash}"
        return {
            "chat_id": f"invite:{inv_hash}",
            "title": title or f"Invite ({inv_hash[:8]}...)",
            "group_link": link,
            "invite_hash": inv_hash,
        }

    m_priv = _TG_PRIVATE_POST_RE.match(line)
    if m_priv:
        channel_num = m_priv.group(1)
        return {
            "chat_id": f"-100{channel_num}",
            "title": title,
            "group_link": f"https://t.me/c/{channel_num}",
            "invite_hash": "",
        }

    m_pub = _TG_PUBLIC_RE.match(line)
    if m_pub:
        username = m_pub.group(1)
        return {
            "chat_id": f"@{username}",
            "title": title or f"@{username}",
            "group_link": f"https://t.me/{username}",
            "invite_hash": "",
        }

    if line.startswith("@") and len(line) > 3:
        uname = line[1:].strip()
        return {
            "chat_id": f"@{uname}",
            "title": title or f"@{uname}",
            "group_link": f"https://t.me/{uname}",
            "invite_hash": "",
        }

    if line.lstrip("-").isdigit():
        return {
            "chat_id": line,
            "title": title,
            "group_link": "",
            "invite_hash": "",
        }

    return None


def parse_bulk_targets(raw_text: str) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if "|" in stripped:
            parsed = parse_target_input(stripped)
            if parsed:
                results.append(parsed)
        else:
            for token in re.split(r"[\s,]+", stripped):
                parsed = parse_target_input(token)
                if parsed:
                    results.append(parsed)
    return results


def parse_chat_entity(raw_id: str) -> int | str:
    cleaned = raw_id.strip()
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return cleaned


class UserbotPool:
    """Manages Telethon userbot clients, group-link resolution, and campaign dispatch."""

    def __init__(self, logger_service: Optional[LoggerService] = None) -> None:
        self._clients: dict[int, TelegramClient] = {}
        self._bot_client: Optional[TelegramClient] = None
        self._running_campaigns: set[int] = set()
        self.logger = logger_service or LoggerService()

    def attach_bot_client(self, bot: TelegramClient) -> None:
        self._bot_client = bot
        self.logger.attach_fallback_bot(bot)

    def is_campaign_running(self, campaign_id: int) -> bool:
        return campaign_id in self._running_campaigns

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
            try:
                if client.is_connected():
                    await client.disconnect()
            except Exception:
                pass
        self._clients.clear()

    async def sync_dialogs_to_targets(
        self,
        account: dict[str, Any],
        limit: int = 100,
    ) -> list[tuple[str, str, str]]:
        client = await self.get_client(account)
        dialogs = await client.get_dialogs(limit=limit)
        found: list[tuple[str, str, str]] = []
        for dialog in dialogs:
            if dialog.is_group or dialog.is_channel:
                chat_id = str(dialog.id)
                title = dialog.name or chat_id
                uname = getattr(dialog.entity, "username", None)
                group_link = f"https://t.me/{uname}" if uname else ""
                found.append((chat_id, title, group_link))
        return found

    async def resolve_target_with_userbot(
        self,
        account: dict[str, Any],
        target: dict[str, Any],
        allow_join: bool = True,
    ) -> tuple[Optional[int | str], str]:
        client = await self.get_client(account)
        raw_chat_id = str(target["chat_id"])
        invite_hash = str(target.get("invite_hash") or "").strip()
        target_id = int(target["id"])

        if not invite_hash and raw_chat_id.startswith("invite:"):
            invite_hash = raw_chat_id.split(":", 1)[1]

        if invite_hash:
            try:
                invite_info = await client(CheckChatInviteRequest(invite_hash))
                if isinstance(invite_info, ChatInviteAlready):
                    peer_id = tg_utils.get_peer_id(invite_info.chat)
                    chat_title = getattr(invite_info.chat, "title", "") or ""
                    await resolve_target_identity(target_id, str(peer_id), chat_title)
                    return peer_id, ""
                if not allow_join:
                    return None, "Not joined to invite link (Auto-Join disabled)"
                updates = await client(ImportChatInviteRequest(invite_hash))
                chats = getattr(updates, "chats", None) or []
                if chats:
                    peer_id = tg_utils.get_peer_id(chats[0])
                    chat_title = getattr(chats[0], "title", "") or ""
                    await resolve_target_identity(target_id, str(peer_id), chat_title)
                    return peer_id, ""
                return None, "Joined invite link, but chat entity was not returned"
            except UserAlreadyParticipantError:
                invite_info = await client(CheckChatInviteRequest(invite_hash))
                if isinstance(invite_info, ChatInviteAlready):
                    peer_id = tg_utils.get_peer_id(invite_info.chat)
                    chat_title = getattr(invite_info.chat, "title", "") or ""
                    await resolve_target_identity(target_id, str(peer_id), chat_title)
                    return peer_id, ""
                return None, "Already participant, failed to resolve peer ID"
            except (InviteHashExpiredError, InviteHashInvalidError):
                return None, "Invite link is invalid or expired"
            except FloodWaitError as exc:
                await set_account_cooldown(int(account["id"]), exc.seconds + 15, f"FloodWait {exc.seconds}s")
                return None, f"FloodWait ({exc.seconds}s) while resolving invite"
            except Exception as exc:
                return None, f"Invite resolution failed: {exc}"

        return parse_chat_entity(raw_chat_id), ""

    async def send_via_userbot(
        self,
        account: dict[str, Any],
        target: dict[str, Any],
        message_text: str,
        media_url: str = "",
        allow_join: bool = True,
    ) -> tuple[bool, str]:
        client = await self.get_client(account)
        entity, resolve_err = await self.resolve_target_with_userbot(account, target, allow_join=allow_join)
        if entity is None:
            return False, resolve_err

        async def _do_send(dest: int | str) -> None:
            if is_valid_media_url(media_url):
                await client.send_file(dest, media_url, caption=message_text, parse_mode="md")
            else:
                await client.send_message(dest, message_text, parse_mode="md")

        try:
            await _do_send(entity)
            return True, ""
        except (UserNotParticipantError, ChannelPrivateError) as exc:
            if allow_join and (str(target["chat_id"]).startswith("@") or target.get("group_link")):
                join_ref = target["chat_id"] if str(target["chat_id"]).startswith("@") else target.get("group_link", "")
                if join_ref and "t.me/+" not in join_ref and "joinchat/" not in join_ref:
                    try:
                        await client(JoinChannelRequest(parse_chat_entity(join_ref)))
                        await asyncio.sleep(1.5)
                        await _do_send(entity)
                        return True, ""
                    except Exception as join_exc:
                        return False, f"Auto-join failed: {join_exc}"
            return False, f"Not a participant / private chat ({exc})"
        except ValueError:
            group_link = str(target.get("group_link") or "")
            if group_link and "t.me/+" not in group_link and "joinchat/" not in group_link and "/c/" not in group_link:
                try:
                    resolved = await client.get_entity(group_link)
                    await _do_send(resolved)
                    return True, ""
                except Exception as exc:
                    return False, f"Entity lookup failed: {exc}"
            return False, "Chat entity not in session cache (sync dialogs or add group link)"
        except FloodWaitError as exc:
            await set_account_cooldown(int(account["id"]), exc.seconds + 15, f"FloodWait {exc.seconds}s")
            await self.logger.log_event(
                "Account FloodWait Cooldown",
                f"• <b>Account:</b> {html.escape(account['label'])}\n• <b>Cooldown:</b> {exc.seconds + 15}s",
                icon="⏳",
            )
            return False, f"FloodWait ({exc.seconds}s)"
        except PeerFloodError:
            await set_account_cooldown(int(account["id"]), 3600, "PeerFlood limit")
            await self.logger.log_event(
                "Account PeerFlood Alert",
                f"• <b>Account:</b> {html.escape(account['label'])}\n• <b>Action:</b> Cooled down for 1 hour",
                icon="🚨",
            )
            return False, "PeerFlood limit — cooled down 1h"
        except ChatWriteForbiddenError:
            return False, "Write forbidden in target chat"
        except Exception as exc:
            return False, str(exc)

    async def send_via_bot(
        self,
        target: dict[str, Any],
        message_text: str,
        media_url: str = "",
    ) -> tuple[bool, str]:
        if self._bot_client is None or not self._bot_client.is_connected():
            return False, "Bot client is not connected"
        raw_id = str(target["chat_id"])
        if raw_id.startswith("invite:"):
            return False, "Bot mode cannot join invite links; resolve with Userbot first"
        entity = parse_chat_entity(raw_id)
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

    async def get_campaign_targets(self, campaign: dict[str, Any]) -> list[dict[str, Any]]:
        all_targets = await list_targets(only_enabled=True)
        if campaign.get("target_scope", "all") != "selected":
            return all_targets
        selected_ids = await get_campaign_target_ids(int(campaign["id"]))
        return [t for t in all_targets if int(t["id"]) in selected_ids]

    async def run_campaign_once(self, campaign: dict[str, Any]) -> tuple[int, int]:
        cid = int(campaign["id"])
        if cid in self._running_campaigns:
            return 0, 0
        self._running_campaigns.add(cid)

        started_at = time.time()
        sent_count = 0
        failed_count = 0
        rot_idx = int(campaign["rotation_index"])
        mode = campaign["sender_mode"]
        auto_join = (await get_setting("auto_join_links", "1")) == "1"

        try:
            fresh = await get_campaign(cid)
            if fresh:
                campaign = fresh
                mode = campaign["sender_mode"]

            targets = await self.get_campaign_targets(campaign)
            if not targets:
                await self.logger.log_event(
                    f"Campaign Skipped: {campaign['name']}",
                    "No enabled targets/group links matched this campaign.",
                    icon="⚠️",
                )
                interval_min = int(campaign["cycle_interval_min"])
                next_run = int(time.time()) + interval_min * 60 if interval_min > 0 else 0
                await update_campaign_after_dispatch(
                    cid, 0, 0, rot_idx, next_run, completed=(interval_min == 0)
                )
                return 0, 0

            await self.logger.log_event(
                f"Campaign Started: {campaign['name']}",
                f"• <b>Mode:</b> <code>{html.escape(mode)}</code>\n• <b>Targets:</b> {len(targets)}",
                icon="🚀",
            )

            for idx, target in enumerate(targets):
                target_label = target.get("title") or target.get("group_link") or target["chat_id"]
                rendered = render_spintax(campaign["message_template"]).replace(
                    "{{title}}", target.get("title") or target["chat_id"]
                )

                use_bot = mode == "bot"
                if mode == "hybrid" and rot_idx % 2 == 1 and self._bot_client is not None:
                    use_bot = True

                if use_bot:
                    ok, err = await self.send_via_bot(
                        target=target,
                        message_text=rendered,
                        media_url=campaign.get("media_url") or "",
                    )
                    rot_idx += 1
                    sender_name = "Controller Bot"
                    if ok:
                        sent_count += 1
                        await update_target_status(int(target["id"]), "sent")
                        await log_dispatch(cid, None, sender_name, target["chat_id"], "sent")
                    else:
                        failed_count += 1
                        await update_target_status(int(target["id"]), "failed")
                        await log_dispatch(cid, None, sender_name, target["chat_id"], "failed", err)
                    await self.logger.log_dispatch(campaign["name"], sender_name, target_label, ok, err)
                else:
                    accounts = await list_accounts()
                    eligible = [
                        acc
                        for acc in accounts
                        if acc["status"] == "active" and int(acc["daily_sent"]) < int(acc["daily_limit"])
                    ]
                    account, rot_idx = self._pick_account(eligible, rot_idx)
                    if account is None:
                        err_msg = "All userbot accounts are paused, in cooldown, or at daily limit"
                        await log_dispatch(cid, None, "No healthy account", target["chat_id"], "failed", err_msg)
                        await self.logger.log_dispatch(
                            campaign["name"], "Userbot Pool", target_label, False, err_msg
                        )
                        failed_count += 1
                        break

                    ok, err = await self.send_via_userbot(
                        account=account,
                        target=target,
                        message_text=rendered,
                        media_url=campaign.get("media_url") or "",
                        allow_join=auto_join,
                    )
                    if ok:
                        sent_count += 1
                        await mark_account_sent(int(account["id"]))
                        await update_target_status(int(target["id"]), "sent")
                        await log_dispatch(cid, int(account["id"]), account["label"], target["chat_id"], "sent")
                    else:
                        failed_count += 1
                        await update_target_status(int(target["id"]), "failed")
                        await log_dispatch(cid, int(account["id"]), account["label"], target["chat_id"], "failed", err)
                    await self.logger.log_dispatch(campaign["name"], account["label"], target_label, ok, err)

                if idx < len(targets) - 1:
                    delay = random.randint(int(campaign["delay_min_sec"]), int(campaign["delay_max_sec"]))
                    await asyncio.sleep(delay)

            interval_min = int(campaign["cycle_interval_min"])
            next_run = int(time.time()) + interval_min * 60 if interval_min > 0 else 0
            await update_campaign_after_dispatch(
                cid, sent_count, failed_count, rot_idx, next_run, completed=(interval_min == 0)
            )
            duration = int(time.time() - started_at)
            await self.logger.log_campaign_summary(campaign["name"], sent_count, failed_count, duration, interval_min)
        finally:
            self._running_campaigns.discard(cid)

        return sent_count, failed_count

    def trigger_campaign_now(self, campaign: dict[str, Any]) -> bool:
        cid = int(campaign["id"])
        if cid in self._running_campaigns:
            return False
        asyncio.create_task(self.run_campaign_once(campaign))
        return True

    async def broadcast_now(self, message_template: str) -> tuple[int, int]:
        targets = await list_targets(only_enabled=True)
        auto_join = (await get_setting("auto_join_links", "1")) == "1"
        sent = 0
        failed = 0
        rot = 0

        await self.logger.log_event(
            "Quick Broadcast Started",
            f"• <b>Targets:</b> {len(targets)}",
            icon="⚡",
        )

        for idx, target in enumerate(targets):
            accounts = await list_accounts()
            eligible = [
                a for a in accounts if a["status"] == "active" and int(a["daily_sent"]) < int(a["daily_limit"])
            ]
            account, rot = self._pick_account(eligible, rot)
            rendered = render_spintax(message_template).replace(
                "{{title}}", target.get("title") or target["chat_id"]
            )
            target_label = target.get("title") or target.get("group_link") or target["chat_id"]

            if account is not None:
                ok, err = await self.send_via_userbot(
                    account, target, rendered, allow_join=auto_join
                )
                if ok:
                    sent += 1
                    await mark_account_sent(int(account["id"]))
                    await update_target_status(int(target["id"]), "sent")
                    await log_dispatch(None, int(account["id"]), account["label"], target["chat_id"], "sent")
                else:
                    failed += 1
                    await update_target_status(int(target["id"]), "failed")
                    await log_dispatch(None, int(account["id"]), account["label"], target["chat_id"], "failed", err)
                await self.logger.log_dispatch("Quick Broadcast", account["label"], target_label, ok, err)
            elif self._bot_client is not None:
                ok, err = await self.send_via_bot(target, rendered)
                if ok:
                    sent += 1
                    await update_target_status(int(target["id"]), "sent")
                    await log_dispatch(None, None, "Controller Bot", target["chat_id"], "sent")
                else:
                    failed += 1
                    await update_target_status(int(target["id"]), "failed")
                    await log_dispatch(None, None, "Controller Bot", target["chat_id"], "failed", err)
                await self.logger.log_dispatch("Quick Broadcast", "Controller Bot", target_label, ok, err)
            else:
                failed += 1

            if idx < len(targets) - 1:
                await asyncio.sleep(random.randint(15, 30))

        await self.logger.log_campaign_summary("Quick Broadcast", sent, failed, 0, 0)
        return sent, failed

    async def scheduler_loop(self) -> None:
        while True:
            try:
                due = await get_due_campaigns()
                for campaign in due:
                    if int(campaign["id"]) not in self._running_campaigns:
                        asyncio.create_task(self.run_campaign_once(campaign))
            except Exception as exc:
                print(f"[scheduler] error: {exc}")
            await asyncio.sleep(5)
