#!/usr/bin/env python3
"""
@def_queue_bot v2 — Hardened DM-first Defense Queue Bot for AITU IT-2406.
Designed to run safely via outbound-only long polling on a smartphone (Termux).
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import stat
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path
from typing import Any

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from db import LocalSQLiteStore, SupabaseStore
from schedule import (
    COURSES,
    generate_term_night_unlocks,
    get_unlocked_upcoming_sessions,
    now_almaty,
    parse_session_code,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def enforce_env_permissions(path: Path) -> None:
    """Ensure .env is owner-only (0600) on POSIX / Android Termux."""
    if not path.exists() or os.name != "posix":
        return
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            path.chmod(0o600)
    except OSError:
        pass


def load_env(path: Path) -> None:
    enforce_env_permissions(path)
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(ENV_PATH)

BOT_TOKEN = (
    os.environ.get("BOT_TOKEN")
    or os.environ.get("TELEGRAM_BOT_TOKEN")
    or os.environ.get("TELEGRAM_TOKEN")
    or ""
).strip()
OWNER_USER_ID = int(os.environ.get("OWNER_USER_ID", "0") or "0")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
CALENDAR_URL = os.environ.get("CALENDAR_URL", "").strip()
ALLOW_LOCAL_SQLITE = os.environ.get("ALLOW_LOCAL_SQLITE", "0").strip() == "1"


class SecretRedactFilter(logging.Filter):
    """Scrub BOT_TOKEN and SUPABASE_SERVICE_ROLE_KEY from all logs & tracebacks."""

    def __init__(self, secrets_to_hide: list[str]) -> None:
        super().__init__()
        self._secrets = [s for s in secrets_to_hide if s and len(s) >= 12]

    def _scrub(self, text: str) -> str:
        out = text
        for sec in self._secrets:
            if sec in out:
                out = out.replace(sec, "[REDACTED]")
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._scrub(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._scrub(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._scrub(a) if isinstance(a, str) else a for a in record.args
                )
        return True


logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_redact = SecretRedactFilter([BOT_TOKEN, SUPABASE_SERVICE_ROLE_KEY])
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_redact)

logger = logging.getLogger("def_queue_bot")


def create_store() -> SupabaseStore | LocalSQLiteStore:
    if SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY:
        logger.info("Using hardened SupabaseStore (%s)", SUPABASE_URL)
        return SupabaseStore(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
    if ALLOW_LOCAL_SQLITE:
        logger.warning(
            "SUPABASE_URL not configured — running with LocalSQLiteStore (dev mode)"
        )
        return LocalSQLiteStore(
            BASE_DIR / "queues_v2_local.db",
            demo_json_path=BASE_DIR / "docs" / "demo_state.json",
        )
    raise RuntimeError(
        "SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in .env "
        "(or set ALLOW_LOCAL_SQLITE=1 for offline local testing)."
    )


store = create_store()
queue_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
session_create_lock = asyncio.Lock()


# ----------------------------------------------------------------------
# Rate Limiter & Group Membership Cache
# ----------------------------------------------------------------------
class SlidingRateLimiter:
    def __init__(self, max_events: int, window_sec: float) -> None:
        self.max_events = max_events
        self.window_sec = window_sec
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        dq = self._hits[user_id]
        while dq and now - dq[0] > self.window_sec:
            dq.popleft()
        if len(dq) >= self.max_events:
            return False
        dq.append(now)
        return True


action_limiter = SlidingRateLimiter(max_events=25, window_sec=30.0)
create_limiter = SlidingRateLimiter(max_events=4, window_sec=600.0)

# user_id -> (is_member, is_group_admin, expires_monotonic)
_member_cache: dict[int, tuple[bool, bool, float]] = {}

MAX_QUEUES_PER_SESSION = 5
AUTO_ARCHIVE_GRACE_MINUTES = 45


def sanitize_label(raw: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", raw).strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean[:32]


def get_thread_id(msg: Message | None) -> int | None:
    if not msg:
        return None
    if getattr(msg, "is_topic_message", False) and msg.message_thread_id:
        return msg.message_thread_id
    return None


def build_message_link(
    chat_id: int, thread_id: int | None, message_id: int | None
) -> str | None:
    if not message_id or chat_id > 0:
        return None
    s = str(chat_id)
    if s.startswith("-100"):
        internal = s[4:]
        if thread_id:
            return f"https://t.me/c/{internal}/{thread_id}/{message_id}"
        return f"https://t.me/c/{internal}/{message_id}"
    return None


async def sync_seen_user(update: Update) -> None:
    user = update.effective_user
    if not user or user.is_bot:
        return
    chat = update.effective_chat
    dm_id = chat.id if (chat and chat.type == ChatType.PRIVATE) else None
    await store.upsert_user(
        user_id=user.id,
        first_name=user.first_name or "Student",
        last_name=user.last_name,
        username=user.username,
        dm_chat_id=dm_id,
    )


async def check_group_access(bot: Bot, user_id: int) -> tuple[bool, bool, str]:
    """
    Verify user is a member of the bound IT-2406 group.
    Returns (allowed, is_group_admin, deny_reason).
    """
    if OWNER_USER_ID and user_id == OWNER_USER_ID:
        return (True, True, "")

    bound = await store.get_bound_group()
    if not bound:
        return (
            False,
            False,
            "The bot is not bound to the group yet. Ask the admin to run /bind in the target topic.",
        )

    now_m = time.monotonic()
    cached = _member_cache.get(user_id)
    if cached and cached[2] > now_m:
        if not cached[0]:
            return (False, False, "Access restricted to IT-2406 group members.")
        return (True, cached[1], "")

    try:
        member = await bot.get_chat_member(bound["chat_id"], user_id)
        status = member.status
        is_admin = status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        is_member = is_admin or status == ChatMemberStatus.MEMBER or (
            status == ChatMemberStatus.RESTRICTED and bool(getattr(member, "is_member", False))
        )
        ttl = 300.0 if is_member else 30.0
        _member_cache[user_id] = (is_member, is_admin, now_m + ttl)
        if not is_member:
            return (False, False, "Access restricted to IT-2406 group members.")
        return (True, is_admin, "")
    except TelegramError as exc:
        logger.warning("getChatMember check failed for user %s: %s", user_id, exc)
        return (False, False, "Could not verify group membership right now. Try again shortly.")


async def can_moderate_queue(
    bot: Bot, queue: dict[str, Any], user_id: int, username: str | None = None
) -> bool:
    if OWNER_USER_ID and user_id == OWNER_USER_ID:
        return True
    if queue["creator_id"] == user_id:
        return True
    if await store.is_moderator(user_id, username):
        return True
    allowed, is_admin, _ = await check_group_access(bot, user_id)
    return allowed and is_admin


async def is_global_moderator(
    bot: Bot, user_id: int, username: str | None = None
) -> bool:
    if OWNER_USER_ID and user_id == OWNER_USER_ID:
        return True
    if await store.is_moderator(user_id, username):
        return True
    allowed, is_admin, _ = await check_group_access(bot, user_id)
    return allowed and is_admin


# ----------------------------------------------------------------------
# Rendering Group Announcement Card & Turn Alerts
# ----------------------------------------------------------------------
def render_group_card(
    queue: dict[str, Any],
    waiting: list[dict[str, Any]],
    done: list[dict[str, Any]],
) -> str:
    c_info = COURSES.get(queue["course"])
    emoji = c_info.emoji if c_info else "📋"
    lines: list[str] = [f"{emoji} <b>{html.escape(queue['title'])}</b>"]

    badges: list[str] = []
    if queue["is_archived"]:
        badges.append("📦 Closed")
    elif queue["is_locked"]:
        badges.append("🔒 Signups locked")
    if badges:
        lines.append(f"<i>{' • '.join(badges)}</i>")

    lines.append("")
    live = len(done) > 0

    if not waiting:
        if queue["is_archived"]:
            lines.append("<i>Queue finished.</i>")
        elif done:
            lines.append("<i>Everyone in queue has defended 🎉</i>")
        else:
            lines.append("<i>Queue is empty — tap Join below.</i>")
    else:
        for idx, entry in enumerate(waiting, start=1):
            prefix = "▶️ " if (live and idx == 1) else ""
            name = html.escape(entry["full_name"])
            uname = (
                f" (@{html.escape(entry['username'])})"
                if entry.get("username")
                else ""
            )
            lines.append(f"{idx}. {prefix}<b>{name}</b>{uname}")

    if done:
        done_names = ", ".join(html.escape(e["first_name"]) for e in done)
        lines.append("")
        lines.append(f"✅ <b>Done ({len(done)}):</b> {done_names}")

    lines.append("")
    lines.append(f"👥 Waiting: <b>{len(waiting)}</b>")
    return "\n".join(lines)


def build_group_card_kb(
    queue: dict[str, Any], bot_username: str
) -> InlineKeyboardMarkup | None:
    if queue["is_archived"]:
        return None
    qid = queue["id"]
    buttons: list[InlineKeyboardButton] = []
    if not queue["is_locked"]:
        buttons.append(
            InlineKeyboardButton("➕ Join", callback_data=f"g:join:{qid}")
        )
    buttons.append(
        InlineKeyboardButton(
            "🤖 Open Bot",
            url=f"https://t.me/{bot_username}?start=q_{qid}",
        )
    )
    return InlineKeyboardMarkup([buttons])


async def refresh_group_card(bot: Bot, queue_id: int) -> None:
    queue = await store.get_queue(queue_id)
    if not queue or not queue.get("message_id"):
        return
    waiting, done = await store.get_entries(queue_id)
    text = render_group_card(queue, waiting, done)
    me = await bot.get_me()
    kb = build_group_card_kb(queue, me.username)
    try:
        await bot.edit_message_text(
            chat_id=queue["chat_id"],
            message_id=queue["message_id"],
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        logger.warning("Could not edit group card %s: %s", queue_id, exc)
    except RetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        try:
            await bot.edit_message_text(
                chat_id=queue["chat_id"],
                message_id=queue["message_id"],
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except TelegramError:
            pass
    except TelegramError as exc:
        logger.warning("Telegram error updating group card %s: %s", queue_id, exc)


async def notify_turn_advance(
    bot: Bot, queue_id: int, prev_top_two: list[int]
) -> None:
    queue = await store.get_queue(queue_id)
    if not queue or queue["is_archived"]:
        return
    waiting, done = await store.get_entries(queue_id)
    if not waiting or not done:
        return

    for pos, entry in enumerate(waiting[:2], start=1):
        uid = entry["user_id"]
        old_pos = prev_top_two.index(uid) + 1 if uid in prev_top_two else 999
        if pos >= old_pos:
            continue
        u = await store.get_user(uid)
        if not u or not u.get("dm_chat_id") or not u.get("notify_turn"):
            continue
        if pos == 1:
            txt = (
                f"🟢 <b>You're up (#1)!</b>\n"
                f"Queue: <b>{html.escape(queue['title'])}</b>"
            )
        else:
            txt = (
                f"⏳ <b>Get ready (#2)!</b>\n"
                f"1 person ahead of you in <b>{html.escape(queue['title'])}</b>."
            )
        try:
            await bot.send_message(
                chat_id=u["dm_chat_id"],
                text=txt,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📋 Open Queue", callback_data=f"dm:q:{queue_id}")]]
                ),
            )
        except (Forbidden, TelegramError):
            pass


# ----------------------------------------------------------------------
# One-Time Silent Group Bind (/bind by OWNER_USER_ID only)
# ----------------------------------------------------------------------
async def cmd_bind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text("Run /bind inside the target group topic (e.g. ОЧЕРЕДЬ НА ДЕФЕНС).")
        return
    if not OWNER_USER_ID or user.id != OWNER_USER_ID:
        # Silently ignore unauthorized /bind in groups
        return

    thread_id = get_thread_id(msg)
    await store.set_bound_group(chat.id, thread_id, chat.title or "IT-2406")
    _member_cache.clear()

    # Delete the /bind command immediately to leave zero trace in the topic
    try:
        await msg.delete()
    except TelegramError:
        pass

    topic_note = f" (topic thread #{thread_id})" if thread_id else ""
    try:
        await context.bot.send_message(
            chat_id=user.id,
            text=(
                f"✅ <b>Group bound!</b>\n"
                f"Queue announcements will post to <b>{html.escape(chat.title or str(chat.id))}</b>"
                f"{topic_note}."
            ),
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        pass


# ----------------------------------------------------------------------
# Group Card [➕ Join] Callback
# ----------------------------------------------------------------------
async def cb_group_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return
    if not action_limiter.allow(user.id):
        await query.answer("Too many taps — wait a few seconds.", show_alert=True)
        return

    await sync_seen_user(update)
    allowed, _, reason = await check_group_access(context.bot, user.id)
    if not allowed:
        await query.answer(reason, show_alert=True)
        return

    qid = int(query.data.split(":")[2])
    async with queue_locks[qid]:
        outcome, pos = await store.join_queue(
            queue_id=qid,
            user_id=user.id,
            first_name=user.first_name or "Student",
            last_name=user.last_name,
            username=user.username,
        )
        if outcome == "joined":
            await refresh_group_card(context.bot, qid)
            await query.answer(f"✅ Joined! Your spot: #{pos}")
        elif outcome == "already":
            await query.answer(
                f"You're already #{pos}. Tap 'Open Bot' to leave, swap, or mark Done."
            )
        elif outcome == "already_done":
            await query.answer(
                "You already marked Done in this queue. Open the bot in DM to undo.",
                show_alert=True,
            )
        elif outcome == "locked":
            await query.answer("🔒 Signups for this queue are locked.", show_alert=True)
        elif outcome == "full":
            await query.answer("This queue is full.", show_alert=True)
        else:
            await query.answer("This queue is closed.", show_alert=True)


# ----------------------------------------------------------------------
# DM Screens (Home, Create, Browse, Queue Panel, Admin)
# ----------------------------------------------------------------------
async def render_home_screen(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    u = await store.get_user(user_id)
    notify_on = bool(u["notify_turn"]) if u else True
    my_queues = await store.list_user_queues(user_id)
    all_active = await store.list_active_queues()

    lines = [
        "👋 <b>IT-2406 Defense Queues</b>",
        f"Active queues: <b>{len(all_active)}</b> • Your queues: <b>{len(my_queues)}</b>",
    ]

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("➕ Create Queue", callback_data="dm:new"),
            InlineKeyboardButton(
                f"📂 Active ({len(all_active)})", callback_data="dm:all"
            ),
        ]
    ]

    if my_queues:
        lines.append("\n<b>Your active queues:</b>")
        for q in my_queues[:8]:
            c = COURSES.get(q["course"])
            em = c.emoji if c else "📋"
            short = q["title"][:38] + ("…" if len(q["title"]) > 38 else "")
            lines.append(f"• {em} {html.escape(q['title'])} (<b>{q['waiting_count']}</b>)")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{em} {short} ({q['waiting_count']})",
                        callback_data=f"dm:q:{q['id']}",
                    )
                ]
            )

    bell_lbl = "🔔 Turn Alerts: ON" if notify_on else "🔕 Turn Alerts: OFF"
    util_row = [InlineKeyboardButton(bell_lbl, callback_data="dm:homebell")]
    if CALENDAR_URL:
        util_row.append(InlineKeyboardButton("📅 Web Calendar", url=CALENDAR_URL))
    rows.append(util_row)

    if OWNER_USER_ID and user_id == OWNER_USER_ID:
        rows.append(
            [InlineKeyboardButton("🛡 Admin & Moderators", callback_data="dm:admin")]
        )

    return ("\n".join(lines), InlineKeyboardMarkup(rows))


async def render_queue_panel(
    bot: Bot, user_id: int, username: str | None, queue_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    queue = await store.get_queue(queue_id)
    if not queue:
        return (
            "⚠️ Queue not found (it may have been deleted).",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🏠 Home", callback_data="dm:home")]]
            ),
        )

    waiting, done = await store.get_entries(queue_id)
    my_wait_idx = next(
        (i for i, e in enumerate(waiting) if e["user_id"] == user_id), None
    )
    is_done = any(e["user_id"] == user_id for e in done)
    can_mod = await can_moderate_queue(bot, queue, user_id, username)
    can_delete = await is_global_moderator(bot, user_id, username) or (
        queue["creator_id"] == user_id and len(waiting) <= 1 and len(done) == 0
    )

    c_info = COURSES.get(queue["course"])
    em = c_info.emoji if c_info else "📋"
    lines = [f"{em} <b>{html.escape(queue['title'])}</b>"]

    if queue["is_archived"]:
        lines.append("<i>📦 Closed</i>")
    elif queue["is_locked"]:
        lines.append("<i>🔒 Signups locked</i>")

    if my_wait_idx is not None:
        lines.append(f"📍 Your spot: <b>#{my_wait_idx + 1}</b> of {len(waiting)}")
    elif is_done:
        lines.append("✅ Status: <b>Defended (Done)</b>")
    else:
        lines.append("⚪ Status: <i>Not joined</i>")

    link = build_message_link(queue["chat_id"], queue["thread_id"], queue.get("message_id"))
    if link:
        lines.append(f'🔗 <a href="{link}">View card in group ↗</a>')

    lines.append("")
    live = len(done) > 0
    if not waiting:
        lines.append("<i>No one waiting right now.</i>")
    else:
        for idx, e in enumerate(waiting, start=1):
            mark = "▶️ " if (live and idx == 1) else ""
            you = " <i>(you)</i>" if e["user_id"] == user_id else ""
            lines.append(f"{idx}. {mark}<b>{html.escape(e['full_name'])}</b>{you}")

    if done:
        done_str = ", ".join(html.escape(e["first_name"]) for e in done)
        lines.append(f"\n✅ <b>Done ({len(done)}):</b> {done_str}")

    rows: list[list[InlineKeyboardButton]] = []
    if not queue["is_archived"]:
        if my_wait_idx is not None:
            rows.append(
                [
                    InlineKeyboardButton("✅ Mark Done", callback_data=f"dm:done:{queue_id}"),
                    InlineKeyboardButton("➖ Leave", callback_data=f"dm:leave:{queue_id}"),
                ]
            )
            rows.append(
                [
                    InlineKeyboardButton("⤵️ Move Down 1", callback_data=f"dm:down:{queue_id}"),
                    InlineKeyboardButton("🔄 Swap Spot", callback_data=f"dm:swaplist:{queue_id}"),
                ]
            )
        elif is_done:
            if not queue["is_locked"]:
                rows.append(
                    [
                        InlineKeyboardButton(
                            "↩️ Undo Done (Re-join end)",
                            callback_data=f"dm:undo:{queue_id}",
                        )
                    ]
                )
        elif not queue["is_locked"]:
            rows.append(
                [
                    InlineKeyboardButton(
                        "➕ Join Queue", callback_data=f"dm:join:{queue_id}"
                    )
                ]
            )

        if can_mod:
            lock_lbl = "🔓 Unlock" if queue["is_locked"] else "🔒 Lock"
            rows.append(
                [
                    InlineKeyboardButton(
                        "✏️ Manage List", callback_data=f"dm:members:{queue_id}"
                    ),
                    InlineKeyboardButton(lock_lbl, callback_data=f"dm:lock:{queue_id}"),
                ]
            )
            mod_bottom = [
                InlineKeyboardButton("📦 Close Queue", callback_data=f"dm:close:{queue_id}")
            ]
            if can_delete:
                mod_bottom.append(
                    InlineKeyboardButton("🗑 Delete", callback_data=f"dm:del:{queue_id}")
                )
            rows.append(mod_bottom)

    rows.append(
        [
            InlineKeyboardButton("🔄 Refresh", callback_data=f"dm:q:{queue_id}"),
            InlineKeyboardButton("🏠 Home", callback_data="dm:home"),
        ]
    )
    return ("\n".join(lines), InlineKeyboardMarkup(rows))


async def create_and_announce_queue(
    bot: Bot,
    user: Any,
    session_code: str,
    raw_label: str,
) -> tuple[bool, str, int | None]:
    if not create_limiter.allow(user.id):
        return (False, "Rate limit reached: wait a few minutes before creating more queues.", None)

    bound = await store.get_bound_group()
    if not bound:
        return (False, "Group is not bound yet. Run /bind in the target group topic first.", None)

    session = parse_session_code(session_code)
    if not session:
        return (False, "Invalid class session.", None)

    open_dates = await store.get_open_dates()
    if session.date_iso not in open_dates or session.dt_end <= now_almaty():
        return (False, "This class day is not open for queue creation.", None)

    label = sanitize_label(raw_label)

    async with session_create_lock:
        existing = await store.count_session_queues(
            bound["chat_id"], session.course_code, session.dt_start.isoformat()
        )
        if len(existing) >= MAX_QUEUES_PER_SESSION:
            return (
                False,
                f"Maximum of {MAX_QUEUES_PER_SESSION} active queues reached for this class.",
                None,
            )
        if any(q["label"].strip().lower() == label.lower() for q in existing):
            dup = next(q for q in existing if q["label"].strip().lower() == label.lower())
            return (
                False,
                "A queue with this exact label already exists for that class — opening it.",
                int(dup["id"]),
            )

        title = session.format_queue_title(label)
        queue = await store.create_queue_with_creator(
            chat_id=bound["chat_id"],
            thread_id=bound["thread_id"],
            course=session.course_code,
            session_date=session.date_iso,
            session_start_iso=session.dt_start.isoformat(),
            session_end_iso=session.dt_end.isoformat(),
            room=session.room,
            label=label,
            title=title,
            creator_id=user.id,
            creator_first_name=user.first_name or "Student",
            creator_last_name=user.last_name,
            creator_username=user.username,
        )

    qid = int(queue["id"])
    waiting, done = await store.get_entries(qid)
    card_text = render_group_card(queue, waiting, done)
    me = await bot.get_me()
    card_kb = build_group_card_kb(queue, me.username)

    send_kwargs: dict[str, Any] = {
        "chat_id": bound["chat_id"],
        "text": card_text,
        "parse_mode": ParseMode.HTML,
        "reply_markup": card_kb,
        "disable_web_page_preview": True,
    }
    if bound["thread_id"]:
        send_kwargs["message_thread_id"] = bound["thread_id"]

    try:
        sent = await bot.send_message(**send_kwargs)
        await store.set_queue_message(qid, sent.message_id, bound["thread_id"])
    except TelegramError as exc:
        logger.error("Failed to post announcement card to group: %s", exc)

    return (True, "Queue created! You are #1.", qid)


# ----------------------------------------------------------------------
# Private Chat Command Handlers
# ----------------------------------------------------------------------
async def ensure_dm_authorized(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.type != ChatType.PRIVATE:
        return False
    if not action_limiter.allow(user.id):
        if update.callback_query:
            await update.callback_query.answer("Slow down a bit.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("Too many requests — wait a few seconds.")
        return False

    await sync_seen_user(update)
    allowed, _, reason = await check_group_access(context.bot, user.id)
    if not allowed:
        if update.callback_query:
            await update.callback_query.answer(reason, show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(f"🔒 {reason}")
        return False
    return True


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    user = update.effective_user
    if not chat or not msg or not user or chat.type != ChatType.PRIVATE:
        return
    if not await ensure_dm_authorized(update, context):
        return

    context.user_data.pop("awaiting", None)

    if context.args and context.args[0].startswith("q_"):
        raw_id = context.args[0][2:]
        if raw_id.isdigit():
            text, kb = await render_queue_panel(
                context.bot, user.id, user.username, int(raw_id)
            )
            await msg.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            return

    text, kb = await render_home_screen(user.id)
    await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        disable_web_page_preview=True,
    )


async def cmd_dm_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_dm_authorized(update, context):
        return
    msg = update.effective_message
    if not msg:
        return
    context.user_data.pop("awaiting", None)
    text, kb = await build_create_session_picker()
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_dm_queues(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_dm_authorized(update, context):
        return
    msg = update.effective_message
    if not msg:
        return
    context.user_data.pop("awaiting", None)
    text, kb = await build_all_queues_screen()
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_dm_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    if not chat or not msg or chat.type != ChatType.PRIVATE:
        return
    if not await ensure_dm_authorized(update, context):
        return
    cal_line = f'\n• <a href="{CALENDAR_URL}">Open Web Calendar ↗</a>' if CALENDAR_URL else ""
    await msg.reply_text(
        "📖 <b>How @def_queue_bot works</b>\n\n"
        "• Classes unlock silently up to <b>4 days ahead</b> (overnight at a random time).\n"
        "• Tap <b>➕ Create Queue</b> → pick an unlocked class → type a label (e.g. <code>asik 4</code>).\n"
        "• You are added as <b>#1</b> and an announcement card posts to <b>ОЧЕРЕДЬ НА ДЕФЕНС</b>.\n"
        "• Manage your spot (Done, Leave, Move Down, Swap) right here in DM without cluttering the group."
        f"{cal_line}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    user = update.effective_user
    if not chat or not msg or not user or chat.type != ChatType.PRIVATE:
        return
    await msg.reply_text(
        f"Your Telegram user ID: <code>{user.id}</code>", parse_mode=ParseMode.HTML
    )


async def build_create_session_picker() -> tuple[str, InlineKeyboardMarkup]:
    open_dates = await store.get_open_dates()
    sessions = get_unlocked_upcoming_sessions(open_dates)
    if not sessions:
        return (
            "📭 <b>No unlocked practical classes in the next 4 days.</b>\n"
            "<i>Upcoming days unlock automatically overnight (4 days ahead).</i>",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🏠 Home", callback_data="dm:home")]]
            ),
        )

    rows = [
        [
            InlineKeyboardButton(
                s.button_label, callback_data=f"dm:pick:{s.session_code}"
            )
        ]
        for s in sessions
    ]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="dm:home")])
    return (
        "➕ <b>Create a Defense Queue</b>\n"
        "Select an unlocked class (4-day forward window):",
        InlineKeyboardMarkup(rows),
    )


async def build_all_queues_screen() -> tuple[str, InlineKeyboardMarkup]:
    queues = await store.list_active_queues()
    if not queues:
        return (
            "📭 <b>No active queues right now.</b>",
            InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ Create Queue", callback_data="dm:new")],
                    [InlineKeyboardButton("🏠 Home", callback_data="dm:home")],
                ]
            ),
        )

    lines = [f"📂 <b>Active Queues ({len(queues)}):</b>\n"]
    rows: list[list[InlineKeyboardButton]] = []
    for idx, q in enumerate(queues, start=1):
        c = COURSES.get(q["course"])
        em = c.emoji if c else "📋"
        lines.append(
            f"{idx}. {em} <b>{html.escape(q['title'])}</b> — waiting: <b>{q['waiting_count']}</b>"
        )
        short = q["title"][:38] + ("…" if len(q["title"]) > 38 else "")
        rows.append(
            [
                InlineKeyboardButton(
                    f"{em} {short} ({q['waiting_count']})",
                    callback_data=f"dm:q:{q['id']}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("➕ Create Queue", callback_data="dm:new"),
            InlineKeyboardButton("🏠 Home", callback_data="dm:home"),
        ]
    )
    return ("\n".join(lines), InlineKeyboardMarkup(rows))


# ----------------------------------------------------------------------
# DM Callback Handler
# ----------------------------------------------------------------------
async def cb_dm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_dm_authorized(update, context):
        return
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return

    parts = query.data.split(":")
    action = parts[1]
    context.user_data.pop("awaiting", None)

    if action == "home":
        await query.answer()
        text, kb = await render_home_screen(user.id)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "homebell":
        enabled = await store.toggle_user_notify(user.id)
        await query.answer("🔔 Turn alerts enabled" if enabled else "🔕 Turn alerts disabled")
        text, kb = await render_home_screen(user.id)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "new":
        await query.answer()
        text, kb = await build_create_session_picker()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if action == "all":
        await query.answer()
        text, kb = await build_all_queues_screen()
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if action == "pick":
        session_code = parts[2]
        session = parse_session_code(session_code)
        open_dates = await store.get_open_dates()
        if not session or session.date_iso not in open_dates or session.dt_end <= now_almaty():
            await query.answer("This class session is locked or has ended.", show_alert=True)
            return

        bound = await store.get_bound_group()
        existing = (
            await store.count_session_queues(
                bound["chat_id"], session.course_code, session.dt_start.isoformat()
            )
            if bound
            else []
        )

        context.user_data["awaiting"] = {"type": "label", "session_code": session_code}
        lines = [
            f"{session.course.emoji} <b>{html.escape(session.format_queue_title())}</b>\n",
            "Type a short label for this queue (e.g. <code>asik 4</code>, <code>lab 2</code>) "
            "or tap <b>Skip label</b>:",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        if existing:
            lines.append("\n⚠️ <b>Already open for this class:</b>")
            for ex in existing:
                lbl = ex["label"] or "General"
                lines.append(f"• {html.escape(lbl)}")
                rows.append(
                    [
                        InlineKeyboardButton(
                            f"👉 Open existing: {lbl}",
                            callback_data=f"dm:q:{ex['id']}",
                        )
                    ]
                )
        rows.append(
            [
                InlineKeyboardButton(
                    "⏭ Skip label (general queue)",
                    callback_data=f"dm:mk:{session_code}",
                )
            ]
        )
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="dm:new")])
        await query.answer()
        await query.edit_message_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if action == "mk":
        session_code = parts[2]
        ok, info, qid = await create_and_announce_queue(
            context.bot, user, session_code, ""
        )
        await query.answer(info, show_alert=not ok)
        if qid:
            text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
            )
        return

    # Owner Admin & Moderators Panel
    if action.startswith("admin"):
        if not OWNER_USER_ID or user.id != OWNER_USER_ID:
            await query.answer("Owner only.", show_alert=True)
            return

        if action == "admin":
            await query.answer()
            text, kb = await render_admin_panel()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        if action == "adminaddmod":
            await query.answer()
            context.user_data["awaiting"] = {"type": "addmod"}
            await query.edit_message_text(
                "🛡 Send the <code>@username</code> (e.g. <code>@liiyalish</code>) or numeric Telegram ID of the moderator to add:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Cancel", callback_data="dm:admin")]]
                ),
            )
            return

        if action == "admindelmod":
            mod_id = int(parts[2])
            await store.remove_moderator(mod_id)
            await query.answer("Moderator removed")
            text, kb = await render_admin_panel()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

    # Queue-specific actions (`dm:<action>:<qid>...`)
    qid = int(parts[2])

    if action == "q":
        await query.answer()
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "join":
        async with queue_locks[qid]:
            outcome, pos = await store.join_queue(
                queue_id=qid,
                user_id=user.id,
                first_name=user.first_name or "Student",
                last_name=user.last_name,
                username=user.username,
            )
            if outcome == "joined":
                await refresh_group_card(context.bot, qid)
                await query.answer(f"✅ Joined at #{pos}!")
            elif outcome == "already":
                await query.answer(f"Already in queue (#{pos})")
            elif outcome == "already_done":
                await query.answer("Already marked Done — use Undo Done to re-enter.", show_alert=True)
            else:
                await query.answer("Signups are closed.", show_alert=True)
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "leave":
        async with queue_locks[qid]:
            waiting_before, _ = await store.get_entries(qid)
            prev_top = [e["user_id"] for e in waiting_before[:2]]
            removed = await store.leave_queue(qid, user.id)
            if removed:
                await refresh_group_card(context.bot, qid)
                await notify_turn_advance(context.bot, qid, prev_top)
                await query.answer("➖ Left queue")
            else:
                await query.answer("You are not waiting in this queue.")
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "done":
        async with queue_locks[qid]:
            waiting_before, _ = await store.get_entries(qid)
            prev_top = [e["user_id"] for e in waiting_before[:2]]
            ok = await store.mark_done(qid, user.id)
            if ok:
                await refresh_group_card(context.bot, qid)
                await notify_turn_advance(context.bot, qid, prev_top)
                await query.answer("🎉 Marked Done!")
            else:
                await query.answer("You are not waiting in this queue.")
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "undo":
        async with queue_locks[qid]:
            ok, pos = await store.undo_done(qid, user.id)
            if ok:
                await refresh_group_card(context.bot, qid)
                await query.answer(f"↩️ Re-entered queue at #{pos}")
            else:
                await query.answer("Cannot undo (queue is locked or closed).", show_alert=True)
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "down":
        async with queue_locks[qid]:
            status, skipped_name, new_pos = await store.move_down_one(qid, user.id)
            if status == "moved":
                await refresh_group_card(context.bot, qid)
                await query.answer(f"⤵️ Let {skipped_name} pass. Now #{new_pos}")
            elif status == "already_last":
                await query.answer("You are already last in line.")
            else:
                await query.answer("You are not waiting in this queue.")
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "swaplist":
        waiting, _ = await store.get_entries(qid)
        my_idx = next((i for i, e in enumerate(waiting) if e["user_id"] == user.id), None)
        if my_idx is None:
            await query.answer("You are not waiting in this queue.", show_alert=True)
            return
        others = [(i + 1, e) for i, e in enumerate(waiting) if e["user_id"] != user.id]
        if not others:
            await query.answer("No other students in queue to swap with.", show_alert=True)
            return
        await query.answer()
        rows = [
            [
                InlineKeyboardButton(
                    f"#{pos} {e['full_name']}",
                    callback_data=f"dm:swapto:{qid}:{e['user_id']}",
                )
            ]
            for pos, e in others[:20]
        ]
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"dm:q:{qid}")])
        await query.edit_message_text(
            "🔄 Select a classmate to request a spot swap:",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if action == "swapto":
        target_uid = int(parts[3])
        queue = await store.get_queue(qid)
        if not queue or queue["is_archived"]:
            await query.answer("Queue is closed.", show_alert=True)
            return
        waiting, _ = await store.get_entries(qid)
        me_pair = next(((i + 1, e) for i, e in enumerate(waiting) if e["user_id"] == user.id), None)
        tg_pair = next(((i + 1, e) for i, e in enumerate(waiting) if e["user_id"] == target_uid), None)
        if not me_pair or not tg_pair:
            await query.answer("Student is no longer in the queue.", show_alert=True)
            return

        target_u = await store.get_user(target_uid)
        if not target_u or not target_u.get("dm_chat_id"):
            await query.answer(
                "That classmate hasn't opened @def_queue_bot in DM yet, so they can't receive DM swap requests.",
                show_alert=True,
            )
            return

        swap_id = await store.create_swap_request(qid, user.id, target_uid)
        swap_kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Accept Swap", callback_data=f"swap:yes:{swap_id}:{target_uid}"
                    ),
                    InlineKeyboardButton(
                        "❌ Decline", callback_data=f"swap:no:{swap_id}:{target_uid}"
                    ),
                ]
            ]
        )
        try:
            await context.bot.send_message(
                chat_id=target_u["dm_chat_id"],
                text=(
                    f"🔄 <b>Swap Request</b>\n"
                    f"Queue: <b>{html.escape(queue['title'])}</b>\n"
                    f"<b>{html.escape(me_pair[1]['full_name'])}</b> (#{me_pair[0]}) wants to swap spots "
                    f"with you (#{tg_pair[0]})."
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=swap_kb,
            )
            await query.answer("✅ Swap request sent in DM!", show_alert=True)
        except TelegramError:
            await query.answer("Could not reach that classmate in DM.", show_alert=True)

        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    # Moderation actions below
    queue = await store.get_queue(qid)
    if not queue or not await can_moderate_queue(context.bot, queue, user.id, user.username):
        await query.answer("Moderator / creator permission required.", show_alert=True)
        return

    if action == "lock":
        async with queue_locks[qid]:
            new_state = not bool(queue["is_locked"])
            await store.set_queue_locked(qid, new_state)
            await refresh_group_card(context.bot, qid)
        await query.answer("🔒 Signups locked" if new_state else "🔓 Signups unlocked")
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "members":
        waiting, _ = await store.get_entries(qid)
        if not waiting:
            await query.answer("Queue is currently empty.", show_alert=True)
            return
        await query.answer()
        rows = [
            [
                InlineKeyboardButton(
                    f"✅ #{idx} {e['full_name'][:20]}",
                    callback_data=f"dm:mdone:{qid}:{e['id']}",
                ),
                InlineKeyboardButton(
                    "🗑 Remove",
                    callback_data=f"dm:mrem:{qid}:{e['id']}",
                ),
            ]
            for idx, e in enumerate(waiting[:20], start=1)
        ]
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"dm:q:{qid}")])
        await query.edit_message_text(
            f"✏️ <b>Manage List — {html.escape(queue['title'])}</b>\n"
            "Tap ✅ to mark a student Done, or 🗑 to remove them:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if action in ("mdone", "mrem"):
        entry_id = int(parts[3])
        async with queue_locks[qid]:
            waiting_before, _ = await store.get_entries(qid)
            prev_top = [e["user_id"] for e in waiting_before[:2]]
            if action == "mdone":
                res = await store.mod_mark_done(entry_id)
                note = f"Marked {res['full_name']} Done" if res else "Entry not found"
            else:
                res = await store.mod_remove_entry(entry_id)
                note = f"Removed {res['full_name']}" if res else "Entry not found"
            if res:
                await refresh_group_card(context.bot, qid)
                await notify_turn_advance(context.bot, qid, prev_top)
        await query.answer(note)
        waiting_now, _ = await store.get_entries(qid)
        if not waiting_now:
            text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
            await query.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
            )
        else:
            rows = [
                [
                    InlineKeyboardButton(
                        f"✅ #{idx} {e['full_name'][:20]}",
                        callback_data=f"dm:mdone:{qid}:{e['id']}",
                    ),
                    InlineKeyboardButton(
                        "🗑 Remove",
                        callback_data=f"dm:mrem:{qid}:{e['id']}",
                    ),
                ]
                for idx, e in enumerate(waiting_now[:20], start=1)
            ]
            rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"dm:q:{qid}")])
            await query.edit_message_text(
                f"✏️ <b>Manage List — {html.escape(queue['title'])}</b>\n"
                "Tap ✅ to mark a student Done, or 🗑 to remove them:",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
            )
        return

    if action == "close":
        await query.answer()
        await query.edit_message_text(
            f"📦 Close queue <b>{html.escape(queue['title'])}</b> and remove buttons from the group card?",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Yes, Close Queue", callback_data=f"dm:closeyes:{qid}"
                        )
                    ],
                    [InlineKeyboardButton("⬅️ Cancel", callback_data=f"dm:q:{qid}")],
                ]
            ),
        )
        return

    if action == "closeyes":
        async with queue_locks[qid]:
            await store.archive_queue(qid)
            await refresh_group_card(context.bot, qid)
        await query.answer("Queue closed.")
        text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if action == "del":
        await query.answer()
        await query.edit_message_text(
            f"🗑 Permanently delete <b>{html.escape(queue['title'])}</b> and remove its message from the group?",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "🗑 Yes, Delete Permanently", callback_data=f"dm:delyes:{qid}"
                        )
                    ],
                    [InlineKeyboardButton("⬅️ Cancel", callback_data=f"dm:q:{qid}")],
                ]
            ),
        )
        return

    if action == "delyes":
        waiting_now, done_now = await store.get_entries(qid)
        allowed_del = await is_global_moderator(context.bot, user.id, user.username) or (
            queue["creator_id"] == user.id and len(waiting_now) <= 1 and len(done_now) == 0
        )
        if not allowed_del:
            await query.answer("Only moderators can delete a queue after others join.", show_alert=True)
            return
        async with queue_locks[qid]:
            if queue.get("message_id"):
                try:
                    await context.bot.delete_message(
                        chat_id=queue["chat_id"], message_id=queue["message_id"]
                    )
                except TelegramError:
                    pass
            await store.delete_queue(qid)
        await query.answer("Queue deleted.")
        text, kb = await render_home_screen(user.id)
        await query.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return


async def render_admin_panel() -> tuple[str, InlineKeyboardMarkup]:
    bound = await store.get_bound_group()
    mods = await store.list_moderators()
    if bound:
        t_str = f", thread #{bound['thread_id']}" if bound.get("thread_id") else ""
        b_line = f"✅ Bound group: <b>{html.escape(bound['title'])}</b> (<code>{bound['chat_id']}</code>{t_str})"
    else:
        b_line = "⚠️ Not bound yet — send <code>/bind</code> inside <b>ОЧЕРЕДЬ НА ДЕФЕНС</b>."

    lines = [
        "🛡 <b>Owner Admin & Moderators</b>",
        b_line,
        "\n<b>Queue Moderators</b> (can edit/close/delete any queue):",
    ]
    rows: list[list[InlineKeyboardButton]] = []
    if not mods:
        lines.append("<i>None added yet.</i>")
    else:
        for m in mods:
            uname = f" (@{html.escape(m['username'])})" if m.get("username") else ""
            lbl = html.escape(m.get("label") or str(m.get("user_id") or ""))
            lines.append(f"• {lbl}{uname}")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🗑 Remove {m.get('label') or m.get('username')}",
                        callback_data=f"dm:admindelmod:{m['id']}",
                    )
                ]
            )
    rows.append(
        [InlineKeyboardButton("➕ Add Moderator", callback_data="dm:adminaddmod")]
    )
    rows.append([InlineKeyboardButton("🏠 Home", callback_data="dm:home")])
    return ("\n".join(lines), InlineKeyboardMarkup(rows))


async def cb_swap_response(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_dm_authorized(update, context):
        return
    query = update.callback_query
    user = update.effective_user
    if not query or not user or not query.data:
        return

    parts = query.data.split(":")
    decision = parts[1]
    swap_id = int(parts[2])
    target_uid = int(parts[3])

    if user.id != target_uid:
        await query.answer("This swap request is for another student.", show_alert=True)
        return

    req = await store.get_swap_request(swap_id)
    if not req:
        await query.answer("Swap request not found.", show_alert=True)
        return

    qid = int(req["queue_id"])
    requester_uid = int(req["from_user_id"])

    async with queue_locks[qid]:
        ok, info, _ = await store.resolve_swap_request(
            swap_id, accept=(decision == "yes")
        )
        if ok and decision == "yes":
            await refresh_group_card(context.bot, qid)

    await query.answer(info, show_alert=not ok)
    await query.edit_message_text(f"🔄 {html.escape(info)}", parse_mode=ParseMode.HTML)

    req_u = await store.get_user(requester_uid)
    if req_u and req_u.get("dm_chat_id"):
        try:
            await context.bot.send_message(
                chat_id=req_u["dm_chat_id"],
                text=f"🔄 {html.escape(info)}",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass


async def handle_dm_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_dm_authorized(update, context):
        return
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or not msg.text:
        return

    state = context.user_data.pop("awaiting", None)
    if not state:
        text, kb = await render_home_screen(user.id)
        await msg.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
        )
        return

    if state["type"] == "label":
        session_code = state["session_code"]
        ok, info, qid = await create_and_announce_queue(
            context.bot, user, session_code, msg.text
        )
        if qid:
            text, kb = await render_queue_panel(context.bot, user.id, user.username, qid)
            await msg.reply_text(
                f"{'✅' if ok else 'ℹ️'} {html.escape(info)}\n\n{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        else:
            await msg.reply_text(
                f"⚠️ {html.escape(info)}",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🏠 Home", callback_data="dm:home")]]
                ),
            )
        return

    if state["type"] == "addmod":
        if not OWNER_USER_ID or user.id != OWNER_USER_ID:
            return
        ok, info = await store.add_moderator(msg.text, added_by=user.id)
        text, kb = await render_admin_panel()
        await msg.reply_text(
            f"{'✅' if ok else '⚠️'} {html.escape(info)}\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return


# ----------------------------------------------------------------------
# Periodic Auto-Archive Job & Startup Lifecycle
# ----------------------------------------------------------------------
_archive_task: asyncio.Task[None] | None = None


async def auto_archive_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(180)
        cutoff = (now_almaty() - timedelta(minutes=AUTO_ARCHIVE_GRACE_MINUTES)).isoformat()
        try:
            expired = await store.list_expired_active_queues(cutoff)
            for q in expired:
                qid = int(q["id"])
                async with queue_locks[qid]:
                    await store.archive_queue(qid)
                    await refresh_group_card(bot, qid)
                logger.info("Auto-archived finished queue #%s (%s)", qid, q["title"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Auto-archive check error: %s", exc)


async def post_init(app: Application) -> None:
    # Seed random night unlock times for all Trimester 2 dates (ON CONFLICT DO NOTHING)
    await store.ensure_day_unlocks(generate_term_night_unlocks())

    # Disable ALL slash-command menus in group chats (silent announcer!)
    await app.bot.delete_my_commands()
    await app.bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())

    private_commands = [
        BotCommand("start", "Open dashboard & your queues"),
        BotCommand("new", "Create a defense queue"),
        BotCommand("queues", "Browse active queues"),
        BotCommand("help", "How the 4-day queue works"),
    ]
    await app.bot.set_my_commands(
        private_commands, scope=BotCommandScopeAllPrivateChats()
    )
    await app.bot.set_my_short_description(
        "IT-2406 Defense Queue Bot (open in DM to create or manage queues)"
    )
    await app.bot.set_my_description(
        "IT-2406 Defense Queue Bot.\n"
        "• Classes unlock silently up to 4 days ahead (random overnight window)\n"
        "• Create & manage queues here in DM; clean announcements post to ОЧЕРЕДЬ НА ДЕФЕНС\n"
        "• Instant 1-tap Join, Swap, Move Down, and Turn Alerts"
    )

    global _archive_task
    _archive_task = asyncio.create_task(auto_archive_loop(app.bot))

    me = await app.bot.get_me()
    logger.info("Started @%s (id=%s) | owner=%s", me.username, me.id, OWNER_USER_ID)


async def post_shutdown(app: Application) -> None:
    global _archive_task
    if _archive_task and not _archive_task.done():
        _archive_task.cancel()
        try:
            await _archive_task
        except asyncio.CancelledError:
            pass
    await store.close()


def build_app() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not configured in .env")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Sole group command: silent /bind restricted strictly to OWNER_USER_ID
    app.add_handler(CommandHandler("bind", cmd_bind))

    # DM-only commands (silently ignored in groups)
    app.add_handler(CommandHandler("start", cmd_start, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("new", cmd_dm_new, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("queues", cmd_dm_queues, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("help", cmd_dm_help, filters=filters.ChatType.PRIVATE))
    app.add_handler(CommandHandler("myid", cmd_myid, filters=filters.ChatType.PRIVATE))

    # Callbacks
    app.add_handler(CallbackQueryHandler(cb_group_join, pattern=r"^g:join:\d+$"))
    app.add_handler(CallbackQueryHandler(cb_dm, pattern=r"^dm:"))
    app.add_handler(CallbackQueryHandler(cb_swap_response, pattern=r"^swap:(yes|no):\d+:\d+$"))

    # DM text input (queue label / moderator @username)
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            handle_dm_text,
        )
    )
    return app


def main() -> None:
    app = build_app()
    app.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
