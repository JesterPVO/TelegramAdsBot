from __future__ import annotations

import html
import os
import time
from typing import Any, Optional

from telethon import Button, TelegramClient, events
from telethon.errors import MessageNotModifiedError

from db import (
    add_campaign_target,
    add_target,
    clear_campaign_targets,
    create_campaign,
    delete_account,
    delete_campaign,
    get_account,
    get_campaign,
    get_campaign_target_ids,
    get_setting,
    get_target,
    list_accounts,
    list_campaigns,
    list_recent_logs,
    list_targets,
    remove_target,
    remove_target_by_id,
    select_all_enabled_for_campaign,
    set_account_daily_limit,
    set_account_status,
    set_campaign_all_targets,
    set_campaign_mode,
    set_campaign_status,
    set_setting,
    toggle_campaign_target,
    toggle_target_enabled,
    update_campaign_fields,
)
from engine import UserbotPool, is_valid_media_url, parse_bulk_targets

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))

PAGE_SIZE = 6


def _esc(val: Any) -> str:
    return html.escape(str(val or ""))


def _fmt_ago(ts: int) -> str:
    if not ts:
        return "never"
    diff = max(0, int(time.time()) - ts)
    if diff < 60:
        return f"{diff}s ago"
    if diff < 3600:
        return f"{diff // 60}m ago"
    if diff < 86400:
        return f"{diff // 3600}h ago"
    return f"{diff // 86400}d ago"


def _fmt_eta(ts: int) -> str:
    if not ts:
        return "now"
    diff = ts - int(time.time())
    if diff <= 0:
        return "due now"
    if diff < 60:
        return f"in {diff}s"
    return f"in {diff // 60}m"


def _status_badge(status: str) -> str:
    return {
        "active": "🟢 Active",
        "paused": "⏸ Paused",
        "completed": "✅ Completed",
        "cooldown": "⏳ Cooldown",
    }.get(status, status)


def create_bot_controller(pool: UserbotPool) -> TelegramClient:
    if not BOT_TOKEN:
        raise RuntimeError("Missing BOT_TOKEN in .env")
    if not OWNER_ID:
        raise RuntimeError("Missing OWNER_ID in .env (your numeric Telegram user ID)")

    bot = TelegramClient("controller_bot", API_ID, API_HASH)
    pool.attach_bot_client(bot)

    user_state: dict[int, dict[str, Any]] = {}

    def is_owner(event: events.NewMessage.Event | events.CallbackQuery.Event) -> bool:
        return int(event.sender_id or 0) == OWNER_ID

    async def render_view(
        event: events.NewMessage.Event | events.CallbackQuery.Event,
        text: str,
        buttons: list[list[Any]],
        toast: Optional[str] = None,
        edit: bool = True,
    ) -> None:
        if isinstance(event, events.CallbackQuery.Event):
            try:
                if edit:
                    await event.edit(text, buttons=buttons, parse_mode="html", link_preview=False)
                else:
                    await event.respond(text, buttons=buttons, parse_mode="html", link_preview=False)
            except MessageNotModifiedError:
                pass
            await event.answer(toast or "")
        else:
            await event.respond(text, buttons=buttons, parse_mode="html", link_preview=False)

    # ─────────────────────────── View Builders ───────────────────────────

    async def build_home_view() -> tuple[str, list[list[Any]]]:
        accounts = await list_accounts()
        targets = await list_targets(only_enabled=False)
        campaigns = await list_campaigns()
        logger_cfg = await pool.logger.get_config()

        active_accs = sum(1 for a in accounts if a["status"] == "active")
        enabled_tgts = sum(1 for t in targets if int(t["enabled"]) == 1)
        active_camps = sum(1 for c in campaigns if c["status"] == "active")
        logger_state = (
            f"🟢 ON ({_esc(logger_cfg['log_chat_id'])})"
            if logger_cfg["enabled"] == "1" and logger_cfg["log_chat_id"]
            else "🔴 OFF"
        )

        text = (
            "🚀 <b>RelayCast AdBot Control Panel</b>\n\n"
            f"• <b>Userbots:</b> {active_accs}/{len(accounts)} active\n"
            f"• <b>Group Links / Targets:</b> {enabled_tgts}/{len(targets)} enabled\n"
            f"• <b>Campaigns:</b> {active_camps} running ({len(campaigns)} total)\n"
            f"• <b>Logger Bot:</b> {logger_state}\n\n"
            "Select a section below:"
        )
        buttons = [
            [
                Button.inline("📢 Campaigns", b"m:camps:0"),
                Button.inline("🔗 Group Links", b"m:tgts:0"),
            ],
            [
                Button.inline("🤖 Userbots", b"m:accs"),
                Button.inline("⚡ Broadcast", b"m:bc"),
            ],
            [
                Button.inline("📡 Logger Bot", b"m:log"),
                Button.inline("📜 Logs", b"m:logs:all:0"),
            ],
            [
                Button.inline("❓ Help & Guide", b"m:help:overview"),
                Button.inline("🔄 Refresh", b"m:home"),
            ],
        ]
        return text, buttons

    def build_help_view(page: str = "overview") -> tuple[str, list[list[Any]]]:
        if page == "links":
            text = (
                "🔗 <b>Help: Group Links &amp; Targets</b>\n\n"
                "You can add promotional destinations in any format:\n"
                "• Public group/channel link: <code>https://t.me/mygroup</code>\n"
                "• Private invite link: <code>https://t.me/+AbCdEf123</code>\n"
                "• Username or ID: <code>@mygroup</code> or <code>-1001234567890</code>\n"
                "• Optional custom title: <code>https://t.me/mygroup | VIP Promo</code>\n\n"
                "💡 <b>Bulk Paste:</b> Send multiple links separated by new lines!\n"
                "💡 <b>Auto-Join:</b> When enabled (default ON), userbots automatically join "
                "new invite/public links when resolving or sending.\n"
                "💡 <b>Per-Campaign Selection:</b> Open any campaign → <b>Group Links</b> to "
                "toggle specific groups or add new links directly."
            )
        elif page == "spintax":
            text = (
                "✍️ <b>Help: Spintax, Variables &amp; Media</b>\n\n"
                "• <b>Spintax:</b> Use <code>{Hi|Hello|Hey}</code> to randomize phrasing on every send "
                "and reduce spam detection.\n"
                "• <b>Target Title:</b> Use <code>{{title}}</code> to insert the group's name.\n"
                "• <b>Markdown in Ads:</b> Campaign messages support <code>**bold**</code>, "
                "<code>__italic__</code>, and <code>[link](https://example.com)</code>.\n"
                "• <b>Media URL:</b> Attach any direct <code>https://...</code> image/video URL.\n"
                "• <b>Sender Modes:</b>\n"
                "  - <code>userbot</code>: Rotates through your healthy userbot pool\n"
                "  - <code>bot</code>: Sends via Controller Bot (must be admin/member)\n"
                "  - <code>hybrid</code>: Alternates between userbots and Controller Bot"
            )
        elif page == "logger":
            text = (
                "📡 <b>Help: Logger Bot Setup</b>\n\n"
                "Get real-time alerts &amp; dispatch logs sent to a private channel/group or your DM:\n"
                "1. (Optional) Create a second bot in <code>@BotFather</code> and copy its token.\n"
                "2. Add the logger bot as Admin in your log channel/group (or message it once for DM).\n"
                "3. Open <b>📡 Logger Bot</b> in this menu:\n"
                "   • Set <b>Logger Token</b> (or leave empty to use Controller Bot)\n"
                "   • Set <b>Log Chat ID</b> (<code>-100...</code>, <code>@channel</code>, or tap <b>Log to My DM</b>)\n"
                "   • Tap <b>🧪 Send Test Log</b> to verify!\n\n"
                "You can also set <code>LOGGER_BOT_TOKEN</code> and <code>LOG_CHAT_ID</code> in <code>.env</code>."
            )
        elif page == "cmds":
            text = (
                "⌨️ <b>Help: Slash Command Shortcuts</b>\n\n"
                "Everything works via inline buttons, plus these quick commands:\n"
                "• <code>/start</code> or <code>/menu</code> — Open main dashboard\n"
                "• <code>/help</code> — Open this Help Guide\n"
                "• <code>/addid &lt;link_or_id&gt; [title]</code> — Quick-add target\n"
                "• <code>/myids</code> — Open Group Links manager\n"
                "• <code>/syncids</code> — Sync groups from first active userbot\n"
                "• <code>/campaigns</code> — Open Campaigns manager\n"
                "• <code>/newcampaign Name | 60 | Ad text</code> — Quick-create campaign\n"
                "• <code>/run &lt;id&gt;</code> / <code>/pause &lt;id&gt;</code> — Start or pause campaign\n"
                "• <code>/broadcast &lt;ad_text&gt;</code> — Immediate blast\n"
                "• <code>/accounts</code> — Userbot pool status\n"
                "• <code>/logger</code> — Open Logger Bot settings\n"
                "• <code>/logs</code> — View recent dispatch logs"
            )
        else:
            text = (
                "❓ <b>RelayCast AdBot — Help &amp; Quick Start</b>\n\n"
                "<b>Quick Start Workflow:</b>\n"
                "1️⃣ Add userbot accounts via CLI: <code>python add_account.py</code>\n"
                "2️⃣ Open <b>🔗 Group Links</b> to paste target links or sync joined groups.\n"
                "3️⃣ Open <b>📡 Logger Bot</b> (optional) to receive live dispatch logs.\n"
                "4️⃣ Open <b>📢 Campaigns</b> → <b>➕ New Campaign</b> to launch!\n\n"
                "Tap a topic below for detailed guides:"
            )

        buttons = [
            [
                Button.inline("🔗 Group Links", b"m:help:links"),
                Button.inline("✍️ Spintax & Modes", b"m:help:spintax"),
            ],
            [
                Button.inline("📡 Logger Bot", b"m:help:logger"),
                Button.inline("⌨️ Commands", b"m:help:cmds"),
            ],
            [
                Button.inline("📖 Overview", b"m:help:overview"),
                Button.inline("🏠 Main Menu", b"m:home"),
            ],
        ]
        return text, buttons

    async def build_targets_view(page: int = 0) -> tuple[str, list[list[Any]]]:
        targets = await list_targets(only_enabled=False)
        total = len(targets)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = targets[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        if not targets:
            text = (
                "🔗 <b>Group Links &amp; Targets</b>\n\n"
                "No targets added yet.\n"
                "Tap <b>➕ Add Group Link(s)</b> to paste <code>t.me/...</code> links, "
                "or <b>🔄 Sync Userbot</b> to import joined groups."
            )
        else:
            lines = [f"🔗 <b>Group Links &amp; Targets</b> ({total} total | Page {page + 1}/{total_pages})\n"]
            for t in chunk:
                icon = "✅" if int(t["enabled"]) else "⏸"
                title = _esc(t["title"] or t["group_link"] or t["chat_id"])
                status = _esc(t["last_status"] or "pending")
                lines.append(f"{icon} <b>#{t['id']}</b> {title} — <code>{status}</code>")
            text = "\n".join(lines)

        buttons: list[list[Any]] = []
        for t in chunk:
            icon = "✅" if int(t["enabled"]) else "⏸"
            label = (t["title"] or t["group_link"] or t["chat_id"])[:28]
            buttons.append([Button.inline(f"{icon} {label}", f"t:v:{t['id']}:{page}".encode())])

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("⬅️ Prev", f"m:tgts:{page - 1}".encode()))
        if page < total_pages - 1:
            nav.append(Button.inline("Next ➡️", f"m:tgts:{page + 1}".encode()))
        if nav:
            buttons.append(nav)

        buttons.append(
            [
                Button.inline("➕ Add Group Link(s)", b"t:add"),
                Button.inline("🔄 Sync Userbot", b"t:sync"),
            ]
        )
        buttons.append([Button.inline("🏠 Main Menu", b"m:home")])
        return text, buttons

    async def build_target_detail_view(target_id: int, back_page: int = 0) -> tuple[str, list[list[Any]]]:
        t = await get_target(target_id)
        if not t:
            return "Target not found.", [[Button.inline("⬅️ Back", f"m:tgts:{back_page}".encode())]]

        enabled = bool(int(t["enabled"]))
        link = t.get("group_link") or ""
        text = (
            f"🎯 <b>Target #{t['id']}</b>\n\n"
            f"• <b>Title:</b> {_esc(t['title'] or 'Untitled')}\n"
            f"• <b>Chat ID:</b> <code>{_esc(t['chat_id'])}</code>\n"
            f"• <b>Group Link:</b> {_esc(link or 'None')}\n"
            f"• <b>State:</b> {'✅ Enabled' if enabled else '⏸ Disabled'}\n"
            f"• <b>Last Dispatch:</b> {_esc(t['last_status'] or 'never')} ({_fmt_ago(int(t['last_sent_at'] or 0))})"
        )

        buttons: list[list[Any]] = []
        if link.startswith("https://"):
            buttons.append([Button.url("🌐 Open Group Link", link)])

        buttons.append(
            [
                Button.inline("⏸ Disable" if enabled else "✅ Enable", f"t:tog:{target_id}:{back_page}".encode()),
                Button.inline("🔗 Resolve / Join", f"t:join:{target_id}:{back_page}".encode()),
            ]
        )
        buttons.append(
            [
                Button.inline("🗑 Remove", f"t:del:{target_id}:{back_page}".encode()),
                Button.inline("⬅️ Back", f"m:tgts:{back_page}".encode()),
            ]
        )
        return text, buttons

    async def build_campaigns_view(page: int = 0) -> tuple[str, list[list[Any]]]:
        campaigns = await list_campaigns()
        total = len(campaigns)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = campaigns[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        if not campaigns:
            text = (
                "📢 <b>Campaigns</b>\n\n"
                "No campaigns created yet.\n"
                "Tap <b>➕ New Campaign</b> to launch the step-by-step setup wizard!"
            )
        else:
            lines = [f"📢 <b>Campaigns</b> ({total} total | Page {page + 1}/{total_pages})\n"]
            for c in chunk:
                running_tag = " ⚡" if pool.is_campaign_running(int(c["id"])) else ""
                lines.append(
                    f"<b>#{c['id']} {_esc(c['name'])}</b>{running_tag}\n"
                    f"   {_status_badge(c['status'])} · <code>{c['sender_mode']}</code> · "
                    f"every {c['cycle_interval_min']}m · sent {c['total_sent']}"
                )
            text = "\n".join(lines)

        buttons: list[list[Any]] = []
        for c in chunk:
            icon = "🟢" if c["status"] == "active" else ("✅" if c["status"] == "completed" else "⏸")
            buttons.append([Button.inline(f"{icon} #{c['id']} {c['name'][:26]}", f"c:v:{c['id']}".encode())])

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("⬅️ Prev", f"m:camps:{page - 1}".encode()))
        if page < total_pages - 1:
            nav.append(Button.inline("Next ➡️", f"m:camps:{page + 1}".encode()))
        if nav:
            buttons.append(nav)

        buttons.append(
            [
                Button.inline("➕ New Campaign", b"c:new"),
                Button.inline("🏠 Main Menu", b"m:home"),
            ]
        )
        return text, buttons

    async def build_campaign_detail_view(cid: int) -> tuple[str, list[list[Any]]]:
        c = await get_campaign(cid)
        if not c:
            return "Campaign not found.", [[Button.inline("⬅️ Back", b"m:camps:0")]]

        all_targets = await list_targets(only_enabled=True)
        selected_ids = await get_campaign_target_ids(cid)
        scope = c.get("target_scope", "all")
        if scope == "selected":
            matched_count = sum(1 for t in all_targets if int(t["id"]) in selected_ids)
            target_desc = f"🎯 Selected ({matched_count} group links)"
        else:
            target_desc = f"🌐 All Enabled ({len(all_targets)} group links)"

        iv = int(c["cycle_interval_min"])
        iv_txt = "One-shot" if iv == 0 else f"Every {iv}m (next: {_fmt_eta(int(c['next_run_at'] or 0))})"
        running_txt = " ⚡ <i>Running now...</i>" if pool.is_campaign_running(cid) else ""
        preview = _esc(c["message_template"][:180]) + ("..." if len(c["message_template"]) > 180 else "")

        text = (
            f"📢 <b>Campaign #{cid}: {_esc(c['name'])}</b>{running_txt}\n\n"
            f"• <b>Status:</b> {_status_badge(c['status'])}\n"
            f"• <b>Sender Mode:</b> <code>{_esc(c['sender_mode'])}</code>\n"
            f"• <b>Group Links:</b> {target_desc}\n"
            f"• <b>Schedule:</b> {iv_txt}\n"
            f"• <b>Delay:</b> {c['delay_min_sec']}–{c['delay_max_sec']}s per chat\n"
            f"• <b>Stats:</b> {c['total_sent']} sent / {c['total_failed']} failed\n"
            f"• <b>Media URL:</b> {_esc(c['media_url'] or 'None')}\n\n"
            f"<b>Message Preview:</b>\n<pre>{preview}</pre>"
        )

        is_active = c["status"] == "active"
        top_row = (
            [
                Button.inline("⏸ Pause", f"c:pause:{cid}".encode()),
                Button.inline("⚡ Run Cycle Now", f"c:run:{cid}".encode()),
            ]
            if is_active
            else [
                Button.inline("▶️ Start & Run Now", f"c:run:{cid}".encode()),
            ]
        )

        buttons = [
            top_row,
            [
                Button.inline("🎯 Group Links (Targets)", f"c:tg:{cid}:0".encode()),
                Button.inline(f"🔀 Mode: {c['sender_mode']}", f"c:mode:{cid}".encode()),
            ],
            [
                Button.inline("✏️ Edit Message", f"c:edit:{cid}:msg".encode()),
                Button.inline("🖼 Edit Media", f"c:edit:{cid}:media".encode()),
            ],
            [
                Button.inline("⏱ Interval", f"c:edit:{cid}:iv".encode()),
                Button.inline("⏳ Delay", f"c:edit:{cid}:delay".encode()),
            ],
            [
                Button.inline("🗑 Delete", f"c:del:{cid}".encode()),
                Button.inline("⬅️ Campaigns", b"m:camps:0"),
            ],
        ]
        return text, buttons

    async def build_campaign_targets_view(cid: int, page: int = 0) -> tuple[str, list[list[Any]]]:
        c = await get_campaign(cid)
        if not c:
            return "Campaign not found.", [[Button.inline("⬅️ Back", b"m:camps:0")]]

        targets = await list_targets(only_enabled=False)
        selected_ids = await get_campaign_target_ids(cid)
        scope = c.get("target_scope", "all")

        total = len(targets)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = targets[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        scope_banner = (
            "🌐 <b>Current Mode: ALL Enabled Targets</b>\n<i>Tap any group below to switch to specific selection.</i>"
            if scope == "all"
            else f"🎯 <b>Current Mode: Selected Group Links ({len(selected_ids)} selected)</b>"
        )

        text = (
            f"🎯 <b>Group Links for Campaign #{cid}: {_esc(c['name'])}</b>\n\n"
            f"{scope_banner}\n"
            f"Page {page + 1}/{total_pages}:"
        )

        buttons: list[list[Any]] = []
        for t in chunk:
            tid = int(t["id"])
            is_sel = (scope == "all" and bool(int(t["enabled"]))) or (tid in selected_ids)
            sel_icon = "☑️" if is_sel else "⬜"
            disabled_tag = " [off]" if not int(t["enabled"]) else ""
            name = (t["title"] or t["group_link"] or t["chat_id"])[:28]
            buttons.append([Button.inline(f"{sel_icon} {name}{disabled_tag}", f"c:tgs:{cid}:{tid}:{page}".encode())])

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("⬅️ Prev", f"c:tg:{cid}:{page - 1}".encode()))
        if page < total_pages - 1:
            nav.append(Button.inline("Next ➡️", f"c:tg:{cid}:{page + 1}".encode()))
        if nav:
            buttons.append(nav)

        buttons.append(
            [
                Button.inline("🌐 Use All Targets", f"c:tgall:{cid}".encode()),
                Button.inline("➕ Add Group Link", f"c:tgadd:{cid}".encode()),
            ]
        )
        buttons.append(
            [
                Button.inline("☑️ Select All", f"c:tgsel:{cid}:{page}".encode()),
                Button.inline("⬜ Clear Selection", f"c:tgclr:{cid}:{page}".encode()),
            ]
        )
        buttons.append([Button.inline("⬅️ Back to Campaign", f"c:v:{cid}".encode())])
        return text, buttons

    async def build_accounts_view() -> tuple[str, list[list[Any]]]:
        accounts = await list_accounts()
        if not accounts:
            text = (
                "🤖 <b>Userbot Accounts</b>\n\n"
                "No userbot accounts added yet.\n"
                "Run <code>python add_account.py</code> in your terminal to sign in and add accounts."
            )
            return text, [[Button.inline("🔄 Refresh", b"m:accs"), Button.inline("🏠 Main Menu", b"m:home")]]

        lines = ["🤖 <b>Userbot Account Pool</b>\n"]
        buttons: list[list[Any]] = []
        for a in accounts:
            badge = _status_badge(a["status"])
            uname = a["username"] or a["phone"]
            lines.append(
                f"<b>#{a['id']} {_esc(a['label'])}</b> ({_esc(uname)})\n"
                f"   {badge} · {a['daily_sent']}/{a['daily_limit']} today · {a.get('total_sent', 0)} lifetime"
            )
            icon = "🟢" if a["status"] == "active" else ("⏳" if a["status"] == "cooldown" else "⏸")
            buttons.append([Button.inline(f"{icon} #{a['id']} {a['label']} ({a['daily_sent']}/{a['daily_limit']})", f"a:v:{a['id']}".encode())])

        buttons.append([Button.inline("🔄 Refresh", b"m:accs"), Button.inline("🏠 Main Menu", b"m:home")])
        return "\n".join(lines), buttons

    async def build_account_detail_view(aid: int) -> tuple[str, list[list[Any]]]:
        acc = await get_account(aid)
        if not acc:
            return "Account not found.", [[Button.inline("⬅️ Back", b"m:accs")]]

        cd_left = max(0, int(acc["cooldown_until"] or 0) - int(time.time()))
        cd_txt = f" ({cd_left}s remaining)" if acc["status"] == "cooldown" and cd_left > 0 else ""
        text = (
            f"🤖 <b>Userbot #{acc['id']}: {_esc(acc['label'])}</b>\n\n"
            f"• <b>Username:</b> {_esc(acc['username'] or 'N/A')}\n"
            f"• <b>Phone:</b> <code>{_esc(acc['phone'])}</code>\n"
            f"• <b>Status:</b> {_status_badge(acc['status'])}{cd_txt}\n"
            f"• <b>Daily Quota:</b> {acc['daily_sent']} / {acc['daily_limit']}\n"
            f"• <b>Lifetime Sent:</b> {acc.get('total_sent', 0)}\n"
            f"• <b>Last Error:</b> <code>{_esc(acc['last_error'] or 'None')}</code>"
        )

        tog_btn = (
            Button.inline("⏸ Pause Account", f"a:tog:{aid}".encode())
            if acc["status"] == "active"
            else Button.inline("▶️ Activate Account", f"a:tog:{aid}".encode())
        )
        buttons = [
            [tog_btn, Button.inline("📊 Set Daily Limit", f"a:lim:{aid}".encode())],
            [
                Button.inline("🔄 Sync Groups", f"t:syncrun:{aid}".encode()),
                Button.inline("🗑 Remove", f"a:del:{aid}".encode()),
            ],
            [Button.inline("⬅️ Userbots", b"m:accs")],
        ]
        return text, buttons

    async def build_logger_view() -> tuple[str, list[list[Any]]]:
        cfg = await pool.logger.get_config()
        auto_join = (await get_setting("auto_join_links", "1")) == "1"
        enabled = cfg["enabled"] == "1"

        src_map = {
            "custom": "Custom Token (DB)",
            "env": ".env LOGGER_BOT_TOKEN",
            "fallback": "Controller Bot (Fallback)",
        }
        verb_label = "All Dispatches + Summaries" if cfg["verbosity"] == "all" else "Summaries & Errors Only"
        err_line = f"\n• <b>Last Error:</b> <code>{_esc(pool.logger.last_error)}</code>" if pool.logger.last_error else ""

        text = (
            "📡 <b>Logger Bot &amp; Automation Settings</b>\n\n"
            f"• <b>Logger Status:</b> {'🟢 Enabled' if enabled else '🔴 Disabled'}\n"
            f"• <b>Logger Bot:</b> {_esc(src_map.get(cfg['token_source'], cfg['token_source']))}\n"
            f"• <b>Log Chat ID:</b> <code>{_esc(cfg['log_chat_id'] or 'Not Set')}</code>\n"
            f"• <b>Log Mode:</b> {_esc(verb_label)}\n"
            f"• <b>Auto-Join Group Links:</b> {'🟢 ON' if auto_join else '🔴 OFF'}"
            f"{err_line}"
        )

        buttons = [
            [
                Button.inline("🔴 Disable Logger" if enabled else "🟢 Enable Logger", b"l:tog"),
                Button.inline("🧪 Send Test Log", b"l:test"),
            ],
            [
                Button.inline("🤖 Set Logger Token", b"l:tok"),
                Button.inline("💬 Set Log Chat ID", b"l:chat"),
            ],
            [
                Button.inline("📍 Log to My DM", b"l:dm"),
                Button.inline("🧹 Clear Token", b"l:clrtok"),
            ],
            [
                Button.inline(
                    "🔔 Mode: All" if cfg["verbosity"] == "all" else "🔔 Mode: Summary/Err",
                    b"l:mode",
                ),
                Button.inline("🔗 Auto-Join: ON" if auto_join else "🔗 Auto-Join: OFF", b"l:aj"),
            ],
            [Button.inline("🏠 Main Menu", b"m:home")],
        ]
        return text, buttons

    async def build_logs_view(log_filter: str = "all", page: int = 0) -> tuple[str, list[list[Any]]]:
        only_failed = log_filter == "fail"
        limit = 10
        rows = await list_recent_logs(limit=limit, offset=page * limit, only_failed=only_failed)

        header = "📜 <b>Recent Dispatches</b>" + (" (Errors Only)" if only_failed else "")
        if not rows:
            text = f"{header}\n\nNo dispatch logs found."
        else:
            lines = [f"{header} — Page {page + 1}\n"]
            for r in rows:
                icon = "✅" if r["status"] == "sent" else "❌"
                err = f" — <code>{_esc(r['error_message'][:80])}</code>" if r["error_message"] else ""
                lines.append(
                    f"{icon} <b>{_esc(r['account_label'])}</b> → <code>{_esc(r['target_chat_id'])}</code> "
                    f"({_fmt_ago(int(r['created_at']))}){err}"
                )
            text = "\n".join(lines)

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("⬅️ Newer", f"m:logs:{log_filter}:{page - 1}".encode()))
        if len(rows) == limit:
            nav.append(Button.inline("Older ➡️", f"m:logs:{log_filter}:{page + 1}".encode()))

        buttons: list[list[Any]] = []
        if nav:
            buttons.append(nav)
        buttons.append(
            [
                Button.inline("📋 Show All" if only_failed else "❌ Failed Only", f"m:logs:{'all' if only_failed else 'fail'}:0".encode()),
                Button.inline("🔄 Refresh", f"m:logs:{log_filter}:{page}".encode()),
            ]
        )
        buttons.append([Button.inline("🏠 Main Menu", b"m:home")])
        return text, buttons

    # ─────────────────────────── Wizard Finalizer ───────────────────────────

    async def finalize_wizard_campaign(
        event: events.NewMessage.Event | events.CallbackQuery.Event,
        wiz: dict[str, Any],
        target_scope: str,
    ) -> None:
        cid = await create_campaign(
            name=wiz["name"],
            message_template=wiz["message"],
            media_url=wiz.get("media_url", ""),
            cycle_interval_min=int(wiz["interval"]),
            sender_mode=wiz["mode"],
            target_scope=target_scope,
        )
        user_state.pop(OWNER_ID, None)
        if target_scope == "selected":
            text, buttons = await build_campaign_targets_view(cid, 0)
            text = f"✅ <b>Campaign #{cid} created!</b> Now select the group links for it:\n\n" + text
            await render_view(event, text, buttons)
        else:
            text, buttons = await build_campaign_detail_view(cid)
            text = f"✅ <b>Campaign #{cid} created!</b>\n\n" + text
            await render_view(event, text, buttons)

    # ─────────────────────────── Slash Commands ───────────────────────────

    @bot.on(events.NewMessage(pattern=r"^/(start|menu)$"))
    async def cmd_start(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        user_state.pop(OWNER_ID, None)
        text, buttons = await build_home_view()
        await render_view(event, text, buttons)

    @bot.on(events.NewMessage(pattern=r"^/help$"))
    async def cmd_help(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        user_state.pop(OWNER_ID, None)
        text, buttons = build_help_view("overview")
        await render_view(event, text, buttons)

    @bot.on(events.NewMessage(pattern=r"^/addid\s+([\s\S]+)$"))
    async def cmd_addid(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        raw = event.pattern_match.group(1)
        parsed = parse_bulk_targets(raw)
        if not parsed:
            await event.respond(
                "❌ Could not parse a valid group link or ID.\n"
                "Examples: <code>https://t.me/mygroup</code>, <code>https://t.me/+Hash</code>, <code>-1001234567890</code>",
                parse_mode="html",
            )
            return
        for item in parsed:
            await add_target(item["chat_id"], item["title"], item["group_link"], item["invite_hash"])
        await event.respond(
            f"✅ Added <b>{len(parsed)}</b> target(s) to Group Links.",
            buttons=[[Button.inline("🔗 Open Group Links", b"m:tgts:0"), Button.inline("🏠 Menu", b"m:home")]],
            parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^/delid\s+(\S+)$"))
    async def cmd_delid(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        chat_id = event.pattern_match.group(1)
        removed = await remove_target(chat_id)
        await event.respond(
            f"🗑 Removed <code>{_esc(chat_id)}</code>." if removed else f"Target <code>{_esc(chat_id)}</code> not found.",
            parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^/myids$"))
    async def cmd_myids(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text, buttons = await build_targets_view(0)
        await render_view(event, text, buttons)

    @bot.on(events.NewMessage(pattern=r"^/syncids$"))
    async def cmd_syncids(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        accounts = await list_accounts()
        active = [a for a in accounts if a["status"] == "active"]
        if not active:
            await event.respond("No active userbot accounts found. Run <code>python add_account.py</code> first.", parse_mode="html")
            return
        dialogs = await pool.sync_dialogs_to_targets(active[0])
        for chat_id, title, link in dialogs:
            await add_target(chat_id, title, link)
        await event.respond(
            f"✅ Synced <b>{len(dialogs)}</b> groups/channels from <b>{_esc(active[0]['label'])}</b>.",
            buttons=[[Button.inline("🔗 View Group Links", b"m:tgts:0")]],
            parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^/accounts$"))
    async def cmd_accounts(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text, buttons = await build_accounts_view()
        await render_view(event, text, buttons)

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

    @bot.on(events.NewMessage(pattern=r"^/newcampaign\s+([\s\S]+)$"))
    async def cmd_newcampaign(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        raw = event.pattern_match.group(1)
        parts = [p.strip() for p in raw.split("|", 2)]
        if len(parts) < 3 or not parts[1].isdigit():
            await event.respond(
                "Format: <code>/newcampaign Name | 60 | Your {ad|promo} message</code>\n"
                "Or tap <b>📢 Campaigns → ➕ New Campaign</b> for the guided wizard!",
                buttons=[[Button.inline("➕ Open Campaign Wizard", b"c:new")]],
                parse_mode="html",
            )
            return
        cid = await create_campaign(name=parts[0], cycle_interval_min=int(parts[1]), message_template=parts[2])
        text, buttons = await build_campaign_detail_view(cid)
        await render_view(event, f"✅ Created Campaign #{cid}!\n\n" + text, buttons)

    @bot.on(events.NewMessage(pattern=r"^/mode\s+(\d+)\s+(userbot|bot|hybrid)$"))
    async def cmd_mode(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        cid = int(event.pattern_match.group(1))
        mode = event.pattern_match.group(2)
        ok = await set_campaign_mode(cid, mode)
        await event.respond(f"Campaign #{cid} mode set to <code>{mode}</code>." if ok else f"Campaign #{cid} not found.", parse_mode="html")

    @bot.on(events.NewMessage(pattern=r"^/campaigns$"))
    async def cmd_campaigns(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text, buttons = await build_campaigns_view(0)
        await render_view(event, text, buttons)

    @bot.on(events.NewMessage(pattern=r"^/run\s+(\d+)$"))
    async def cmd_run(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        cid = int(event.pattern_match.group(1))
        c = await get_campaign(cid)
        if not c:
            await event.respond(f"Campaign #{cid} not found.")
            return
        if int(c["cycle_interval_min"]) > 0:
            await set_campaign_status(cid, "active", run_immediately=False)
        started = pool.trigger_campaign_now(c)
        await event.respond(
            f"🚀 Campaign #{cid} started!" if started else f"Campaign #{cid} is already running.",
            buttons=[[Button.inline("📢 Open Campaign", f"c:v:{cid}".encode())]],
        )

    @bot.on(events.NewMessage(pattern=r"^/pause\s+(\d+)$"))
    async def cmd_pause(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        cid = int(event.pattern_match.group(1))
        ok = await set_campaign_status(cid, "paused")
        await event.respond(f"⏸ Campaign #{cid} paused." if ok else f"Campaign #{cid} not found.")

    @bot.on(events.NewMessage(pattern=r"^/broadcast\s+([\s\S]+)$"))
    async def cmd_broadcast(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text = event.pattern_match.group(1).strip()
        msg = await event.respond("⚡ Starting multi-account broadcast across enabled targets...")
        sent, failed = await pool.broadcast_now(text)
        await msg.edit(
            f"⚡ <b>Broadcast Finished</b>\n• <b>Sent:</b> {sent}\n• <b>Failed:</b> {failed}",
            buttons=[[Button.inline("📜 View Logs", b"m:logs:all:0"), Button.inline("🏠 Main Menu", b"m:home")]],
            parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^/logger$"))
    async def cmd_logger(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text, buttons = await build_logger_view()
        await render_view(event, text, buttons)

    @bot.on(events.NewMessage(pattern=r"^/logs$"))
    async def cmd_logs(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        text, buttons = await build_logs_view("all", 0)
        await render_view(event, text, buttons)

    # ─────────────────────────── Text Input Handler ───────────────────────────

    @bot.on(events.NewMessage())
    async def handle_pending_input(event: events.NewMessage.Event) -> None:
        if not is_owner(event):
            return
        raw = (event.raw_text or "").strip()
        if not raw or raw.startswith("/"):
            return

        state = user_state.get(OWNER_ID)
        if not state:
            return

        action = state["action"]

        if action in ("add_targets", "add_campaign_targets"):
            parsed = parse_bulk_targets(raw)
            if not parsed:
                await event.respond(
                    "❌ No valid links or chat IDs recognized.\n"
                    "Try <code>https://t.me/groupname</code>, <code>https://t.me/+InviteHash</code>, "
                    "<code>@username</code>, or <code>-1001234567890</code>.",
                    buttons=[[Button.inline("❌ Cancel", b"m:home")]],
                    parse_mode="html",
                )
                return

            added_ids: list[int] = []
            for item in parsed:
                tid = await add_target(item["chat_id"], item["title"], item["group_link"], item["invite_hash"])
                if tid:
                    added_ids.append(tid)

            if action == "add_campaign_targets":
                cid = int(state["cid"])
                for tid in added_ids:
                    await add_campaign_target(cid, tid)
                user_state.pop(OWNER_ID, None)
                text, buttons = await build_campaign_targets_view(cid, 0)
                await render_view(
                    event,
                    f"✅ Added &amp; selected <b>{len(added_ids)}</b> group link(s)!\n\n" + text,
                    buttons,
                )
            else:
                user_state.pop(OWNER_ID, None)
                text, buttons = await build_targets_view(0)
                await render_view(
                    event,
                    f"✅ Added <b>{len(added_ids)}</b> group link(s)!\n\n" + text,
                    buttons,
                )
            return

        if action == "wiz_name":
            state["wiz"]["name"] = raw[:80]
            state["action"] = "wiz_msg"
            await event.respond(
                "✍️ <b>Step 2/5: Ad Message</b>\n\n"
                "Send your promotional message.\n"
                "• Spintax supported: <code>{Hey|Hello} check out our offer!</code>\n"
                "• Group name placeholder: <code>{{title}}</code>",
                buttons=[[Button.inline("❌ Cancel", b"c:w:cancel")]],
                parse_mode="html",
            )
            return

        if action == "wiz_msg":
            state["wiz"]["message"] = raw
            state["action"] = "wiz_media"
            await event.respond(
                "🖼 <b>Step 3/5: Media URL (Optional)</b>\n\n"
                "Send a direct <code>https://...</code> image/video URL, or tap <b>Skip</b>.",
                buttons=[
                    [Button.inline("⏭ Skip Media", b"c:w:skipmedia")],
                    [Button.inline("❌ Cancel", b"c:w:cancel")],
                ],
                parse_mode="html",
            )
            return

        if action == "wiz_media":
            if not is_valid_media_url(raw):
                await event.respond(
                    "❌ Invalid URL. Please send an <code>http://</code> or <code>https://</code> media link, or tap Skip.",
                    buttons=[[Button.inline("⏭ Skip Media", b"c:w:skipmedia"), Button.inline("❌ Cancel", b"c:w:cancel")]],
                    parse_mode="html",
                )
                return
            state["wiz"]["media_url"] = raw
            state["action"] = "wiz_interval"
            await event.respond(
                "⏱ <b>Step 4/5: Repeat Interval</b>\n\nHow often should this campaign run?",
                buttons=[
                    [
                        Button.inline("1️⃣ One-shot", b"c:w:iv:0"),
                        Button.inline("15m", b"c:w:iv:15"),
                        Button.inline("30m", b"c:w:iv:30"),
                    ],
                    [
                        Button.inline("60m", b"c:w:iv:60"),
                        Button.inline("180m", b"c:w:iv:180"),
                        Button.inline("✏️ Custom", b"c:w:iv:custom"),
                    ],
                    [Button.inline("❌ Cancel", b"c:w:cancel")],
                ],
                parse_mode="html",
            )
            return

        if action == "wiz_interval_custom":
            if not raw.isdigit():
                await event.respond("Please enter a number of minutes (e.g. <code>45</code>, or <code>0</code> for one-shot).", parse_mode="html")
                return
            state["wiz"]["interval"] = int(raw)
            state["action"] = "wiz_mode"
            await event.respond(
                "🔀 <b>Step 5/5: Choose Sender Mode</b>",
                buttons=[
                    [Button.inline("👤 Userbot Pool", b"c:w:md:userbot")],
                    [Button.inline("🤖 Controller Bot", b"c:w:md:bot")],
