"""Telegram Bot for monitoring toy availability at Jongno Childcare Toy Library.

Features:
- Add / remove toys to monitor by unique ID (e.g. JR02269).
- Instant verification and feedback of toy name, category, and current status upon addition.
- Configurable check interval (per chat or global via env).
- Immediate alert when a toy changes to '대여가능' (rentable).
- Supports both / command and ! command styles.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import html
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import time

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from crawler import (
    BRANCH_LIST,
    PAGE_SIZE,
    ChildroomDay,
    LibraryError,
    LibraryUnavailable,
    MyLoan,
    ToyInfo,
    ToySearchResult,
    fetch_toy_image,
    get_childroom_day,
    get_childroom_nearest_open,
    get_my_loans,
    get_toy_info,
    search_branch_page,
    search_toys,
    search_toys_page,
)
from storage import BorrowedToy, ToyStore

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("toy_bot")

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "toys.db"
DB_PATH = Path(os.environ.get("TOY_DB_PATH", str(DEFAULT_DB_PATH)))
STORE = ToyStore(DB_PATH)

DEFAULT_INTERVAL_MINUTES = int(os.environ.get("CHECK_INTERVAL_MINUTES", "120"))
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 1440

# Return-date reminders: run once a day after this hour (server local time, KST).
DUE_NOTIFY_HOUR = int(os.environ.get("DUE_NOTIFY_HOUR", "9"))
DUE_CHECK_INTERVAL_SECONDS = 300
DUE_REMINDER_STAGES = {7: "d7", 3: "d3", 1: "d1", 0: "d0"}
WEEKDAYS_KO = "월화수목금토일"

# Site account sync (마이페이지 → 대여관리). Disabled until both are provided.
LIBRARY_ID = os.environ.get("LIBRARY_ID", "").strip()
LIBRARY_PW = os.environ.get("LIBRARY_PW", "").strip()
# group: only group chats (chat_id < 0), all: every chat, off: disabled.
LIBRARY_SYNC_SCOPE = os.environ.get("LIBRARY_SYNC_SCOPE", "group").strip().lower()
LIBRARY_SYNC_CHAT_IDS: set[int] = set()
for _raw_chat_id in os.environ.get("LIBRARY_SYNC_CHAT_IDS", "").split(","):
    try:
        LIBRARY_SYNC_CHAT_IDS.add(int(_raw_chat_id.strip()))
    except ValueError:
        continue


# Branch aliases accepted by /지점 and the one-off @branch search syntax.
BRANCH_ALIASES: dict[str, str | None] = {
    "명륜": "명륜점",
    "명륜점": "명륜점",
    "명륜동": "명륜점",
    "창신": "창신점",
    "창신점": "창신점",
    "창신동": "창신점",
    "옥인": "옥인점",
    "옥인점": "옥인점",
    "옥인동": "옥인점",
    "전체": None,
    "전체지점": None,
    "모두": None,
    "all": None,
}

RESERVATION_URL = "https://www.jnccic.or.kr/main/main.php?categoryid=04&menuid=01&groupid=02"
CHILDROOM_RESERVATION_URL = (
    "https://www.jnccic.or.kr/main/main.php?categoryid=04&menuid=02&groupid=01&partid=02"
)

# Bot username is required to build t.me deep links. It is auto-detected in
# post_init(); BOT_USERNAME can also be supplied through the environment.
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").strip().lstrip("@")

# Token used for detail links that must outlive a search session (borrowed list,
# borrow-search candidates). ``pub`` can never collide with secrets.token_hex().
PUBLIC_DETAIL_TOKEN = "pub"


def _set_bot_username(username: str | None) -> None:
    """Store the bot username used for detail deep links."""
    global BOT_USERNAME
    cleaned = (username or "").strip().lstrip("@")
    if cleaned:
        BOT_USERNAME = cleaned


MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [
            KeyboardButton("!상태"),
            KeyboardButton("!주기"),
            KeyboardButton("!삭제"),
            KeyboardButton("!도움말"),
        ],
        [
            KeyboardButton("!빌림"),
            KeyboardButton("!빌린목록"),
            KeyboardButton("!지점"),
            KeyboardButton("!육아방"),
        ],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


def _format_interval(minutes: int) -> str:
    """Format minutes into human-friendly string (e.g. 2시간, 1시간 30분, 10분)."""
    if minutes >= 60 and minutes % 60 == 0:
        return f"{minutes // 60}시간"
    elif minutes >= 60:
        return f"{minutes // 60}시간 {minutes % 60}분"
    return f"{minutes}분"


def _parse_branch_name(token: str) -> tuple[bool, str | None]:
    """Parse a branch alias. Returns ``(recognized, branch)``.

    ``branch`` is None for the "all branches" aliases.
    """
    key = (token or "").strip().lstrip("@").lower()
    if key in BRANCH_ALIASES:
        return True, BRANCH_ALIASES[key]
    return False, None


def _extract_branch_filter(
    args: list[str], allow_bare_leading: bool = False
) -> tuple[list[str], str | None, bool]:
    """Strip recognized branch tokens from command arguments.

    ``@명륜``/``@전체`` work anywhere. A bare branch name is only treated as a
    filter when it is the first token and ``allow_bare_leading`` is true, so a
    toy name that happens to contain a branch word is not misread.

    Returns ``(remaining_args, branch, explicit)`` where ``branch`` is None for
    "all branches" and ``explicit`` tells whether the user asked for an override.
    """
    remaining: list[str] = []
    branch: str | None = None
    explicit = False
    for index, token in enumerate(args):
        is_at = token.strip().startswith("@")
        if is_at or (allow_bare_leading and index == 0):
            recognized, value = _parse_branch_name(token)
            if recognized:
                branch = value
                explicit = True
                continue
        remaining.append(token)
    return remaining, branch, explicit


def _branches_for(branch: str | None) -> list[tuple[str, str]] | None:
    """Return crawler branch pairs for a filter, or None for all branches."""
    if not branch:
        return None
    return [(query, label) for query, label in BRANCH_LIST if label == branch]


def _branch_label(branch: str | None) -> str:
    return branch or "전체 지점"


async def _effective_branch(chat_id: int, explicit: bool, branch: str | None) -> str | None:
    """Resolve the branch filter: explicit command value, else chat default."""
    if explicit:
        return branch
    return await STORE.get_default_branch(chat_id)


def _parse_due_date(text: str, today: date | None = None) -> date | None:
    """Parse a due date. Supports YYYY-MM-DD, YYYY.MM.DD, YYYY/MM/DD and MM-DD."""
    value = (text or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue

    base = today or date.today()
    for fmt in ("%m-%d", "%m/%d"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        try:
            candidate = date(base.year, parsed.month, parsed.day)
        except ValueError:
            return None
        if candidate < base:
            try:
                candidate = date(base.year + 1, parsed.month, parsed.day)
            except ValueError:
                return None
        return candidate
    return None


def _due_stage(days_left: int) -> str | None:
    """Return the reminder stage for a number of days until the due date."""
    if days_left < 0:
        return "overdue"
    return DUE_REMINDER_STAGES.get(days_left)


def _format_due_date(value: date) -> str:
    return f"{value.isoformat()} ({WEEKDAYS_KO[value.weekday()]})"


def _days_left_text(due: date, today: date) -> str:
    days = (due - today).days
    if days > 0:
        return f"D-{days}"
    if days == 0:
        return "D-day"
    return f"D+{-days}"


# Telegram caps a message at 4096 characters; keep a margin for the footer.
BORROWED_MESSAGE_LIMIT = 3800
BORROWED_LIST_FOOTER = (
    "\n\n💡 <b>📄 상세</b>를 누르면 사진·정보가 봇 1:1 채팅으로 도착합니다.\n"
    "🔁 <code>/반납 고유번호</code> 코드를 눌러 복사한 뒤 그대로 보내면 반납 완료 처리됩니다."
)
BORROWED_LIST_FOOTER_PLAIN = (
    "\n\n🔁 <code>/반납 고유번호</code> 코드를 눌러 복사한 뒤 그대로 보내면 반납 완료 처리됩니다."
)


def _borrowed_footer() -> str:
    return BORROWED_LIST_FOOTER if BOT_USERNAME else BORROWED_LIST_FOOTER_PLAIN


def _format_borrowed_item(index: int, toy: BorrowedToy, today: date) -> str:
    branch = f" · 🏠 <b>{html.escape(toy.branch)}</b>" if toy.branch else ""
    detail_url = _detail_url(PUBLIC_DETAIL_TOKEN, toy.toy_id)
    detail_tag = (
        f' · <a href="{html.escape(detail_url)}">📄 상세</a>' if detail_url else ""
    )
    lines = [
        f"{index}. <b>{html.escape(toy.name)}</b> (<code>{html.escape(toy.toy_id)}</code>){branch}{detail_tag}"
    ]
    if toy.due_date:
        try:
            due = date.fromisoformat(toy.due_date)
        except ValueError:
            lines.append(f"   📅 반납일: {html.escape(toy.due_date)}")
        else:
            manual = " · 직접 지정" if toy.due_manual else ""
            lines.append(
                f"   📅 반납일: {_format_due_date(due)} · <b>{_days_left_text(due, today)}</b>{manual}"
            )
    else:
        lines.append("   📅 반납일: 미정")
    lines.append(f"   🔁 <code>/반납 {html.escape(toy.toy_id)}</code>")
    return "\n".join(lines)


def _borrowed_list_pages(toys: list[BorrowedToy], today: date) -> list[str]:
    """Split the borrowed list into messages that stay under Telegram's cap."""
    footer = _borrowed_footer()
    blocks = [
        _format_borrowed_item(index, toy, today)
        for index, toy in enumerate(toys, start=1)
    ]
    chunks: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if current and len(candidate) + len(footer) + 80 > BORROWED_MESSAGE_LIMIT:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)

    pages: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        if len(chunks) == 1:
            header = f"📚 <b>빌린 장난감</b> ({len(toys)}개)"
        else:
            header = (
                f"📚 <b>빌린 장난감</b> ({len(toys)}개 · {index}/{len(chunks)})"
            )
        text = f"{header}\n\n{chunk}"
        if index == len(chunks):
            text += footer
        pages.append(text)
    return pages


# Generic "확인 중..." notice handling: replace it in place with the result.
MESSAGE_CHUNK_LIMIT = 3900


def _split_message(text: str, limit: int = MESSAGE_CHUNK_LIMIT) -> list[str]:
    """Split a message into Telegram-sized chunks without cutting HTML tags."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
        # A single line longer than the cap has to be cut hard.
        while len(current) > limit:
            chunks.append(current[:limit])
            current = current[limit:]
    if current:
        chunks.append(current)
    return chunks or [""]


async def _finish_progress(
    notice,
    msg,
    text: str,
    *,
    reply_markup=None,
    keyboard_last: bool = False,
) -> None:
    """Replace a "확인 중..." notice with the finished result.

    Long results are split so every message fits Telegram's limit. When editing
    is impossible (e.g. the notice is too old) the result is sent as a new
    message instead, so the progress notice never stays stale.
    """
    chunks = _split_message(text)
    last_index = len(chunks) - 1
    if len(chunks) == 1:
        first_markup = reply_markup
        rest_markup = None
    else:
        first_markup = None if keyboard_last else reply_markup
        rest_markup = reply_markup if keyboard_last else None

    if notice is None:
        await msg.reply_text(
            chunks[0],
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=first_markup,
        )
    else:
        try:
            await notice.edit_text(
                chunks[0],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=first_markup,
            )
        except Exception as e:
            if "not modified" not in str(e).lower():
                logger.warning("Failed to edit progress message: %s", e)
                await msg.reply_text(
                    chunks[0],
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=first_markup,
                )

    for index, chunk in enumerate(chunks[1:], start=1):
        await msg.reply_text(
            chunk,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=rest_markup if index == last_index else None,
        )


def _format_due_reminder(toy: BorrowedToy, due: date, today: date) -> str:
    days_left = (due - today).days
    if days_left > 0:
        head = f"⏰ <b>반납까지 {days_left}일 남았습니다</b>"
    elif days_left == 0:
        head = "⏰ <b>오늘이 반납일입니다</b>"
    else:
        head = f"🚨 <b>반납일이 {-days_left}일 지났습니다</b>"

    lines = [
        head,
        "",
        f"📦 <b>{html.escape(toy.name)}</b> (<code>{html.escape(toy.toy_id)}</code>)",
    ]
    if toy.branch:
        lines.append(f"🏠 <b>{html.escape(toy.branch)}</b>")
    lines.append(
        f"📅 반납예정일: <b>{_format_due_date(due)}</b> · <b>{_days_left_text(due, today)}</b>"
    )
    lines.append("")
    if days_left < 0:
        lines.append("가능한 빨리 반납해주세요. 반납하셨다면 <code>/반납 &lt;고유번호&gt;</code>로 정리해주세요.")
    else:
        lines.append("잊지 말고 반납해주세요. 반납하셨다면 <code>/반납 &lt;고유번호&gt;</code>로 정리해주세요.")
    return "\n".join(lines)


def _format_borrow_caption(
    info: ToyInfo,
    due: date | None,
    today: date,
    overridden: bool,
    note: str | None = None,
) -> str:
    lines = ["✅ <b>빌린 장난감으로 등록했습니다</b>", ""]
    lines.append(
        f"📦 <b>{html.escape(info.name)}</b> (<code>{html.escape(info.toy_id)}</code>)"
    )
    if info.branch:
        lines.append(f"🏠 <b>{html.escape(info.branch)}</b>")
    if note:
        lines.append(f"ℹ️ {html.escape(note)}")
    if due:
        source = "직접 지정" if overridden else "사이트 조회"
        lines.append(
            f"📅 반납예정일: <b>{_format_due_date(due)}</b> · <b>{_days_left_text(due, today)}</b> ({source})"
        )
    else:
        lines.append("📅 반납예정일: 미정 (사이트에 정보 없음)")
        lines.append("💡 <code>/빌림 &lt;고유번호&gt; YYYY-MM-DD</code>로 직접 지정할 수 있습니다.")
    lines.append("")
    lines.append("🔔 D-7, D-3, D-1, D-day, 연체 다음날에 알림을 드립니다.")
    lines.append("💡 반납 완료: <code>/반납 &lt;고유번호&gt;</code>")
    return "\n".join(lines)


def _format_toy_details(info: ToyInfo, interval_minutes: int) -> str:
    """Format toy information into a clear, readable message."""
    status_emoji = "🟢" if info.is_available else "🔴"
    lines = [
        "📦 <b>물품 정보</b>",
        f"• <b>물품명</b>: {html.escape(info.name)}",
        f"• <b>고유번호</b>: <code>{html.escape(info.toy_id)}</code>",
    ]
    if info.branch:
        lines.append(f"• <b>지점</b>: 🏠 <b>{html.escape(info.branch)}</b>")
    if info.category:
        lines.append(f"• <b>분류</b>: {html.escape(info.category)}")
    if info.age_group:
        lines.append(f"• <b>연령</b>: {html.escape(info.age_group)}")
    if info.pickup_method:
        lines.append(f"• <b>수령방법</b>: {html.escape(info.pickup_method)}")
    lines.append(f"• <b>현재상태</b>: {status_emoji} <b>{html.escape(info.status_text)}</b>")
    lines.append(f"• <b>감시주기</b>: {_format_interval(interval_minutes)}마다 확인")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Search sessions (pagination) and detail cache
# ---------------------------------------------------------------------------

SEARCH_PAGE_SIZE = PAGE_SIZE
SEARCH_SESSION_TTL_SECONDS = 600
MAX_SEARCH_SESSIONS_PER_CHAT = 20
DETAIL_CACHE_TTL_SECONDS = 1800
MAX_DETAIL_CACHE = 50
MAX_CACHED_IMAGE_BYTES = 1024 * 1024

# Plain-text messages in 1:1 chats are treated as searches, with a short
# per-chat cooldown so repeated typing does not hammer all three branches.
AUTO_SEARCH_COOLDOWN_SECONDS = 3.0
AUTO_SEARCH_MIN_LENGTH = 2
TOY_ID_PATTERN = re.compile(r"^[A-Za-z]{2,4}\d{3,8}$")
LAST_AUTO_SEARCH: dict[int, float] = {}


@dataclass
class SearchSession:
    """In-memory state for one /검색 result list."""

    token: str
    chat_id: int
    query: str
    created_at: float
    branch_filter: str | None = None
    default_branch: str | None = None
    results: list[ToySearchResult] = field(default_factory=list)
    branch_next: dict[str, int] = field(default_factory=dict)
    branch_total: dict[str, int] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


SEARCH_SESSIONS: dict[str, SearchSession] = {}
DETAIL_CACHE: dict[str, tuple[float, ToyInfo, bytes | None]] = {}


def _purge_search_sessions() -> None:
    now = time.monotonic()
    for token, session in list(SEARCH_SESSIONS.items()):
        if now - session.created_at > SEARCH_SESSION_TTL_SECONDS:
            SEARCH_SESSIONS.pop(token, None)


def _register_search_session(session: SearchSession) -> None:
    _purge_search_sessions()
    SEARCH_SESSIONS[session.token] = session

    same_chat = [t for t, s in SEARCH_SESSIONS.items() if s.chat_id == session.chat_id]
    if len(same_chat) > MAX_SEARCH_SESSIONS_PER_CHAT:
        same_chat.sort(key=lambda t: SEARCH_SESSIONS[t].created_at)
        for token in same_chat[: len(same_chat) - MAX_SEARCH_SESSIONS_PER_CHAT]:
            SEARCH_SESSIONS.pop(token, None)


def _interleave(pages: list) -> list[ToySearchResult]:
    """Round-robin merge so a page is not filled with a single branch."""
    combined: list[ToySearchResult] = []
    longest = max((len(p.results) for p in pages), default=0)
    for index in range(longest):
        for page in pages:
            if index < len(page.results):
                combined.append(page.results[index])
    return combined


def _dedupe(results: list[ToySearchResult]) -> list[ToySearchResult]:
    seen: set[str] = set()
    unique: list[ToySearchResult] = []
    for result in results:
        if result.toy_id in seen:
            continue
        seen.add(result.toy_id)
        unique.append(result)
    return unique


def _session_branches(session: SearchSession) -> list[tuple[str, str]]:
    if not session.branch_filter:
        return list(BRANCH_LIST)
    return [(query, label) for query, label in BRANCH_LIST if label == session.branch_filter]


def _all_branch_pages_fetched(session: SearchSession) -> bool:
    return not any(_branch_has_more(session, label) for _, label in _session_branches(session))


def _total_results(session: SearchSession) -> int:
    # The site total counts duplicate rows that shift between pages, so once every
    # page is cached prefer the number of unique items we actually hold.
    if _all_branch_pages_fetched(session):
        return len(session.results)
    return sum(session.branch_total.values())


def _total_pages(session: SearchSession) -> int:
    total = _total_results(session)
    return max(1, (total + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)


def _branch_has_more(session: SearchSession, branch_label: str) -> bool:
    next_page = session.branch_next.get(branch_label, 1)
    return (next_page - 1) * PAGE_SIZE < session.branch_total.get(branch_label, 0)


async def _ensure_results(session: SearchSession, needed: int) -> None:
    """Fetch further site pages until ``needed`` results are cached."""
    selected = _session_branches(session)
    rounds = 0
    while len(session.results) < needed and rounds < 30:
        rounds += 1
        pending = [
            (branch_query, branch_label, session.branch_next.get(branch_label, 1))
            for branch_query, branch_label in selected
            if _branch_has_more(session, branch_label)
        ]
        if not pending:
            return

        fetched = await asyncio.gather(
            *[
                search_branch_page(branch_query, branch_label, session.query, page=page)
                for branch_query, branch_label, page in pending
            ]
        )

        order = {label: index for index, (_, label) in enumerate(selected)}
        fetched.sort(key=lambda p: order.get(p.branch, len(order)))
        block = _interleave(fetched)

        seen = {result.toy_id for result in session.results}
        added = 0
        for result in block:
            if result.toy_id in seen:
                continue
            seen.add(result.toy_id)
            session.results.append(result)
            added += 1

        for _, branch_label, page in pending:
            session.branch_next[branch_label] = page + 1

        if added == 0 and not any(
            _branch_has_more(session, label) for _, label in selected
        ):
            return


def _encode_deeplink_toy_id(toy_id: str) -> str:
    """Encode a toy id so the deep-link payload stays URL-safe."""
    return base64.urlsafe_b64encode(toy_id.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_deeplink_toy_id(encoded: str) -> str:
    padded = encoded + "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode(padded).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


def _detail_url(token: str, toy_id: str) -> str | None:
    """Build a t.me deep link that opens the toy detail in a 1:1 chat."""
    if not BOT_USERNAME:
        return None
    payload = f"d_{token}_{_encode_deeplink_toy_id(toy_id)}"
    return f"https://t.me/{BOT_USERNAME}?start={payload}"


def _render_search_page(session: SearchSession, page: int) -> str:
    total = _total_results(session)
    pages = _total_pages(session)
    start = (page - 1) * SEARCH_PAGE_SIZE
    chunk = session.results[start : start + SEARCH_PAGE_SIZE]

    branch_label = _branch_label(session.branch_filter)
    lines = [
        f"🔍 '<b>{html.escape(session.query)}</b>' · 🏠 <b>{html.escape(branch_label)}</b> 검색 결과 <b>{total}건</b>",
        f"📄 {page}/{pages} 페이지\n",
    ]
    if not chunk:
        lines.append("이 페이지에는 표시할 결과가 없습니다.")
    for index, result in enumerate(chunk, start=start + 1):
        status_emoji = "🟢" if result.is_available else "🔴"
        branch_tag = ""
        if session.branch_filter is None and result.branch:
            branch_tag = f" · 🏠 <b>{html.escape(result.branch)}</b>"
        detail_url = _detail_url(session.token, result.toy_id)
        detail_tag = f' · <a href="{html.escape(detail_url)}">📄 상세</a>' if detail_url else ""
        lines.append(
            f"{index}. <b>{html.escape(result.name)}</b> (<code>{html.escape(result.toy_id)}</code>){branch_tag}{detail_tag}\n"
            f"   상태: {status_emoji} {html.escape(result.status)} · 👉 <code>/추가 {html.escape(result.toy_id)}</code>"
        )

    lines.append("\n💡 물품명 옆 <b>📄 상세</b> 링크를 누르면 사진과 상세 정보를 볼 수 있습니다.")
    return "\n".join(lines)


def _search_keyboard(session: SearchSession, page: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton("◀ 이전", callback_data=f"sp:{session.token}:{page - 1}"))
    if page < _total_pages(session):
        nav.append(InlineKeyboardButton("다음 ▶", callback_data=f"sp:{session.token}:{page + 1}"))
    if nav:
        rows.append(nav)

    switch: list[InlineKeyboardButton] = []
    if session.branch_filter:
        switch.append(
            InlineKeyboardButton("🌐 전체 지점", callback_data=f"sb:{session.token}:all")
        )
        if session.default_branch and session.default_branch != session.branch_filter:
            switch.append(
                InlineKeyboardButton(
                    f"🏠 {session.default_branch}만",
                    callback_data=f"sb:{session.token}:default",
                )
            )
    elif session.default_branch:
        switch.append(
            InlineKeyboardButton(
                f"🏠 {session.default_branch}만",
                callback_data=f"sb:{session.token}:default",
            )
        )
    if switch:
        rows.append(switch)

    rows.append([InlineKeyboardButton("🔗 예약 페이지", url=RESERVATION_URL)])
    return InlineKeyboardMarkup(rows)


def _format_detail_caption(info: ToyInfo) -> str:
    status_emoji = "🟢" if info.is_available else "🔴"
    lines = [f"📦 <b>{html.escape(info.name)}</b> (<code>{html.escape(info.toy_id)}</code>)"]
    if info.branch:
        lines.append(f"🏠 <b>{html.escape(info.branch)}</b>")
    if info.category:
        lines.append(f"• 분류: {html.escape(info.category)}")
    if info.age_group:
        lines.append(f"• 연령: {html.escape(info.age_group)}")
    if info.pickup_method:
        lines.append(f"• 수령방법: {html.escape(info.pickup_method)}")
    if info.info:
        lines.append(f"• 정보: {html.escape(info.info)}")
    lines.append(f"• 현재상태: {status_emoji} <b>{html.escape(info.status_text)}</b>")

    # Telegram captions are limited to 1024 characters; drop whole lines only.
    caption = ""
    for line in lines:
        candidate = f"{caption}\n{line}" if caption else line
        if len(candidate) > 1000:
            break
        caption = candidate
    return caption or lines[0][:1000]


async def _get_toy_detail(toy_id: str) -> tuple[ToyInfo | None, bytes | None]:
    now = time.monotonic()
    cached = DETAIL_CACHE.get(toy_id)
    if cached and now - cached[0] < DETAIL_CACHE_TTL_SECONDS:
        return cached[1], cached[2]

    info = await get_toy_info(toy_id)
    image: bytes | None = None
    if info and info.image_url:
        image = await fetch_toy_image(info.image_url)

    if info:
        # Keep memory bounded on the NAS: only cache reasonably small images.
        cached_image = image if image and len(image) <= MAX_CACHED_IMAGE_BYTES else None
        DETAIL_CACHE[toy_id] = (now, info, cached_image)
        if len(DETAIL_CACHE) > MAX_DETAIL_CACHE:
            oldest = min(DETAIL_CACHE.items(), key=lambda item: item[1][0])[0]
            DETAIL_CACHE.pop(oldest, None)
    return info, image


async def _send_toy_detail(message, toy_id: str) -> bool:
    """Send a toy's photo and details to the given message's chat."""
    info, image = await _get_toy_detail(toy_id)
    if not info:
        await message.reply_text(
            "❌ 물품 상세 정보를 불러오지 못했습니다. 잠시 후 다시 시도해주세요."
        )
        return False

    caption = _format_detail_caption(info)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔗 예약 페이지", url=RESERVATION_URL)]]
    )

    if image:
        try:
            await message.reply_photo(
                photo=image,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
            return True
        except Exception as e:
            logger.warning("Failed to send photo for %s: %s", toy_id, e)

    await message.reply_text(
        caption,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=keyboard,
    )
    return True


async def _handle_detail_deeplink(update: Update, payload: str) -> bool:
    """Handle a /start d_<token>_<toy_id> deep link from a search result."""
    parts = payload.split("_", 2)
    if len(parts) != 3 or parts[0] != "d":
        return False

    _, token, encoded_toy_id = parts
    msg = update.effective_message
    if not msg:
        return False

    # Search-result links are tied to a short-lived session; public links
    # (borrowed list, borrow-search candidates) must keep working, so they skip
    # the session check.
    if token != PUBLIC_DETAIL_TOKEN:
        _purge_search_sessions()
        if token not in SEARCH_SESSIONS:
            await msg.reply_text(
                "⌛ 검색 결과가 만료되었습니다. <code>/검색 &lt;물품명&gt;</code>을 다시 실행해주세요.",
                parse_mode=ParseMode.HTML,
            )
            return True

    toy_id = _decode_deeplink_toy_id(encoded_toy_id).strip().upper()
    if not toy_id:
        await msg.reply_text(
            "❌ 잘못된 상세보기 링크입니다. <code>/검색</code>을 다시 실행해주세요.",
            parse_mode=ParseMode.HTML,
        )
        return True

    await _send_toy_detail(msg, toy_id)
    return True


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return

    payload = (context.args[0] if context.args else "").strip()
    if payload.startswith("d_") and await _handle_detail_deeplink(update, payload):
        return

    text = (
        "👋 <b>종로구 장난감도서관 대여 감시 봇</b>입니다.\n\n"
        "원하는 장난감의 물품명이나 고유번호를 등록하면 <b>대여가능</b>으로 변경되는 즉시 알림을 드립니다!\n\n"
        "<b>📌 명령어 안내</b>\n"
        "• <code>/추가 &lt;물품명 또는 고유번호&gt;</code> : 감시할 장난감 추가 (예: <code>/추가 아가보행기1</code> 또는 <code>/추가 JR02269</code>)\n"
        "• <code>/검색 [지점] &lt;물품명&gt;</code> : 장난감 검색 (예: <code>/검색 보행기</code>, <code>/검색 명륜 보행기</code>)\n"
        "• <code>/지점 [명륜|창신|옥인|전체]</code> : 이 채팅방의 기본 지점 설정 (예: <code>/지점 명륜</code>)\n"
        "• <code>/육아방 [날짜]</code> : 하늘열린육아방 회차별 예약 현황 (예: <code>/육아방</code>, <code>/육아방 12-10</code>)\n"
        "• <code>/목록</code> : 현재 감시 중인 장난감 목록 조회\n"
        "• <code>/상태</code> : 등록된 장난감 실시간 상태 즉시 확인\n"
        "• <code>/주기 &lt;분&gt;</code> : 감시 주기 변경 (예: <code>/주기 120</code>, 기본 2시간)\n"
        "• <code>/삭제 &lt;고유번호&gt;</code> : 감시 목록에서 삭제 (예: <code>/삭제 JR02269</code>)\n"
        "• <code>/빌림 &lt;물품명 또는 고유번호&gt; [반납일]</code> : 빌린 장난감 등록 (예: <code>/빌림 JR02269</code>, <code>/빌림 JR02269 2026-09-29</code>)\n"
        "• <code>/빌린목록</code> : 빌린 장난감과 반납일 조회\n"
        "• <code>/반납 &lt;고유번호&gt;</code> : 반납 완료 처리 (예: <code>/반납 JR02269</code>)\n"
        "• <code>/도움말</code> : 사용법 다시 보기\n\n"
        "💡 <i>명령어는 <code>!추가</code>, <code>!검색</code>, <code>!목록</code> 형태로도 사용 가능합니다.</i>\n"
        "🏠 <i>기본 지점이 있어도 그때만 전체에서 찾으려면 <code>@전체</code>를 붙이세요. (예: <code>/검색 보행기 @전체</code>)</i>\n"
        "🔔 <i>빌린 장난감은 D-7, D-3, D-1, D-day, 연체 다음날에 알림을 보내드립니다.</i>\n"
        "💬 <i>1:1 채팅에서는 명령어 없이 물품명만 입력해도 검색됩니다.</i>"
    )
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=MAIN_KEYBOARD)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def _lookup_toy_candidates(
    query: str, branch_filter: str | None
) -> tuple[str | None, list[ToySearchResult], bool]:
    """Search a toy by name, preferring ``branch_filter`` then all branches.

    Returns ``(target_toy_id, candidates, used_fallback)``. ``target_toy_id`` is
    None when the user needs to choose from multiple candidates.
    """
    results = await search_toys(query, branches=_branches_for(branch_filter))
    used_fallback = False
    if not results and branch_filter:
        results = await search_toys(query)
        used_fallback = True
    if not results:
        return None, [], used_fallback

    norm_query = query.replace(" ", "").lower()
    exact_matches = [
        result
        for result in results
        if result.name.replace(" ", "").lower() == norm_query
    ]
    if len(results) == 1:
        return results[0].toy_id, results, used_fallback
    if len(exact_matches) == 1:
        return exact_matches[0].toy_id, results, used_fallback
    return None, results, used_fallback


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = _extract_command_args(update, context)
    args, branch_override, explicit = _extract_branch_filter(
        args, allow_bare_leading=False
    )
    if not args:
        await msg.reply_text(
            "사용법: <code>/추가 &lt;물품명 또는 고유번호&gt;</code>\n"
            "예시 1: <code>/추가 JR02269</code> (고유번호)\n"
            "예시 2: <code>/추가 아가보행기1</code> (물품명)\n"
            "전체 지점에서 찾으려면 <code>/추가 아가보행기1 @전체</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    query = " ".join(args).strip()
    default_branch = await STORE.get_default_branch(chat.id)
    branch_filter = branch_override if explicit else default_branch

    notice = await msg.reply_text(
        f"🔍 '<code>{html.escape(query)}</code>' 정보를 확인 중입니다...",
        parse_mode=ParseMode.HTML,
    )

    # 1. Check if direct toy ID lookup works (e.g. JR02269)
    try:
        info = await get_toy_info(query)
    except Exception as e:
        logger.error("Toy lookup failed for %s: %s", query, e)
        await _finish_progress(
            notice, msg, "❌ 조회 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
        )
        return
    used_fallback = False

    # 2. If not found by direct ID, search by toy name
    if not info:
        try:
            target_id, results, used_fallback = await _lookup_toy_candidates(
                query, branch_filter
            )
        except Exception as e:
            logger.error("Toy search failed for %s: %s", query, e)
            await _finish_progress(
                notice, msg, "❌ 조회 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
            )
            return
        if not results:
            branch_note = (
                f" (<b>{html.escape(branch_filter)}</b> 우선 검색)"
                if branch_filter
                else ""
            )
            await _finish_progress(
                notice,
                msg,
                f"❌ '<b>{html.escape(query)}</b>'{branch_note}에 해당하는 물품 또는 고유번호를 찾을 수 없습니다.\n"
                "물품명이나 고유번호(예: <code>JR02269</code>)를 다시 확인해주세요.",
            )
            return

        if not target_id:
            # Multiple results found - list them so user can pick
            lines = [
                f"🔍 '<b>{html.escape(query)}</b>' 검색 결과 <b>{len(results)}건</b>이 발견되었습니다."
            ]
            if used_fallback and branch_filter:
                lines.append(
                    f"ℹ️ <b>{html.escape(branch_filter)}</b>에는 없어 전체 지점에서 찾았습니다."
                )
            lines.append("아래 목록에서 등록을 원하는 물품의 명령어를 눌러주세요:\n")
            for i, r in enumerate(results[:10], start=1):
                status_emoji = "🟢" if r.is_available else "🔴"
                branch_tag = f" | 🏠 <b>{html.escape(r.branch)}</b>" if r.branch else ""
                lines.append(
                    f"{i}. <b>{html.escape(r.name)}</b> (<code>{html.escape(r.toy_id)}</code>){branch_tag}\n"
                    f"   상태: {status_emoji} {html.escape(r.status)}\n"
                    f"   👉 <code>/추가 {html.escape(r.toy_id)}</code>\n"
                )
            if len(results) > 10:
                lines.append(
                    f"<i>(총 {len(results)}건 중 상위 10건 표시. 더 정확한 물품명을 입력하시면 바로 등록됩니다)</i>\n"
                )
            lines.append(f"🔗 <a href='{RESERVATION_URL}'>장난감도서관 예약 페이지</a>")
            await _finish_progress(notice, msg, "\n".join(lines))
            return

        try:
            info = await get_toy_info(target_id)
        except Exception as e:
            logger.error("Toy detail lookup failed for %s: %s", target_id, e)
            info = None
        if not info:
            await _finish_progress(
                notice, msg, "❌ 물품 상세 정보를 불러오지 못했습니다. 잠시 후 다시 시도해주세요."
            )
            return

    interval = await STORE.get_interval(chat.id, DEFAULT_INTERVAL_MINUTES)
    await STORE.add_toy(
        chat_id=chat.id,
        toy_id=info.toy_id,
        name=info.name,
        branch=info.branch or "",
        last_status=info.status_text,
        is_available=info.is_available,
    )

    detail_text = _format_toy_details(info, interval)
    reply_msg = (
        f"✅ <b>감시 목록에 정상적으로 등록되었습니다!</b>\n\n"
        f"{detail_text}\n\n"
    )
    if used_fallback and branch_filter:
        reply_msg = (
            f"ℹ️ <b>{html.escape(branch_filter)}</b>에는 없어 전체 지점에서 찾았습니다.\n\n"
            + reply_msg
        )
    if info.is_available:
        reply_msg += (
            f"🎉 <b>현재 바로 대여 가능합니다!</b>\n"
            f"🔗 <a href='{RESERVATION_URL}'>예약 페이지 바로가기</a>"
        )
    else:
        reply_msg += "🔔 대여가능으로 변경되는 즉시 이 채팅방으로 알림을 보내드립니다."

    await _finish_progress(notice, msg, reply_msg)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Search toys by keyword and show a paginated result list."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = _extract_command_args(update, context)
    args, branch_override, explicit = _extract_branch_filter(
        args, allow_bare_leading=True
    )
    query = " ".join(args).strip()
    if not query:
        await msg.reply_text(
            "사용법: <code>/검색 [지점] &lt;물품명&gt;</code>\n"
            "예시: <code>/검색 보행기</code>, <code>/검색 명륜 보행기</code>\n"
            "전체 지점에서 찾으려면 <code>/검색 보행기 @전체</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    default_branch = await STORE.get_default_branch(chat.id)
    branch_filter = branch_override if explicit else default_branch
    await _run_search(msg, chat, query, branch_filter, default_branch)


async def _run_search(
    msg,
    chat,
    query: str,
    branch_filter: str | None = None,
    default_branch: str | None = None,
) -> None:
    """Fetch and render the first page of a search for the given chat."""
    branch_label = _branch_label(branch_filter)
    notice = await msg.reply_text(
        f"🔍 '<b>{html.escape(query)}</b>' · 🏠 <b>{html.escape(branch_label)}</b> 장난감을 검색 중입니다...",
        parse_mode=ParseMode.HTML,
    )

    try:
        pages = await search_toys_page(query, branches=_branches_for(branch_filter))
    except Exception as e:
        logger.error("Search failed for %r: %s", query, e)
        await _finish_progress(
            notice, msg, "❌ 검색 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
        )
        return
    total = sum(page.total for page in pages)
    session = SearchSession(
        token=secrets.token_hex(4),
        chat_id=chat.id,
        query=query,
        created_at=time.monotonic(),
        branch_filter=branch_filter,
        default_branch=default_branch,
    )
    for page in pages:
        session.branch_total[page.branch] = page.total
        session.branch_next[page.branch] = 2
    session.results = _dedupe(_interleave(pages))

    if total == 0 and not session.results:
        hint = ""
        if branch_filter:
            hint = (
                f"\n💡 <code>/검색 {html.escape(query)} @전체</code>로 "
                "전체 지점에서 다시 검색해보세요."
            )
        await _finish_progress(
            notice,
            msg,
            f"❌ '<b>{html.escape(query)}</b>' · 🏠 <b>{html.escape(branch_label)}</b> 검색 결과가 없습니다.\n"
            f"다른 단어로 다시 검색해보세요.{hint}",
        )
        return

    await _ensure_results(session, SEARCH_PAGE_SIZE)
    _register_search_session(session)

    await _finish_progress(
        notice,
        msg,
        _render_search_page(session, 1),
        reply_markup=_search_keyboard(session, 1),
    )


async def handle_plain_text_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Treat plain text in a 1:1 chat as a toy search."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type != ChatType.PRIVATE:
        return

    text = (msg.text or "").strip()
    if len(text) < AUTO_SEARCH_MIN_LENGTH or text[0] in "/!":
        return

    args, branch_override, explicit = _extract_branch_filter(
        text.split(), allow_bare_leading=True
    )
    query = " ".join(args).strip()
    if not query:
        return

    now = time.monotonic()
    if now - LAST_AUTO_SEARCH.get(chat.id, 0.0) < AUTO_SEARCH_COOLDOWN_SECONDS:
        return
    LAST_AUTO_SEARCH[chat.id] = now
    if len(LAST_AUTO_SEARCH) > 500:
        cutoff = now - 3600
        for chat_id, seen in list(LAST_AUTO_SEARCH.items()):
            if seen < cutoff:
                LAST_AUTO_SEARCH.pop(chat_id, None)

    # A bare toy ID (e.g. JR02269) opens the detail card directly.
    if TOY_ID_PATTERN.match(query):
        toy_id = query.upper()
        info, _ = await _get_toy_detail(toy_id)
        if info:
            await _send_toy_detail(msg, toy_id)
            return

    default_branch = await STORE.get_default_branch(chat.id)
    branch_filter = branch_override if explicit else default_branch
    await _run_search(msg, chat, query, branch_filter, default_branch)


async def handle_search_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Move to another page of a /검색 result list."""
    query = update.callback_query
    if not query or not query.message:
        return

    data = query.data or ""
    try:
        _, token, page_text = data.split(":", 2)
        page = int(page_text)
    except ValueError:
        await query.answer()
        return

    _purge_search_sessions()
    session = SEARCH_SESSIONS.get(token)
    if not session or session.chat_id != query.message.chat_id:
        await query.answer(
            "검색 결과가 만료되었습니다. /검색을 다시 실행해주세요.",
            show_alert=True,
        )
        return

    await query.answer()

    async with session.lock:
        page = max(1, min(page, 1000))
        await _ensure_results(session, page * SEARCH_PAGE_SIZE)
        pages = _total_pages(session)
        page = max(1, min(page, pages))
        try:
            await query.edit_message_text(
                _render_search_page(session, page),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=_search_keyboard(session, page),
            )
        except Exception as e:
            # Tapping the same page twice raises "Message is not modified".
            if "not modified" not in str(e).lower():
                logger.warning("Failed to edit search page: %s", e)


async def handle_search_branch_switch(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Switch a search result list between all branches and the default branch."""
    query = update.callback_query
    if not query or not query.message:
        return

    data = query.data or ""
    try:
        _, token, target = data.split(":", 2)
    except ValueError:
        await query.answer()
        return

    _purge_search_sessions()
    session = SEARCH_SESSIONS.get(token)
    if not session or session.chat_id != query.message.chat_id:
        await query.answer(
            "검색 결과가 만료되었습니다. /검색을 다시 실행해주세요.",
            show_alert=True,
        )
        return

    async with session.lock:
        session.default_branch = await STORE.get_default_branch(session.chat_id)
        new_filter = None if target == "all" else session.default_branch
        if new_filter == session.branch_filter:
            await query.answer("이미 이 지점으로 보고 있습니다.")
            return

        await query.answer("검색 중...")
        session.branch_filter = new_filter
        session.results = []
        session.branch_next = {}
        session.branch_total = {}

        pages = await search_toys_page(
            session.query, branches=_branches_for(new_filter)
        )
        for page in pages:
            session.branch_total[page.branch] = page.total
            session.branch_next[page.branch] = 2
        session.results = _dedupe(_interleave(pages))
        await _ensure_results(session, SEARCH_PAGE_SIZE)

        try:
            await query.edit_message_text(
                _render_search_page(session, 1),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=_search_keyboard(session, 1),
            )
        except Exception as e:
            if "not modified" not in str(e).lower():
                logger.warning("Failed to switch search branch: %s", e)


async def handle_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show a toy's photo and details (kept for older search messages)."""
    query = update.callback_query
    if not query or not query.message:
        return

    data = query.data or ""
    toy_id = data.split(":", 1)[1].strip().upper() if ":" in data else ""
    if not toy_id:
        await query.answer()
        return

    await query.answer("상세 정보를 불러오는 중입니다...")
    await _send_toy_detail(query.message, toy_id)


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = context.args or []
    if not args:
        raw_text = (msg.text or "").strip()
        parts = raw_text.split()
        if len(parts) >= 2:
            args = parts[1:]

    if not args:
        toys = await STORE.get_toys_for_chat(chat.id)
        if not toys:
            await msg.reply_text(
                "🗑 현재 등록된 감시 물품이 없습니다.",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_KEYBOARD,
            )
            return

        buttons = []
        for t in toys:
            label = f"{t.name} ({t.toy_id})"
            buttons.append(
                [InlineKeyboardButton(f"🗑 {label[:30]}", callback_data=f"del_toy:{t.toy_id}")]
            )
        buttons.append([InlineKeyboardButton("❌ 취소", callback_data="del_toy_cancel")])
        await msg.reply_text(
            "🗑 <b>삭제할 물품을 선택하세요:</b>",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
        )
        return

    toy_id = args[0].strip().upper()
    success = await STORE.remove_toy(chat.id, toy_id)
    if success:
        await msg.reply_text(
            f"🗑 <code>{html.escape(toy_id)}</code> 물품이 감시 목록에서 삭제되었습니다.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
    else:
        await msg.reply_text(
            f"⚠️ <code>{html.escape(toy_id)}</code>는 현재 감시 목록에 등록되어 있지 않습니다.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )


async def _send_borrow_confirmation(
    message,
    info: ToyInfo,
    due: date | None,
    overridden: bool,
    note: str | None = None,
    notice=None,
) -> None:
    """Send the borrowed-toy confirmation with a photo when available."""
    caption = _format_borrow_caption(info, due, date.today(), overridden, note)
    image: bytes | None = None
    if info.image_url:
        image = await fetch_toy_image(info.image_url)
    if image:
        try:
            await message.reply_photo(
                photo=image,
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as e:
            logger.warning("Failed to send borrow photo for %s: %s", info.toy_id, e)
    if notice is not None:
        await _finish_progress(notice, message, caption)
        return
    await message.reply_text(
        caption,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


def _extract_command_args(update: Update, context: ContextTypes.DEFAULT_TYPE) -> list[str]:
    args = list(context.args or [])
    if not args:
        msg = update.effective_message
        raw_text = (msg.text or "").strip() if msg else ""
        parts = raw_text.split()
        if len(parts) >= 2:
            args = parts[1:]
    return args


async def cmd_borrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/빌림 <물품명 또는 고유번호> [YYYY-MM-DD] — register a borrowed toy."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = _extract_command_args(update, context)
    args, branch_override, explicit = _extract_branch_filter(
        args, allow_bare_leading=False
    )
    if not args:
        await msg.reply_text(
            "사용법: <code>/빌림 &lt;물품명 또는 고유번호&gt; [반납일]</code>\n"
            "예시 1: <code>/빌림 JR02269</code> (반납일은 사이트에서 자동 조회)\n"
            "예시 2: <code>/빌림 JR02269 2026-09-29</code> (반납일 직접 지정)\n"
            "예시 3: <code>/빌림 아가보행기1 09-29</code>\n"
            "전체 지점에서 찾으려면 <code>/빌림 아가보행기1 @전체</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    due: date | None = None
    overridden = False
    query_parts = list(args)
    if len(query_parts) >= 2:
        parsed = _parse_due_date(query_parts[-1])
        if parsed:
            due = parsed
            overridden = True
            query_parts = query_parts[:-1]

    query = " ".join(query_parts).strip()
    if not query:
        await msg.reply_text(
            "⚠️ 물품명 또는 고유번호를 함께 입력해주세요.\n"
            "예시: <code>/빌림 JR02269 2026-09-29</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    default_branch = await STORE.get_default_branch(chat.id)
    branch_filter = branch_override if explicit else default_branch

    notice = await msg.reply_text(
        f"🔍 '<code>{html.escape(query)}</code>' 정보를 확인 중입니다...",
        parse_mode=ParseMode.HTML,
    )

    try:
        info = await get_toy_info(query)
    except Exception as e:
        logger.error("Toy lookup failed for %s: %s", query, e)
        info = None
    used_fallback = False
    if not info:
        try:
            target_id, results, used_fallback = await _lookup_toy_candidates(
                query, branch_filter
            )
        except Exception as e:
            logger.error("Toy search failed for %s: %s", query, e)
            await _finish_progress(
                notice, msg, "❌ 조회 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."
            )
            return
        if not results:
            branch_note = (
                f" (<b>{html.escape(branch_filter)}</b> 우선 검색)"
                if branch_filter
                else ""
            )
            await _finish_progress(
                notice,
                msg,
                f"❌ '<b>{html.escape(query)}</b>'{branch_note}에 해당하는 물품을 찾을 수 없습니다.\n"
                "물품명이나 고유번호(예: <code>JR02269</code>)를 다시 확인해주세요.",
            )
            return

        if not target_id:
            date_suffix = f" {due.isoformat()}" if due else ""
            lines = [
                f"🔍 '<b>{html.escape(query)}</b>' 검색 결과 <b>{len(results)}건</b>입니다."
            ]
            if used_fallback and branch_filter:
                lines.append(
                    f"ℹ️ <b>{html.escape(branch_filter)}</b>에는 없어 전체 지점에서 찾았습니다."
                )
            lines.append("빌린 물품을 선택해 다시 등록해주세요:\n")
            for i, r in enumerate(results[:10], start=1):
                status_emoji = "🟢" if r.is_available else "🔴"
                branch_tag = f" | 🏠 <b>{html.escape(r.branch)}</b>" if r.branch else ""
                detail_url = _detail_url(PUBLIC_DETAIL_TOKEN, r.toy_id)
                detail_tag = (
                    f' · <a href="{html.escape(detail_url)}">📄 상세</a>'
                    if detail_url
                    else ""
                )
                lines.append(
                    f"{i}. <b>{html.escape(r.name)}</b> (<code>{html.escape(r.toy_id)}</code>){branch_tag}{detail_tag}\n"
                    f"   상태: {status_emoji} {html.escape(r.status)}\n"
                    f"   👉 <code>/빌림 {html.escape(r.toy_id)}{date_suffix}</code>\n"
                )
            if BOT_USERNAME:
                lines.append(
                    "<i>💡 📄 상세를 누르면 사진·정보가 봇 1:1 채팅으로 도착합니다.</i>"
                )
            if len(results) > 10:
                lines.append("<i>(상위 10건만 표시됩니다. 더 정확한 물품명을 입력해주세요)</i>")
            await _finish_progress(notice, msg, "\n".join(lines))
            return

        try:
            info = await get_toy_info(target_id)
        except Exception as e:
            logger.error("Toy detail lookup failed for %s: %s", target_id, e)
            info = None
        if not info:
            await _finish_progress(
                notice, msg, "❌ 물품 상세 정보를 불러오지 못했습니다. 잠시 후 다시 시도해주세요."
            )
            return

    if info.is_available:
        await _finish_progress(
            notice,
            msg,
            f"⚠️ <b>{html.escape(info.name)}</b> (<code>{html.escape(info.toy_id)}</code>)은(는) "
            "사이트 기준 <b>대여중</b>이 아닙니다.\n\n"
            "빌린 물품만 등록할 수 있습니다. 현재 상태를 확인해주세요.",
        )
        return

    site_due = None
    if info.return_date:
        try:
            site_due = date.fromisoformat(info.return_date)
        except ValueError:
            site_due = None

    effective_due = due or site_due
    await STORE.upsert_borrowed_toy(
        chat_id=chat.id,
        toy_id=info.toy_id,
        name=info.name,
        branch=info.branch or "",
        due_date=effective_due.isoformat() if effective_due else None,
        manual_due=True if overridden else False,
    )
    fallback_note = None
    if used_fallback and branch_filter:
        fallback_note = f"{branch_filter}에는 없어 전체 지점에서 찾았습니다."
    await _send_borrow_confirmation(
        msg, info, effective_due, overridden, fallback_note, notice=notice
    )


async def cmd_borrowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/빌린목록 — list borrowed toys and their due dates."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    sync_on = _library_sync_enabled(chat.id)
    toys = await STORE.get_borrowed_toys(chat.id)
    if not toys and not sync_on:
        await msg.reply_text(
            "📚 현재 등록된 빌린 장난감이 없습니다.\n\n"
            "<code>/빌림 &lt;고유번호&gt;</code> 명령어로 등록해보세요!\n"
            "예: <code>/빌림 JR02269</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
        return

    today = date.today()
    notice = await msg.reply_text("🔄 빌린 장난감 상태를 확인 중입니다...")
    sync_note = "🔄 <i>사이트 대여현황 기준</i>" if sync_on else ""
    try:
        remaining, returned = await _refresh_borrowed_toys(chat.id, toys)
    except LibraryUnavailable as e:
        logger.warning("Site loan list unavailable for chat %d: %s", chat.id, e)
        remaining, returned = toys, []
        sync_note = f"⚠️ {html.escape(str(e))} — 저장된 목록 기준입니다."
    except Exception as e:
        logger.error("Failed to refresh borrowed toys for chat %d: %s", chat.id, e)
        remaining, returned = toys, []
        if sync_on:
            sync_note = "⚠️ 사이트 대여현황을 불러오지 못했습니다 — 저장된 목록 기준입니다."

    notes = [
        f"✅ 반납 완료로 확인되어 제외: <b>{html.escape(toy.name)}</b> "
        f"(<code>{html.escape(toy.toy_id)}</code>)"
        for toy in returned
    ]
    if remaining:
        pages = _borrowed_list_pages(remaining, today)
    else:
        pages = [
            "📚 현재 등록된 빌린 장난감이 없습니다.\n\n"
            "<code>/빌림 &lt;고유번호&gt;</code> 명령어로 등록해보세요!"
        ]

    header_lines = [line for line in (sync_note, *notes) if line]
    first = ("\n".join(header_lines) + "\n\n" if header_lines else "") + pages[0]
    try:
        await notice.edit_text(
            first,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=MAIN_KEYBOARD if len(pages) == 1 else None,
        )
    except Exception as e:
        logger.warning("Failed to edit borrowed list message: %s", e)
        await msg.reply_text(
            first,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=MAIN_KEYBOARD if len(pages) == 1 else None,
        )

    for index, text in enumerate(pages[1:], start=2):
        await msg.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=MAIN_KEYBOARD if index == len(pages) else None,
        )


async def cmd_return(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/반납 <고유번호> — mark a borrowed toy as returned."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = _extract_command_args(update, context)
    if not args:
        toys = await STORE.get_borrowed_toys(chat.id)
        if not toys:
            await msg.reply_text(
                "📚 현재 등록된 빌린 장난감이 없습니다.",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_KEYBOARD,
            )
            return

        buttons = []
        for toy in toys:
            label = f"{toy.name} ({toy.toy_id})"
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"✅ {label[:30]}", callback_data=f"ret_toy:{toy.toy_id}"
                    )
                ]
            )
        buttons.append([InlineKeyboardButton("❌ 취소", callback_data="ret_toy_cancel")])
        await msg.reply_text(
            "✅ <b>반납 완료할 물품을 선택하세요:</b>",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
        )
        return

    toy_id = args[0].strip().upper()
    toys = await STORE.get_borrowed_toys(chat.id)
    toy = next((t for t in toys if t.toy_id == toy_id), None)
    success = await STORE.remove_borrowed_toy(chat.id, toy_id)
    if success:
        name = toy.name if toy else toy_id
        site_note = ""
        if toy is not None and toy.source == "site" and _library_sync_enabled(chat.id):
            site_note = (
                "\n\n<i>사이트 대여현황에 아직 남아 있으면 다음 동기화에서 다시 표시됩니다.</i>"
            )
        await msg.reply_text(
            f"✅ <b>{html.escape(name)}</b> (<code>{html.escape(toy_id)}</code>) 반납 완료로 처리했습니다.{site_note}",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
    else:
        await msg.reply_text(
            f"⚠️ <code>{html.escape(toy_id)}</code>는 빌린 장난감 목록에 없습니다.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )


async def handle_toy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return

    data = query.data or ""
    if data == "ret_toy_cancel":
        await query.answer("반납 처리를 취소했습니다.")
        await query.edit_message_text("❌ 반납 처리가 취소되었습니다.")
        return

    if data.startswith("ret_toy:"):
        toy_id = data.split(":", 1)[1].strip().upper()
        chat_id = query.message.chat_id
        toys = await STORE.get_borrowed_toys(chat_id)
        toy = next((t for t in toys if t.toy_id == toy_id), None)
        toy_name = toy.name if toy else toy_id

        success = await STORE.remove_borrowed_toy(chat_id, toy_id)
        if success:
            site_note = ""
            if toy is not None and toy.source == "site" and _library_sync_enabled(chat_id):
                site_note = (
                    "\n\n<i>사이트 대여현황에 아직 남아 있으면 다음 동기화에서 다시 표시됩니다.</i>"
                )
            await query.answer(f"{toy_name} 반납 완료")
            await query.edit_message_text(
                f"✅ <b>{html.escape(toy_name)}</b> (<code>{html.escape(toy_id)}</code>) 반납 완료로 처리했습니다.{site_note}",
                parse_mode=ParseMode.HTML,
            )
        else:
            await query.answer("이미 반납 처리된 물품입니다.", show_alert=True)
            await query.edit_message_text(
                f"⚠️ <code>{html.escape(toy_id)}</code> 물품을 찾을 수 없습니다."
            )
        return

    if data == "del_toy_cancel":
        await query.answer("삭제를 취소했습니다.")
        await query.edit_message_text("❌ 삭제가 취소되었습니다.")
        return

    if data.startswith("del_toy:"):
        toy_id = data.split(":", 1)[1]
        chat_id = query.message.chat_id
        toys = await STORE.get_toys_for_chat(chat_id)
        toy_name = next((t.name for t in toys if t.toy_id == toy_id), toy_id)

        success = await STORE.remove_toy(chat_id, toy_id)
        if success:
            await query.answer(f"{toy_name} 삭제 완료")
            await query.edit_message_text(
                f"🗑 <b>{html.escape(toy_name)}</b> (<code>{html.escape(toy_id)}</code>) 물품이 감시 목록에서 삭제되었습니다.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await query.answer("이미 삭제된 물품입니다.", show_alert=True)
            await query.edit_message_text(f"⚠️ <code>{html.escape(toy_id)}</code> 물품을 찾을 수 없습니다.")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    toys = await STORE.get_toys_for_chat(chat.id)
    interval = await STORE.get_interval(chat.id, DEFAULT_INTERVAL_MINUTES)

    if not toys:
        await msg.reply_text(
            "📋 현재 등록된 감시 물품이 없습니다.\n\n"
            "<code>/추가 &lt;고유번호&gt;</code> 명령어로 장난감을 등록해보세요!\n"
            "예: <code>/추가 JR02269</code> (아가보행기1)",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = [f"📋 <b>감시 중인 물품 목록 ({len(toys)}개)</b>", f"⏱ 감시 주기: <b>{_format_interval(interval)}마다</b>\n"]
    for i, t in enumerate(toys, start=1):
        status_emoji = "🟢" if t.is_available else "🔴"
        branch_str = f" [{html.escape(t.branch)}]" if t.branch else ""
        lines.append(
            f"{i}. <b>{html.escape(t.name)}</b> (<code>{html.escape(t.toy_id)}</code>){branch_str}\n"
            f"   상태: {status_emoji} {html.escape(t.last_status)}\n"
            f"   확인: {html.escape(t.last_checked_at or '확인중')}"
        )

    lines.append(f"\n🔗 <a href='{RESERVATION_URL}'>장난감도서관 예약 페이지</a>")
    await msg.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=MAIN_KEYBOARD,
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    toys = await STORE.get_toys_for_chat(chat.id)
    if not toys:
        await msg.reply_text(
            "등록된 물품이 없습니다. <code>/추가 &lt;고유번호&gt;</code>로 먼저 추가해주세요.",
            parse_mode=ParseMode.HTML,
        )
        return

    notice = await msg.reply_text(
        f"🔄 등록된 {len(toys)}개 물품의 실시간 상태를 조회 중입니다...",
        parse_mode=ParseMode.HTML,
    )

    lines = ["📊 <b>실시간 상태 조회 결과</b>\n"]
    for t in toys:
        try:
            info = await get_toy_info(t.toy_id)
        except Exception as e:
            logger.error("Status lookup failed for %s: %s", t.toy_id, e)
            info = None
        if info:
            await STORE.update_toy_status(chat.id, info.toy_id, info.status_text, info.is_available)
            status_emoji = "🟢" if info.is_available else "🔴"
            branch_str = f" [{html.escape(info.branch)}]" if info.branch else ""
            lines.append(
                f"• <b>{html.escape(info.name)}</b> (<code>{html.escape(info.toy_id)}</code>){branch_str}\n"
                f"  상태: {status_emoji} <b>{html.escape(info.status_text)}</b>"
            )
        else:
            branch_str = f" [{html.escape(t.branch)}]" if t.branch else ""
            lines.append(
                f"• <b>{html.escape(t.name)}</b> (<code>{html.escape(t.toy_id)}</code>){branch_str}\n"
                f"  상태: ⚠️ 조회 실패"
            )

    lines.append(f"\n🔗 <a href='{RESERVATION_URL}'>예약 페이지 열기</a>")
    await _finish_progress(
        notice,
        msg,
        "\n".join(lines),
        reply_markup=MAIN_KEYBOARD,
        keyboard_last=True,
    )


# ---------------------------------------------------------------------------
# 하늘열린육아방 (공동육아방) reservation status
# ---------------------------------------------------------------------------

CHILDROOM_DATE_FORMATS = ("%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d")


def _format_childroom_date(value: date) -> str:
    return f"{value.isoformat()} ({WEEKDAYS_KO[value.weekday()]})"


def _parse_childroom_date(text: str, today: date | None = None) -> date | None:
    """Parse a child-care room date (YYYY-MM-DD, MM-DD, 오늘, 내일)."""
    value = (text or "").strip()
    if not value:
        return None

    base = today or date.today()
    if value in ("오늘", "today"):
        return base
    if value in ("내일", "tomorrow"):
        return base + timedelta(days=1)

    for fmt in CHILDROOM_DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue

    for fmt in ("%m-%d", "%m/%d"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        try:
            candidate = date(base.year, parsed.month, parsed.day)
        except ValueError:
            return None
        # Pick the occurrence nearest to today so "01-05" in December means next year.
        if (candidate - base).days < -180:
            try:
                candidate = date(base.year + 1, parsed.month, parsed.day)
            except ValueError:
                return None
        elif (candidate - base).days > 180:
            try:
                candidate = date(base.year - 1, parsed.month, parsed.day)
            except ValueError:
                return None
        return candidate
    return None


def _render_childroom_day(
    day: ChildroomDay,
    today: date,
    heading: str | None = None,
    footer: bool = True,
) -> str:
    title = heading or "하늘열린육아방"
    today_tag = " · 오늘" if day.date == today else ""
    lines = [
        f"🏠 <b>{html.escape(title)}</b> · <b>{_format_childroom_date(day.date)}</b>{today_tag}"
    ]

    if day.closed:
        lines.append("")
        lines.append("⚪ <b>휴관일</b>입니다.")
        if footer:
            lines.append("")
            lines.append("※ 개인 회원은 예약 없이 이용 가능, 기관 회원·자조모임은 사전 예약")
        return "\n".join(lines)

    if not day.slots:
        lines.append("")
        lines.append("예약 정보가 없습니다.")
        return "\n".join(lines)

    lines.append("")
    for slot in day.slots:
        icon = "🟢" if slot.available else "🔴"
        counts = ""
        if slot.team_cap or slot.people_cap:
            counts = (
                f" · 팀 {slot.team_used}/{slot.team_cap}"
                f" · 인원 {slot.people_used}/{slot.people_cap}"
            )
        lines.append(
            f"<b>{slot.round_no}회차</b> {html.escape(slot.time_range)}\n"
            f"   {icon} {html.escape(slot.status)}{counts}"
        )

    if footer:
        lines.append("")
        lines.append("※ 개인 회원은 예약 없이 이용 가능, 기관 회원·자조모임은 사전 예약")
    return "\n".join(lines)


async def _build_childroom_text(target: date, today: date) -> str:
    day = await get_childroom_day(target)
    if day is None:
        if target < today:
            return (
                f"📅 <b>{_format_childroom_date(target)}</b>은 지난 날짜입니다.\n"
                "오늘 이후 날짜를 조회해주세요."
            )
        return (
            f"📅 <b>{_format_childroom_date(target)}</b> 예약 정보가 아직 열리지 않았습니다.\n"
            "보통 해당 월이 시작되면 열립니다."
        )

    if day.closed and target == today:
        text = _render_childroom_day(day, today, footer=False)
        nearest = await get_childroom_nearest_open(target + timedelta(days=1))
        if nearest:
            text += "\n\n" + _render_childroom_day(nearest, today, heading="다음 운영일")
        else:
            text += "\n\n※ 개인 회원은 예약 없이 이용 가능, 기관 회원·자조모임은 사전 예약"
        return text

    return _render_childroom_day(day, today)


def _childroom_keyboard(target: date, today: date) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                "◀ 이전날",
                callback_data=f"cr:{(target - timedelta(days=1)).isoformat()}",
            ),
            InlineKeyboardButton(
                "🏠 오늘",
                callback_data=f"cr:{today.isoformat()}",
            ),
            InlineKeyboardButton(
                "다음날 ▶",
                callback_data=f"cr:{(target + timedelta(days=1)).isoformat()}",
            ),
        ],
        [InlineKeyboardButton("🔗 예약 페이지", url=CHILDROOM_RESERVATION_URL)],
    ]
    return InlineKeyboardMarkup(rows)


async def cmd_childroom(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/육아방 [날짜] — show 하늘열린육아방 reservation status."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = _extract_command_args(update, context)
    today = date.today()
    target = today
    if args:
        parsed = _parse_childroom_date(" ".join(args), today)
        if parsed is None:
            await msg.reply_text(
                "사용법: <code>/육아방 [날짜]</code>\n"
                "예시: <code>/육아방</code> (오늘), <code>/육아방 12-10</code>, "
                "<code>/육아방 2026-12-10</code>\n"
                "💡 <code>오늘</code>, <code>내일</code>도 사용할 수 있습니다.",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_KEYBOARD,
            )
            return
        target = parsed

    notice = await msg.reply_text(
        f"🏠 <b>하늘열린육아방</b> {_format_childroom_date(target)} 현황을 확인 중입니다...",
        parse_mode=ParseMode.HTML,
    )
    try:
        text = await _build_childroom_text(target, today)
    except Exception as e:
        logger.error("Failed to load childroom status for %s: %s", target, e)
        await _finish_progress(
            notice, msg, "❌ 육아방 현황을 불러오지 못했습니다. 잠시 후 다시 시도해주세요."
        )
        return
    await _finish_progress(
        notice,
        msg,
        text,
        reply_markup=_childroom_keyboard(target, today),
    )


async def handle_childroom_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Navigate 하늘열린육아방 status by day (callback data ``cr:YYYY-MM-DD``)."""
    query = update.callback_query
    if not query or not query.message:
        return

    data = query.data or ""
    try:
        _, raw = data.split(":", 1)
        target = date.fromisoformat(raw)
    except (ValueError, TypeError):
        await query.answer()
        return

    await query.answer("확인 중...")
    today = date.today()
    text = await _build_childroom_text(target, today)
    try:
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=_childroom_keyboard(target, today),
        )
    except Exception as e:
        if "not modified" not in str(e).lower():
            logger.warning("Failed to edit childroom message: %s", e)


async def cmd_interval(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = context.args or []
    if not args:
        raw_text = (msg.text or "").strip()
        parts = raw_text.split()
        if len(parts) >= 2:
            args = parts[1:]

    current = await STORE.get_interval(chat.id, DEFAULT_INTERVAL_MINUTES)
    if not args:
        await msg.reply_text(
            f"⏱ 현재 감시 주기는 <b>{_format_interval(current)}</b>({current}분)입니다.\n\n"
            f"주기를 변경하려면 <code>/주기 &lt;분&gt;</code> 형태로 입력하세요.\n"
            f"예시: <code>/주기 120</code> (2시간), <code>/주기 60</code> (1시간)",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
        return

    try:
        minutes = int(args[0])
        if minutes < MIN_INTERVAL_MINUTES or minutes > MAX_INTERVAL_MINUTES:
            raise ValueError()
    except ValueError:
        await msg.reply_text(
            f"⚠️ 주기는 {MIN_INTERVAL_MINUTES}분에서 {MAX_INTERVAL_MINUTES}분 사이의 정수로 입력해주세요.\n"
            "예시: <code>/주기 120</code> (2시간), <code>/주기 60</code> (1시간)",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
        return

    await STORE.set_interval(chat.id, minutes)
    await msg.reply_text(
        f"✅ 감시 주기가 <b>{_format_interval(minutes)}</b>({minutes}분)으로 변경되었습니다.",
        parse_mode=ParseMode.HTML,
        reply_markup=MAIN_KEYBOARD,
    )


async def cmd_branch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show or change the chat's default branch for searches."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    args = _extract_command_args(update, context)
    current = await STORE.get_default_branch(chat.id)
    if not args:
        await msg.reply_text(
            f"🏠 현재 기본 지점은 <b>{html.escape(_branch_label(current))}</b>입니다.\n\n"
            "<b>변경 방법</b>\n"
            "• <code>/지점 명륜</code> · <code>/지점 창신</code> · <code>/지점 옥인</code>\n"
            "• 전체 지점: <code>/지점 전체</code>\n\n"
            "💡 기본 지점이 있어도 그때만 전체에서 찾으려면 "
            "<code>/검색 물품명 @전체</code>를 사용하세요.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
        return

    recognized, value = _parse_branch_name(args[0])
    if not recognized:
        await msg.reply_text(
            "⚠️ 지점을 확인할 수 없습니다.\n"
            "사용 가능: <code>명륜</code>, <code>창신</code>, <code>옥인</code>, <code>전체</code>\n"
            "예시: <code>/지점 명륜</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
        return

    await STORE.set_default_branch(chat.id, value, DEFAULT_INTERVAL_MINUTES)
    if value:
        text = (
            f"✅ 기본 지점이 <b>{html.escape(value)}</b>으로 설정되었습니다.\n\n"
            "이제 <code>/검색</code>, 1:1 자동검색, <code>/추가</code>·<code>/빌림</code> 이름 검색에 적용됩니다.\n"
            f"💡 이번만 전체에서 찾으려면 <code>/검색 물품명 @전체</code>"
        )
    else:
        text = (
            "✅ 기본 지점이 <b>전체 지점</b>으로 설정되었습니다.\n\n"
            "이제 모든 검색이 명륜·창신·옥인 전체를 대상으로 동작합니다."
        )
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=MAIN_KEYBOARD)


async def handle_korean_commands(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle Korean commands starting with '/' or '!' (e.g. /추가, !추가, /목록, !목록)."""
    msg = update.effective_message
    if not msg or not msg.text:
        return
    text = msg.text.strip()
    if not (text.startswith("!") or text.startswith("/")):
        return

    parts = text.split()
    # Strip leading '/' or '!' and remove '@botname' if present in group chats
    cmd = parts[0].lstrip("/!").split("@")[0].strip()

    if cmd in ("추가", "등록"):
        await cmd_add(update, context)
    elif cmd in ("검색", "찾기"):
        await cmd_search(update, context)
    elif cmd in ("삭제", "해제"):
        await cmd_remove(update, context)
    elif cmd in ("목록", "리스트"):
        await cmd_list(update, context)
    elif cmd in ("상태", "확인"):
        await cmd_status(update, context)
    elif cmd in ("주기", "간격"):
        await cmd_interval(update, context)
    elif cmd in ("지점", "지역"):
        await cmd_branch(update, context)
    elif cmd in ("육아방", "하늘", "공동육아방"):
        await cmd_childroom(update, context)
    elif cmd in ("빌림", "대여"):
        await cmd_borrow(update, context)
    elif cmd in ("빌린목록", "빌린"):
        await cmd_borrowed(update, context)
    elif cmd in ("반납", "반납완료"):
        await cmd_return(update, context)
    elif cmd in ("도움말", "help", "시작"):
        await cmd_help(update, context)


# ---------------------------------------------------------------------------
# Background checks: monitored toys and borrowed-toy return detection
# ---------------------------------------------------------------------------

INFO_CACHE_TTL_SECONDS = 5
INFO_FETCH_CONCURRENCY = 4
INFO_CACHE_MAX_ENTRIES = 200
INFO_CACHE: dict[str, tuple[float, ToyInfo | None]] = {}
BORROWED_LOCKS: dict[int, asyncio.Lock] = {}


def _borrowed_lock(chat_id: int) -> asyncio.Lock:
    """One lock per chat so the worker and /빌린목록 never double-process."""
    lock = BORROWED_LOCKS.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        BORROWED_LOCKS[chat_id] = lock
    return lock


def _library_sync_enabled(chat_id: int) -> bool:
    """Whether the site's loan list is the source of truth for this chat."""
    if not (LIBRARY_ID and LIBRARY_PW):
        return False
    if LIBRARY_SYNC_SCOPE == "off":
        return False
    if LIBRARY_SYNC_CHAT_IDS:
        return chat_id in LIBRARY_SYNC_CHAT_IDS
    if LIBRARY_SYNC_SCOPE == "all":
        return True
    return chat_id < 0


async def _fetch_site_loans(force: bool = False) -> list[MyLoan]:
    return await get_my_loans(LIBRARY_ID, LIBRARY_PW, force=force)


async def _sync_site_borrowed(chat_id: int, loans: list[MyLoan]):
    async with _borrowed_lock(chat_id):
        result = await STORE.sync_borrowed_toys(chat_id, loans)
    # The site's loan table has no branch column, so look up only the toys that
    # were just added (once per toy) and keep every other row untouched.
    pending = [toy for toy in result.added if not toy.branch]
    if pending:
        infos = await _fetch_infos({toy.toy_id for toy in pending})
        for toy in pending:
            info = infos.get(toy.toy_id)
            branch = (getattr(info, "branch", None) or "").strip() if info else ""
            if not branch:
                continue
            try:
                await STORE.upsert_borrowed_toy(
                    chat_id,
                    toy.toy_id,
                    toy.name,
                    branch,
                    toy.due_date,
                    manual_due=None,
                    source=None,
                )
            except Exception as e:
                logger.warning(
                    "Failed to save branch for %s: %s", toy.toy_id, e
                )
    return result


def _due_tag(toy: BorrowedToy) -> str:
    if not toy.due_date:
        return ""
    try:
        due = date.fromisoformat(toy.due_date)
    except ValueError:
        return ""
    return f" · 반납 {due.month}/{due.day}"


async def _announce_sync_changes(
    application: Application,
    chat_id: int,
    added: list[BorrowedToy],
    removed: list[BorrowedToy],
) -> None:
    """Tell the chat about toys the site added or that were returned."""
    lines: list[str] = []
    if removed:
        items = "\n".join(
            f"• <b>{html.escape(toy.name)}</b> (<code>{html.escape(toy.toy_id)}</code>)"
            for toy in removed
        )
        lines.append(f"✅ <b>반납 완료로 확인되었습니다</b>\n{items}")
    if added:
        items = "\n".join(
            f"• <b>{html.escape(toy.name)}</b> (<code>{html.escape(toy.toy_id)}</code>){_due_tag(toy)}"
            for toy in added
        )
        lines.append(f"➕ <b>새로 빌린 장난감이 등록되었습니다</b>\n{items}")
    if not lines:
        return

    try:
        await application.bot.send_message(
            chat_id=chat_id,
            text="\n\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as e:
        logger.error("Failed to send sync notice to chat %d: %s", chat_id, e)


async def _fetch_infos(toy_ids: set[str]) -> dict[str, ToyInfo | None]:
    """Fetch each unique toy once (no branch lookup) with a tiny result cache."""
    now = time.monotonic()
    infos: dict[str, ToyInfo | None] = {}
    pending: list[str] = []
    for toy_id in toy_ids:
        cached = INFO_CACHE.get(toy_id)
        if cached and now - cached[0] < INFO_CACHE_TTL_SECONDS:
            infos[toy_id] = cached[1]
        else:
            pending.append(toy_id)
    if not pending:
        return infos

    semaphore = asyncio.Semaphore(INFO_FETCH_CONCURRENCY)

    async def fetch(toy_id: str) -> tuple[str, ToyInfo | None]:
        async with semaphore:
            try:
                info = await get_toy_info(toy_id, with_branch=False)
            except Exception as e:
                logger.error("Toy lookup failed for %s: %s", toy_id, e)
                return toy_id, None
        return toy_id, info

    for toy_id, info in await asyncio.gather(*(fetch(toy_id) for toy_id in pending)):
        infos[toy_id] = info
        INFO_CACHE[toy_id] = (time.monotonic(), info)

    if len(INFO_CACHE) > INFO_CACHE_MAX_ENTRIES:
        ordered = sorted(INFO_CACHE.items(), key=lambda item: item[1][0])
        for toy_id, _ in ordered[: len(INFO_CACHE) - INFO_CACHE_MAX_ENTRIES]:
            INFO_CACHE.pop(toy_id, None)
    return infos


async def _apply_borrowed_infos(
    chat_id: int, toys: list[BorrowedToy], infos: dict[str, ToyInfo | None]
) -> tuple[list[BorrowedToy], list[BorrowedToy]]:
    """Drop returned toys and refresh the rest. Caller must hold the chat lock."""
    returned: list[BorrowedToy] = []
    for toy in toys:
        info = infos.get(toy.toy_id)
        if info is None:
            continue
        if info.is_available:
            if await STORE.remove_borrowed_toy(chat_id, toy.toy_id):
                returned.append(toy)
            continue

        site_due: date | None = None
        if info.return_date:
            try:
                site_due = date.fromisoformat(info.return_date)
            except ValueError:
                site_due = None
        await STORE.upsert_borrowed_toy(
            chat_id=chat_id,
            toy_id=toy.toy_id,
            name=info.name,
            branch=info.branch or toy.branch or "",
            due_date=site_due.isoformat() if site_due else toy.due_date,
            manual_due=None,
        )

    remaining = await STORE.get_borrowed_toys(chat_id)
    return remaining, returned


async def _refresh_borrowed_toys(
    chat_id: int, toys: list[BorrowedToy]
) -> tuple[list[BorrowedToy], list[BorrowedToy]]:
    """Refresh a chat's borrowed toys on demand (/빌린목록).

    Site-linked chats take the site's loan list as the source of truth; every
    other chat keeps the per-toy detail lookup.
    """
    if _library_sync_enabled(chat_id):
        loans = await _fetch_site_loans(force=True)
        result = await _sync_site_borrowed(chat_id, loans)
        remaining = await STORE.get_borrowed_toys(chat_id)
        return remaining, result.removed

    infos = await _fetch_infos({toy.toy_id for toy in toys})
    async with _borrowed_lock(chat_id):
        current = await STORE.get_borrowed_toys(chat_id)
        return await _apply_borrowed_infos(chat_id, current, infos)


async def _check_borrowed_toys(
    application: Application,
    chat_id: int,
    infos: dict[str, ToyInfo | None],
    only_ids: set[str] | None = None,
) -> None:
    """Auto-remove toys the site reports as rentable again."""
    async with _borrowed_lock(chat_id):
        toys = await STORE.get_borrowed_toys(chat_id)
        if only_ids is not None:
            toys = [toy for toy in toys if toy.toy_id in only_ids]
        if not toys:
            return
        missing = {toy.toy_id for toy in toys} - set(infos)
        if missing:
            infos.update(await _fetch_infos(missing))
        _, returned = await _apply_borrowed_infos(chat_id, toys, infos)

    for toy in returned:
        text = (
            "✅ <b>반납 완료로 확인되었습니다</b>\n\n"
            f"📦 <b>{html.escape(toy.name)}</b> (<code>{html.escape(toy.toy_id)}</code>)\n"
            "사이트에서 <b>대여가능</b> 상태로 확인되어 빌린 장난감 목록에서 자동으로 제거했습니다."
        )
        try:
            await application.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error("Failed to send return notice to chat %d: %s", chat_id, e)


async def _check_monitored_toys(
    application: Application, chat_id: int, toys: list, infos: dict[str, ToyInfo | None]
) -> None:
    """Send availability alerts and store the latest status for one chat."""
    for toy in toys:
        info = infos.get(toy.toy_id)
        if not info:
            continue
        try:
            # Check if became available (was False -> now True)
            if not toy.is_available and info.is_available:
                branch = info.branch or toy.branch
                logger.info(
                    "TOY AVAILABLE! Chat: %d, Toy: %s (%s)",
                    chat_id,
                    toy.toy_id,
                    toy.name,
                )
                branch_header = f" [{html.escape(branch)}]" if branch else ""
                branch_line = (
                    f"• <b>지점</b>: 🏠 <b>{html.escape(branch)}</b>\n" if branch else ""
                )
                alert_text = (
                    f"🎉 <b>[대여 가능 알림!]</b>\n\n"
                    f"기다리시던 <b>{html.escape(info.name)}</b> (<code>{html.escape(info.toy_id)}</code>){branch_header}의 대여가 가능해졌습니다!\n\n"
                    f"{branch_line}"
                    f"• <b>현재상태</b>: 🟢 <b>{html.escape(info.status_text)}</b>\n"
                    f"• 지금 바로 예약 페이지에서 신청하세요!\n\n"
                    f"🔗 <a href='{RESERVATION_URL}'>장난감 예약 바로가기</a>"
                )
                try:
                    await application.bot.send_message(
                        chat_id=chat_id,
                        text=alert_text,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False,
                    )
                except Exception as send_err:
                    logger.error(
                        "Failed to send alert to chat %d: %s", chat_id, send_err
                    )

            # Update database with current status
            await STORE.update_toy_status(
                chat_id=chat_id,
                toy_id=info.toy_id,
                last_status=info.status_text,
                is_available=info.is_available,
            )
        except Exception as toy_err:
            logger.error("Error checking toy %s: %s", toy.toy_id, toy_err)


async def _run_check_pass(
    application: Application, last_run_per_chat: dict[int, float]
) -> None:
    """One pass over chats whose /주기 interval has elapsed."""
    now = datetime.now().timestamp()
    groups: dict[int, tuple[list, list]] = {}
    for toy in await STORE.get_all_toys():
        groups.setdefault(toy.chat_id, ([], []))[0].append(toy)
    for toy in await STORE.get_all_borrowed_toys():
        groups.setdefault(toy.chat_id, ([], []))[1].append(toy)

    # Site-linked chats are polled even when their local list is empty,
    # otherwise a newly borrowed toy would never be discovered.
    if LIBRARY_ID and LIBRARY_PW and LIBRARY_SYNC_SCOPE != "off":
        for chat_id in await STORE.get_known_chat_ids():
            groups.setdefault(chat_id, ([], []))

    due: list[tuple[int, int]] = []
    for chat_id in groups:
        interval_min = await STORE.get_interval(chat_id, DEFAULT_INTERVAL_MINUTES)
        if now - last_run_per_chat.get(chat_id, 0) < interval_min * 60:
            continue
        last_run_per_chat[chat_id] = now
        due.append((chat_id, interval_min))

    if not due:
        return

    # One site fetch per pass, shared by every chat that follows the account.
    sync_chats = {
        chat_id for chat_id, _ in due if _library_sync_enabled(chat_id)
    }
    site_loans: list[MyLoan] | None = None
    if sync_chats:
        try:
            site_loans = await _fetch_site_loans()
        except LibraryError as e:
            logger.warning("Library sync skipped: %s", e)

    # One lookup per unique toy, shared by every chat in this pass. Borrowed
    # toys of synced chats come from the loan list, so they need no lookup.
    toy_ids: set[str] = set()
    for chat_id, _ in due:
        monitored, borrowed = groups[chat_id]
        toy_ids.update(toy.toy_id for toy in monitored)
        if site_loans is None or chat_id not in sync_chats:
            toy_ids.update(toy.toy_id for toy in borrowed)
        else:
            # Manually registered leftovers still need a detail lookup.
            toy_ids.update(toy.toy_id for toy in borrowed if toy.source != "site")
    infos = await _fetch_infos(toy_ids) if toy_ids else {}

    for chat_id, interval_min in due:
        monitored, borrowed = groups[chat_id]
        synced = site_loans is not None and chat_id in sync_chats
        if synced:
            try:
                result = await _sync_site_borrowed(chat_id, site_loans)
            except Exception as e:
                logger.error("Site sync failed for chat %d: %s", chat_id, e)
                synced = False
            else:
                await _announce_sync_changes(
                    application, chat_id, result.added, result.removed
                )

        logger.info(
            "Checking %d monitored + %d borrowed toys for chat %d (interval: %dm)",
            len(monitored),
            len(borrowed),
            chat_id,
            interval_min,
        )
        if monitored:
            await _check_monitored_toys(application, chat_id, monitored, infos)
        if synced:
            # Only manually registered toys still need a detail lookup.
            current = await STORE.get_borrowed_toys(chat_id)
            manual_ids = {toy.toy_id for toy in current if toy.source != "site"}
            if manual_ids:
                await _check_borrowed_toys(
                    application, chat_id, infos, only_ids=manual_ids
                )
        elif borrowed:
            await _check_borrowed_toys(application, chat_id, infos)


async def monitor_worker(application: Application) -> None:
    """Check monitored and borrowed toys on each chat's /주기 interval."""
    logger.info("Background monitor worker started.")
    last_run_per_chat: dict[int, float] = {}

    while True:
        try:
            await _run_check_pass(application, last_run_per_chat)
            # Sleep 15 seconds between dispatch checks
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            logger.info("Monitor worker cancelled.")
            break
        except Exception as e:
            logger.error("Unexpected error in monitor worker: %s", e, exc_info=True)
            await asyncio.sleep(30)


async def _send_due_reminders(application: Application, today: date) -> None:
    """Send return-date reminders from stored due dates (no site lookups)."""
    for toy in await STORE.get_all_borrowed_toys():
        if not toy.due_date:
            continue
        try:
            due = date.fromisoformat(toy.due_date)
        except ValueError:
            continue

        stage = _due_stage((due - today).days)
        if not stage or stage in toy.notified:
            continue

        text = _format_due_reminder(toy, due, today)
        try:
            await application.bot.send_message(
                chat_id=toy.chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as e:
            logger.error(
                "Failed to send due reminder to chat %d: %s", toy.chat_id, e
            )
            continue

        await STORE.mark_borrowed_notified(toy.chat_id, toy.toy_id, stage)


async def due_worker(application: Application) -> None:
    """Send return-date reminders once a day after ``DUE_NOTIFY_HOUR``.

    Return detection runs in ``monitor_worker`` on each chat's /주기, so this
    worker only reads the stored due dates and never hits the site.
    """
    logger.info("Borrowed-toy reminder worker started.")

    while True:
        try:
            now = datetime.now()
            if now.hour >= DUE_NOTIFY_HOUR:
                await _send_due_reminders(application, now.date())
            await asyncio.sleep(DUE_CHECK_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            logger.info("Borrowed-toy reminder worker cancelled.")
            break
        except Exception as e:
            logger.error("Unexpected error in due worker: %s", e, exc_info=True)
            await asyncio.sleep(60)


async def post_init(application: Application) -> None:
    """Initialize background tasks and bot commands after application is built."""
    commands = [
        BotCommand("start", "도움말 및 하단 버튼 활성화"),
        BotCommand("status", "실시간 대여 상태 조회"),
        BotCommand("list", "감시 중인 물품 목록"),
        BotCommand("search", "장난감 검색"),
        BotCommand("interval", "감시 주기 확인 및 변경"),
        BotCommand("branch", "기본 지점 설정"),
        BotCommand("childroom", "하늘육아방 예약 현황"),
        BotCommand("del", "물품 삭제"),
        BotCommand("borrow", "빌린 장난감 등록"),
        BotCommand("borrowed", "빌린 장난감 목록"),
        BotCommand("return", "반납 완료 처리"),
    ]
    try:
        await application.bot.set_my_commands(commands)
    except Exception:
        logger.exception("Could not set bot commands")

    _set_bot_username(getattr(application.bot, "username", None))

    loop = asyncio.get_running_loop()
    application.bot_data["monitor_task"] = loop.create_task(monitor_worker(application))
    application.bot_data["due_task"] = loop.create_task(due_worker(application))


async def post_shutdown(application: Application) -> None:
    """Cancel background tasks during shutdown."""
    for name in ("monitor_task", "due_task"):
        task = application.bot_data.get(name)
        if not task:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        logger.error("TELEGRAM_BOT_TOKEN environment variable is not set.")
        sys.exit(1)

    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # ASCII Command handlers (Telegram strictly requires ASCII a-z, 0-9, _)
    app.add_handler(CommandHandler(["start"], cmd_start))
    app.add_handler(CommandHandler(["help"], cmd_help))
    app.add_handler(CommandHandler(["add"], cmd_add))
    app.add_handler(CommandHandler(["search"], cmd_search))
    app.add_handler(CommandHandler(["del", "remove"], cmd_remove))
    app.add_handler(CommandHandler(["list"], cmd_list))
    app.add_handler(CommandHandler(["status", "check"], cmd_status))
    app.add_handler(CommandHandler(["interval"], cmd_interval))
    app.add_handler(CommandHandler(["branch"], cmd_branch))
    app.add_handler(CommandHandler(["childroom"], cmd_childroom))
    app.add_handler(CommandHandler(["borrow"], cmd_borrow))
    app.add_handler(CommandHandler(["borrowed"], cmd_borrowed))
    app.add_handler(CommandHandler(["return"], cmd_return))
    app.add_handler(CallbackQueryHandler(handle_search_page, pattern=r"^sp:"))
    app.add_handler(CallbackQueryHandler(handle_search_branch_switch, pattern=r"^sb:"))
    app.add_handler(CallbackQueryHandler(handle_detail, pattern=r"^dt:"))
    app.add_handler(CallbackQueryHandler(handle_childroom_callback, pattern=r"^cr:"))
    app.add_handler(CallbackQueryHandler(handle_toy_callback))

    # Support Korean commands with '/' or '!' prefix (e.g. /추가, !추가, /목록, !목록, /상태, !상태 등)
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(r"^[/!][가-힣]"),
            handle_korean_commands,
        )
    )

    # In 1:1 chats, any other plain text is treated as a search.
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.ChatType.PRIVATE & ~filters.Regex(r"^[/!]"),
            handle_plain_text_search,
        )
    )

    logger.info("Starting toy notifier bot...")
    app.run_polling()


if __name__ == "__main__":
    main()
