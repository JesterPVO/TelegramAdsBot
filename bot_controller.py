from __future__ import annotations

import os

from telethon import TelegramClient, events

from db import (
    add_target,
    create_campaign,
    list_accounts,
    list_campaigns,
    list_recent_logs,
    list_targets,
    remove_target,
    set_account_status,
    set_campaign_mode,
    set_campaign_status,
)
from engine import UserbotPool

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))


def create_bot_controller(pool: UserbotPool) -> TelegramClient:
    if not BOT_TOKEN:
        raise RuntimeError("Missing BOT_TOKEN in .env")
    if not OWNER_ID:
        raise RuntimeError("Missing OWNER_ID in .env (your numeric Telegram user ID)")

    bot = TelegramClient("controller_bot", API_ID, API_HASH)
    pool.attach_bot_client(bot)

    def is_owner(event: events.NewMessage.Event) -> bool:
        return int(event.sender_id or 0) == OWNER_ID

    @bot.on(events.NewMessage(pattern=r"^/(start|help)$"))
    async def cmd_help(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        await event.respond(
            "**RelayCast AdBot Controller**\n\n"
            "**Targets (myids)**\n"
            "`/addid <chat_id> [title]` — Add target ID or @username\n"
            "`/delid <chat_id>` — Remove target ID\n"
            "`/myids` — List registered target IDs\n"
            "`/syncids` — Import groups & channels from first active userbot\n\n"
            "**Accounts**\n"
            "`/accounts` — Show userbot pool status & daily quotas\n"
            "`/acc_pause <id>` — Pause a userbot account\n"
            "`/acc_enable <id>` — Re-enable a userbot account\n\n"
            "**Campaigns**\n"
            "`/newcampaign <name> | <interval_min> | <ad_text>`\n"
            "`/mode <id> <userbot|bot|hybrid>` — Switch sender mode\n"
            "`/campaigns` — List campaigns\n"
            "`/run <id>` — Start & trigger campaign immediately\n"
            "`/pause <id>` — Pause campaign\n"
            "`/broadcast <ad_text>` — One-shot promo across all myids\n"
            "`/logs` — Show recent dispatches",
            parse_mode="md",
        )

    @bot.on(events.NewMessage(pattern=r"^/addid\s+(\S+)(?:\s+(.+))?$"))
    async def cmd_addid(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        chat_id = event.pattern_match.group(1)
        title = event.pattern_match.group(2) or ""
        await add_target(chat_id, title)
        await event.respond(f"Added target `{chat_id}` to myids.", parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/delid\s+(\S+)$"))
    async def cmd_delid(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        chat_id = event.pattern_match.group(1)
        removed = await remove_target(chat_id)
        await event.respond(f"Removed `{chat_id}`." if removed else f"Target `{chat_id}` not found.", parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/myids$"))
    async def cmd_myids(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        targets = await list_targets(only_enabled=False)
        if not targets:
            await event.respond("No target IDs yet. Use `/addid` or `/syncids`.", parse_mode="md")
            return
        lines = [
            f"- `{t['chat_id']}` — {t['title'] or 'Untitled'} ({t['last_status'] or 'pending'})"
            for t in targets[:50]
        ]
        await event.respond("**Target IDs (myids)**\n" + "\n".join(lines), parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/syncids$"))
    async def cmd_syncids(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        accounts = await list_accounts()
        active = [a for a in accounts if a["status"] == "active"]
        if not active:
            await event.respond("No active userbot accounts found. Run `python add_account.py` first.", parse_mode="md")
            return
        dialogs = await pool.sync_dialogs_to_targets(active[0])
        for chat_id, title in dialogs:
            await add_target(chat_id, title)
        await event.respond(f"Synced {len(dialogs)} groups/channels from {active[0]['label']} into myids.")

    @bot.on(events.NewMessage(pattern=r"^/accounts$"))
    async def cmd_accounts(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        accounts = await list_accounts()
        if not accounts:
            await event.respond("No userbot accounts added yet. Run: `python add_account.py`", parse_mode="md")
            return
        lines = [
            f"#{a['id']} {a['label']} ({a['username'] or a['phone']}) — {a['status']} · {a['daily_sent']}/{a['daily_limit']} today"
            for a in accounts
        ]
        await event.respond("**Userbot Accounts**\n" + "\n".join(lines), parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/acc_pause\s+(\d+)$"))
    async def cmd_acc_pause(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        aid = int(event.pattern_match.group(1))
        ok = await set_account_status(aid, "paused")
        await event.respond(f"Account #{aid} paused." if ok else f"Account #{aid} not found.")

    @bot.on(events.NewMessage(pattern=r"^/acc_enable\s+(\d+)$"))
    async def cmd_acc_enable(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        aid = int(event.pattern_match.group(1))
        ok = await set_account_status(aid, "active")
        await event.respond(f"Account #{aid} activated." if ok else f"Account #{aid} not found.")

    @bot.on(events.NewMessage(pattern=r"^/newcampaign\s+(.+)$"))
    async def cmd_newcampaign(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        raw = event.pattern_match.group(1)
        parts = [p.strip() for p in raw.split("|", 2)]
        if len(parts) < 3 or not parts[1].isdigit():
            await event.respond("Format: `/newcampaign Name | 60 | Your {ad|promo} message`", parse_mode="md")
            return
        cid = await create_campaign(name=parts[0], cycle_interval_min=int(parts[1]), message_template=parts[2])
        await event.respond(f"Created campaign #{cid} ({parts[0]}). Send `/run {cid}` to start it.", parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/mode\s+(\d+)\s+(userbot|bot|hybrid)$"))
    async def cmd_mode(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        cid = int(event.pattern_match.group(1))
        mode = event.pattern_match.group(2)
        ok = await set_campaign_mode(cid, mode)
        await event.respond(f"Campaign #{cid} mode set to `{mode}`." if ok else f"Campaign #{cid} not found.", parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/campaigns$"))
    async def cmd_campaigns(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        campaigns = await list_campaigns()
        if not campaigns:
            await event.respond("No campaigns yet. Create one with `/newcampaign`.", parse_mode="md")
            return
        lines = [
            f"#{c['id']} **{c['name']}** — {c['status']} · {c['sender_mode']} · every {c['cycle_interval_min']}m · sent {c['total_sent']}"
            for c in campaigns
        ]
        await event.respond("**Campaigns**\n" + "\n".join(lines), parse_mode="md")

    @bot.on(events.NewMessage(pattern=r"^/run\s+(\d+)$"))
    async def cmd_run(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        cid = int(event.pattern_match.group(1))
        ok = await set_campaign_status(cid, "active", run_immediately=True)
        await event.respond(f"Campaign #{cid} activated." if ok else f"Campaign #{cid} not found.")

    @bot.on(events.NewMessage(pattern=r"^/pause\s+(\d+)$"))
    async def cmd_pause(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        cid = int(event.pattern_match.group(1))
        ok = await set_campaign_status(cid, "paused")
        await event.respond(f"Campaign #{cid} paused." if ok else f"Campaign #{cid} not found.")

    @bot.on(events.NewMessage(pattern=r"^/broadcast\s+([\s\S]+)$"))
    async def cmd_broadcast(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text = event.pattern_match.group(1).strip()
        await event.respond("Starting multi-account broadcast across myids...")
        sent, failed = await pool.broadcast_now(text)
        await event.respond(f"Broadcast finished: {sent} sent, {failed} failed.")

    @bot.on(events.NewMessage(pattern=r"^/logs$"))
    async def cmd_logs(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        rows = await list_recent_logs(15)
        if not rows:
            await event.respond("No dispatches logged yet.")
            return
        lines = [
            f"- {r['account_label']} -> `{r['target_chat_id']}`: {r['status']}"
            + (f" ({r['error_message']})" if r["error_message"] else "")
            for r in rows
        ]
        await event.respond("**Recent Dispatches**\n" + "\n".join(lines), parse_mode="md")

    return bot
