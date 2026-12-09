"""Crawler module for Jongno Childcare Toy Library (종로구육아종합지원센터 장난감도서관)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, timedelta
import http.cookiejar
import logging
import re
import ssl
import time
from typing import Optional
import unicodedata
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

SEARCH_URL = "https://www.jnccic.or.kr/main/main.php"
SITE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


BRANCH_LIST = [
    ("명륜동", "명륜점"),
    ("창신동", "창신점"),
    ("옥인동", "옥인점"),
]

# The site returns 10 items per page for every branch.
PAGE_SIZE = 10
MAX_IMAGE_BYTES = 5 * 1024 * 1024

# 하늘열린육아방(명륜) reservation calendar.
CHILDROOM_LABEL = "하늘열린육아방(명륜)"
CHILDROOM_MONTH_TTL_SECONDS = 60


def _ssl_context() -> ssl.SSLContext:
    """TLS context used for the (legacy) library site."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


@dataclass
class ToyInfo:
    toy_id: str
    name: str
    is_available: bool
    status_text: str
    branch: Optional[str] = None
    return_date: Optional[str] = None
    category: Optional[str] = None
    age_group: Optional[str] = None
    info: Optional[str] = None
    pickup_method: Optional[str] = None
    image_url: Optional[str] = None


@dataclass
class ToySearchResult:
    toy_id: str
    name: str
    status: str
    is_available: bool
    branch: Optional[str] = None


@dataclass
class BranchSearchPage:
    """One page (10 items) of search results for a single branch."""

    branch: str
    results: list[ToySearchResult]
    total: int
    page: int

    @property
    def has_next(self) -> bool:
        return self.page * PAGE_SIZE < self.total


@dataclass
class ChildroomSlot:
    """One reservation round (회차) for the child-care room."""

    round_no: int
    time_range: str
    team_used: int = 0
    team_cap: int = 0
    people_used: int = 0
    people_cap: int = 0
    status: str = ""
    available: bool = False


@dataclass
class ChildroomDay:
    """Reservation status for a single day of the child-care room."""

    date: date
    closed: bool = False
    slots: list[ChildroomSlot] = field(default_factory=list)


def _parse_childroom_slot(li_html: str) -> Optional[ChildroomSlot]:
    """Parse one ``<li>`` slot from the reservation calendar popup."""
    text = " ".join(re.sub(r"<[^>]+>", " ", li_html).split())
    m_round = re.search(r"(\d+)\s*회차\s*\(([^)]*)\)", text)
    if not m_round:
        return None

    m_team = re.search(r"팀수\s*:\s*(\d+)\s*/\s*(\d+)", text)
    m_people = re.search(r"인원수\s*:\s*(\d+)\s*/\s*(\d+)", text)
    m_status = re.search(
        r"<span[^>]*class=['\"]([^'\"]*rBtn[^'\"]*)['\"][^>]*>(.*?)</span>",
        li_html,
        re.DOTALL,
    )

    classes = m_status.group(1) if m_status else ""
    status = re.sub(r"<[^>]+>", "", m_status.group(2)).strip() if m_status else ""
    available = "r_app" in classes or "이용가능" in status
    if not status:
        status = "이용가능" if available else "마감"

    return ChildroomSlot(
        round_no=int(m_round.group(1)),
        time_range=m_round.group(2).strip(),
        team_used=int(m_team.group(1)) if m_team else 0,
        team_cap=int(m_team.group(2)) if m_team else 0,
        people_used=int(m_people.group(1)) if m_people else 0,
        people_cap=int(m_people.group(2)) if m_people else 0,
        status=status,
        available=available,
    )


def _fetch_childroom_month_sync(
    year: int, month: int, timeout: float = 15.0
) -> dict[date, ChildroomDay]:
    """Synchronous fetch and parse of one month's child-care room calendar."""
    ctx = _ssl_context()
    payload = {
        "board": "list",
        "categoryid": "04",
        "menuid": "02",
        "groupid": "01",
        "partid": "02",
        "ymd": f"{year:04d}-{month:02d}-01",
        "sch_event_type": "1",
        "sch_event_gubun": "1",
    }
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        SEARCH_URL,
        data=encoded,
        headers={
            "User-Agent": SITE_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        logger.error("Failed to fetch childroom calendar %04d-%02d: %s", year, month, e)
        return {}

    days: dict[date, ChildroomDay] = {}
    cell_pattern = re.compile(
        r'<div class="date">(\d{1,2})</div>(.*?)(?=<div class="date">|</tr>)',
        re.DOTALL,
    )
    for cell in cell_pattern.finditer(html):
        try:
            day_date = date(year, month, int(cell.group(1)))
        except ValueError:
            continue

        segment = cell.group(2)
        closed = "reserv_cannot" in segment or "휴관" in segment

        slots: list[ChildroomSlot] = []
        popup = re.search(r"app_stateT_today'>(.*?)</ul>", segment, re.DOTALL)
        if popup:
            for li in re.findall(r"<li>(.*?)</li>", popup.group(1), re.DOTALL):
                slot = _parse_childroom_slot(li)
                if slot:
                    slots.append(slot)

        # Keep closed days and days that actually expose reservation data.
        if closed or slots:
            days[day_date] = ChildroomDay(date=day_date, closed=closed, slots=slots)

    return days


_CHILDROOM_CACHE: dict[tuple[int, int], tuple[float, dict[date, ChildroomDay]]] = {}


async def get_childroom_month(
    year: int,
    month: int,
    timeout: float = 15.0,
    ttl: float = CHILDROOM_MONTH_TTL_SECONDS,
) -> dict[date, ChildroomDay]:
    """Fetch one month of child-care room reservations with a short cache."""
    key = (year, month)
    now = time.monotonic()
    cached = _CHILDROOM_CACHE.get(key)
    if cached and now - cached[0] < ttl:
        return cached[1]

    days = await asyncio.to_thread(_fetch_childroom_month_sync, year, month, timeout)
    if days:
        _CHILDROOM_CACHE[key] = (now, days)
    return days


async def get_childroom_day(
    target: date, timeout: float = 15.0
) -> Optional[ChildroomDay]:
    """Return reservation status for a single day, if available."""
    days = await get_childroom_month(target.year, target.month, timeout)
    return days.get(target)


async def get_childroom_nearest_open(
    start: date, max_days: int = 14, timeout: float = 15.0
) -> Optional[ChildroomDay]:
    """Find the nearest non-closed day with reservation data from ``start``."""
    current = start
    for _ in range(max_days + 1):
        day = await get_childroom_day(current, timeout)
        if day and not day.closed and day.slots:
            return day
        current += timedelta(days=1)
    return None


def _fetch_toy_sync(toy_id: str, timeout: float = 15.0) -> Optional[ToyInfo]:
    """Synchronous fetch and parse of a toy's detail page by its unique ID."""
    clean_id = toy_id.strip().upper()
    if not clean_id:
        return None

    ctx = _ssl_context()

    payload = {
        "no": clean_id,
        "board": "view",
        "categoryid": "04",
        "menuid": "01",
        "groupid": "02",
        "boardtable": "alim",
        "boardtype": "product",
    }
    encoded_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        SEARCH_URL,
        data=encoded_data,
        headers={
            "User-Agent": SITE_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        logger.error("Failed to fetch toy %s: %s", clean_id, e)
        return None

    # Title is located inside <th colspan="2">...</th> within the product view table
    m_name = re.search(
        r'<th\s+colspan=["\']2["\'][^>]*>(.*?)</th>',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if not m_name:
        return None

    name = re.sub(r"<[^>]+>", "", m_name.group(1)).strip()
    if not name:
        return None

    # Extract key-value rows from the table
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.DOTALL)
    table_data: dict[str, str] = {}
    table_raw_td: dict[str, str] = {}
    for r in rows:
        ths = re.findall(r"<th[^>]*>(.*?)</th>", r, re.DOTALL)
        tds = re.findall(r"<td[^>]*>(.*?)</td>", r, re.DOTALL)
        if ths and tds:
            key = re.sub(r"<[^>]+>", "", ths[0]).strip()
            val = re.sub(r"<[^>]+>", " ", re.sub(r"<!--.*?-->", "", tds[0], flags=re.DOTALL)).strip()
            val = " ".join(val.split())
            table_data[key] = val
            table_raw_td[key] = tds[0]

    raw_status = table_raw_td.get("상태", "")
    clean_status = table_data.get("상태", "")

    # Availability check:
    # 1. icon_toystate1.gif represents 대여가능 (rentable)
    # 2. "대여가능" text
    is_available = "icon_toystate1.gif" in raw_status or "대여가능" in clean_status

    # Check return date: e.g. "2026-09-29 반납예정"
    m_date = re.search(r"(\d{4}-\d{2}-\d{2})\s*반납예정", clean_status)
    return_date = m_date.group(1) if m_date else None

    # Format human-friendly status text
    if is_available:
        status_text = "대여가능"
    elif return_date:
        status_text = f"대여중 ({return_date} 반납예정)"
    elif "대여중" in clean_status:
        status_text = "대여중"
    elif clean_status:
        status_text = clean_status
    else:
        status_text = "확인 불가"

    # Main product image is the first upload/product image in the detail page.
    m_img = re.search(
        r"<img[^>]+src=['\"]([^'\"]*upload/product[^'\"]*)['\"]",
        html,
        re.IGNORECASE,
    )
    image_url = urllib.parse.urljoin(SEARCH_URL, m_img.group(1)) if m_img else None

    return ToyInfo(
        toy_id=clean_id,
        name=name,
        is_available=is_available,
        status_text=status_text,
        return_date=return_date,
        category=table_data.get("분류"),
        age_group=table_data.get("연령"),
        info=table_data.get("정보"),
        pickup_method=table_data.get("수령방법"),
        image_url=image_url,
    )


def _fetch_image_sync(url: str, timeout: float = 15.0) -> Optional[bytes]:
    """Download a product image (kept small enough for Telegram photos)."""
    req = urllib.request.Request(url, headers={"User-Agent": SITE_USER_AGENT})
    try:
        with urllib.request.urlopen(req, context=_ssl_context(), timeout=timeout) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if content_type and not content_type.startswith("image/"):
                logger.warning("Unexpected content type for %s: %s", url, content_type)
                return None
            data = resp.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                logger.warning("Image too large, skipping: %s", url)
                return None
            return data or None
    except Exception as e:
        logger.error("Failed to fetch image %s: %s", url, e)
        return None


async def fetch_toy_image(url: str, timeout: float = 15.0) -> Optional[bytes]:
    """Asynchronously download a product image."""
    return await asyncio.to_thread(_fetch_image_sync, url, timeout)


def _check_branch_for_toy_sync(
    branch_query: str,
    branch_label: str,
    toy_id: str,
    toy_name: str,
    timeout: float = 10.0,
) -> Optional[str]:
    """Check if a specific branch search contains this toy."""
    ctx = _ssl_context()

    payload = {
        "board": "list",
        "categoryid": "04",
        "menuid": "01",
        "groupid": "02",
        "partid": "00",
        "boardtable": "alim",
        "boardtype": "product",
        "sch_st": "1",
        "page": "1",
        "sch_location": branch_query,
        "sch_nm": toy_name,
    }
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        SEARCH_URL,
        data=encoded,
        headers={
            "User-Agent": SITE_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
        if f"boardView('{toy_id}')" in html or f'boardView("{toy_id}")' in html:
            return branch_label
    except Exception:
        pass
    return None


async def resolve_branch(toy_id: str, toy_name: str, timeout: float = 10.0) -> str:
    """Determine which branch (명륜점, 창신점, 옥인점) a toy belongs to."""
    tasks = [
        asyncio.to_thread(_check_branch_for_toy_sync, b_q, b_l, toy_id, toy_name, timeout)
        for b_q, b_l in BRANCH_LIST
    ]
    results = await asyncio.gather(*tasks)
    for res in results:
        if res:
            return res
    return "지점 확인불가"


async def get_toy_info(
    toy_id: str, timeout: float = 15.0, with_branch: bool = True
) -> Optional[ToyInfo]:
    """Asynchronously fetch and parse toy information by its ID.

    ``with_branch=False`` skips the three extra branch searches; background
    checks use it because the branch is already stored locally.
    """
    info = await asyncio.to_thread(_fetch_toy_sync, toy_id, timeout)
    if not info:
        return None
    if with_branch:
        info.branch = await resolve_branch(info.toy_id, info.name, timeout)
    return info


def _search_branch_sync(
    branch_query: str,
    branch_label: str,
    query: str,
    page: int = 1,
    timeout: float = 15.0,
) -> BranchSearchPage:
    """Search one page of toys within a specific branch."""
    clean_query = query.strip()
    page = max(1, int(page))
    if not clean_query:
        return BranchSearchPage(branch=branch_label, results=[], total=0, page=page)

    ctx = _ssl_context()

    payload = {
        "board": "list",
        "categoryid": "04",
        "menuid": "01",
        "groupid": "02",
        "partid": "00",
        "boardtable": "alim",
        "boardtype": "product",
        "sch_st": "1",
        "page": str(page),
        "sch_location": branch_query,
        "sch_nm": clean_query,
    }
    encoded_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        SEARCH_URL,
        data=encoded_data,
        headers={
            "User-Agent": SITE_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        logger.error("Failed to search toys in %s with query %s (page %d): %s", branch_label, clean_query, page, e)
        return BranchSearchPage(branch=branch_label, results=[], total=0, page=page)

    lists = re.findall(r'<dl class="toySR_list">(.*?)</dl>', html, re.DOTALL)
    results: list[ToySearchResult] = []
    for item in lists:
        m_view = re.search(r"boardView\(\s*['\"]([^'\"]+)['\"]\s*\)", item)
        if not m_view:
            continue
        toy_id = m_view.group(1).strip()

        m_name = re.search(r"<span[^>]*class=['\"][^'\"]*toy_name[^'\"]*['\"][^>]*>(.*?)</span>", item, re.DOTALL)
        name = re.sub(r"<[^>]+>", "", m_name.group(1)).strip() if m_name else ""

        m_status = re.search(r"<span[^>]*class=['\"][^'\"]*toy_status_Btn[^'\"]*['\"][^>]*>(.*?)</span>", item)
        raw_status_span = m_status.group(0) if m_status else ""
        status_text = re.sub(r"<[^>]+>", "", m_status.group(1)).strip() if m_status else ""

        is_available = "toy_status_able" in raw_status_span or "대여가능" in status_text

        results.append(ToySearchResult(
            toy_id=toy_id,
            name=name,
            branch=branch_label,
            status=status_text or ("대여가능" if is_available else "대여중"),
            is_available=is_available,
        ))

    # "2934 개" next to the branch selector holds the total for this search.
    m_total = re.search(r'id=["\']program_num["\'][^>]*>\s*([\d,]+)', html)
    total = int(m_total.group(1).replace(",", "")) if m_total else len(results)

    return BranchSearchPage(branch=branch_label, results=results, total=total, page=page)


async def search_branch_page(
    branch_query: str,
    branch_label: str,
    query: str,
    page: int = 1,
    timeout: float = 15.0,
) -> BranchSearchPage:
    """Asynchronously fetch one page of results for a single branch."""
    return await asyncio.to_thread(
        _search_branch_sync, branch_query, branch_label, query, page, timeout
    )


async def search_toys_page(
    query: str,
    page: int = 1,
    timeout: float = 15.0,
    branches: list[tuple[str, str]] | None = None,
) -> list[BranchSearchPage]:
    """Asynchronously search one page of toys.

    ``branches`` limits the search to the given ``(query, label)`` pairs;
    ``None`` searches every branch.
    """
    selected = list(branches) if branches is not None else list(BRANCH_LIST)
    tasks = [
        asyncio.to_thread(_search_branch_sync, b_q, b_l, query, page, timeout)
        for b_q, b_l in selected
    ]
    return list(await asyncio.gather(*tasks))


async def search_toys(
    query: str,
    timeout: float = 15.0,
    branches: list[tuple[str, str]] | None = None,
) -> list[ToySearchResult]:
    """Asynchronously search toys, optionally limited to specific branches."""
    pages = await search_toys_page(query, 1, timeout, branches=branches)
    combined: list[ToySearchResult] = []
    for page in pages:
        combined.extend(page.results)
    return combined


# ---------------------------------------------------------------------------
# Member login: 마이페이지 → 장난감도서관 → 대여관리
#
# The loan list is only visible after a plain form login (no captcha), so the
# crawler keeps one cookie jar and re-logs in when the session expires.
# ---------------------------------------------------------------------------

LIBRARY_LOGIN_PAGE_URL = (
    "https://www.jnccic.or.kr/main/main.php?categoryid=01&menuid=01&groupid=00"
)
LIBRARY_LOGIN_POST_URL = "https://www.jnccic.or.kr/logic/session_start.php"
LIBRARY_LOANS_URL = (
    "https://www.jnccic.or.kr/main/main.php?categoryid=01&menuid=11&groupid=02"
)

# The loan list shows 10 rows per page; a family account never needs more.
LOAN_PAGE_MAX_PAGES = 10
LOAN_CACHE_TTL_SECONDS = 20
LOAN_NETWORK_BACKOFF_SECONDS = 60
LOAN_AUTH_BACKOFF_SECONDS = (300, 600, 1200, 2400, 3600)

# A signed-in loan page always renders the board form; a signed-out request is
# redirected to the login page by an inline script instead.
_LOAN_FORM_MARKER = 'name="boardtype" value="plend"'
_LOAN_ROW_MARKER = 'data-label="물품번호"'

_TAG_RE = re.compile(r"<[^>]+>")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_DATE_RE = re.compile(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})")
_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL)
_TD_RE = re.compile(
    r"<td[^>]*data-label=[\"']([^\"']+)[\"'][^>]*>(.*?)</td>", re.DOTALL
)
_BOARD_FORM_RE = re.compile(
    r"<form[^>]*name=[\"']boardForm[\"'].*?</form>", re.DOTALL | re.IGNORECASE
)
_INPUT_RE = re.compile(r"<input[^>]*>", re.IGNORECASE)


class LibraryError(Exception):
    """Base error for member-only pages. The message is safe to show users."""


class LibraryAuthError(LibraryError):
    """Login failed or the session could not be established."""


class LibraryUnavailable(LibraryError):
    """The site is unreachable or returned something unexpected."""


@dataclass
class MyLoan:
    """One row of the site's 대여관리 list."""

    toy_id: str
    name: str
    loan_date: Optional[str] = None
    due_date: Optional[str] = None
    return_date: Optional[str] = None
    status: str = ""
    active: bool = False
    branch: Optional[str] = None


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value or "")


def _clean_cell(value: str) -> str:
    text = _TAG_RE.sub(" ", _COMMENT_RE.sub("", value or ""))
    return " ".join(text.split())


def _normalize_date(value: str) -> Optional[str]:
    m = _DATE_RE.search(value or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except ValueError:
        return None


def _is_active_loan(
    loan_date: Optional[str], return_date: Optional[str], status: str
) -> bool:
    """대여일이 있고 아직 반납되지 않은 행만 대여중으로 본다."""
    if not loan_date or return_date:
        return False
    return "반납" not in status and "취소" not in status


def _parse_max_page(html: str) -> int:
    m = re.search(
        r"<div[^>]*class=[\"'][^\"']*pagination[^\"']*[\"'][^>]*>(.*?)</div>",
        html,
        re.DOTALL,
    )
    if not m:
        return 1
    pages = [
        int(value)
        for value in re.findall(
            r"boardPage\(\s*[\"']?(\d+)[\"']?\s*\)", m.group(1)
        )
    ]
    return max(pages) if pages else 1


def parse_loan_page(html: str) -> tuple[list[MyLoan], int]:
    """Parse one page of the loan list. Returns (rows, last page number)."""
    loans: list[MyLoan] = []
    for row in _TR_RE.findall(html):
        cells: dict[str, str] = {}
        for m in _TD_RE.finditer(row):
            label = _nfc(m.group(1)).strip()
            cells[label] = _clean_cell(m.group(2))

        toy_id = (cells.get("물품번호") or "").strip().upper()
        if not toy_id:
            continue

        status = cells.get("상태") or ""
        loan_date = _normalize_date(cells.get("대여일") or "")
        due_date = _normalize_date(cells.get("반납예정일") or "")
        return_date = _normalize_date(cells.get("반납일") or "")
        loans.append(
            MyLoan(
                toy_id=toy_id,
                name=(cells.get("장난감명") or "").strip() or toy_id,
                loan_date=loan_date,
                due_date=due_date,
                return_date=return_date,
                status=status,
                active=_is_active_loan(loan_date, return_date, status),
            )
        )
    return loans, _parse_max_page(html)


def _loan_form_fields(html: str) -> dict[str, str]:
    """Collect the hidden inputs of boardForm so page links can be replayed."""
    m = _BOARD_FORM_RE.search(html or "")
    if not m:
        return {}
    fields: dict[str, str] = {}
    for tag in _INPUT_RE.findall(m.group(0)):
        name = re.search(r"name=[\"']([^\"']+)[\"']", tag, re.IGNORECASE)
        if not name:
            continue
        value = re.search(r"value=[\"']([^\"']*)[\"']", tag, re.IGNORECASE)
        fields[name.group(1)] = value.group(1) if value else ""
    return fields


def _looks_like_loan_page(html: str) -> bool:
    return _LOAN_ROW_MARKER in html or _LOAN_FORM_MARKER in html


class LibrarySite:
    """Cookie-backed session for the member-only loan list."""

    def __init__(self, user_id: str, password: str, timeout: float = 20.0) -> None:
        self._user_id = user_id
        self._password = password
        self._timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar),
            urllib.request.HTTPSHandler(context=_ssl_context()),
        )
        self._logged_in = False

    def _open(
        self,
        url: str,
        data: Optional[bytes] = None,
        referer: Optional[str] = None,
    ) -> str:
        headers = {"User-Agent": SITE_USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(url, data=data, headers=headers)
        with self._opener.open(req, timeout=self._timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def login(self) -> None:
        payload = urllib.parse.urlencode(
            {
                "user_id": self._user_id,
                "user_pwd": self._password,
                "login_target_home": "0",
            }
        ).encode("utf-8")
        self._open(
            LIBRARY_LOGIN_POST_URL, data=payload, referer=LIBRARY_LOGIN_PAGE_URL
        )
        self._logged_in = True
        logger.info("Library site login submitted.")

    def _load_loan_page(
        self,
        url: str,
        data: Optional[bytes] = None,
        referer: Optional[str] = None,
    ) -> str:
        html = self._open(url, data=data, referer=referer)
        if _looks_like_loan_page(html):
            return html

        # Session missing/expired: log in once and replay the same request.
        logger.info("Loan page requires login; re-authenticating.")
        self.login()
        html = self._open(url, data=data, referer=referer)
        if not _looks_like_loan_page(html):
            self._logged_in = False
            raise LibraryAuthError(
                "사이트 로그인에 실패했습니다. 아이디/비밀번호를 확인해주세요."
            )
        return html

    def fetch_active_loans(self) -> list[MyLoan]:
        """Return every currently borrowed row across all list pages."""
        if not self._logged_in:
            self.login()

        html = self._load_loan_page(LIBRARY_LOANS_URL, referer=LIBRARY_LOGIN_PAGE_URL)
        rows, max_page = parse_loan_page(html)
        fields = _loan_form_fields(html)

        seen = {row.toy_id for row in rows}
        page = 2
        while fields and page <= min(max_page, LOAN_PAGE_MAX_PAGES):
            data = dict(fields)
            data["board"] = "list"
            data["page"] = str(page)
            data["sch_st"] = ""
            body = urllib.parse.urlencode(data).encode("utf-8")
            page_html = self._load_loan_page(
                SEARCH_URL, data=body, referer=LIBRARY_LOANS_URL
            )
            page_rows, page_max = parse_loan_page(page_html)
            max_page = max(max_page, page_max)
            fresh = [row for row in page_rows if row.toy_id not in seen]
            if not fresh:
                break
            seen.update(row.toy_id for row in fresh)
            rows.extend(fresh)
            page += 1

        if max_page > LOAN_PAGE_MAX_PAGES:
            logger.warning(
                "Loan list has %d pages; only the first %d were read.",
                max_page,
                LOAN_PAGE_MAX_PAGES,
            )
        active = [row for row in rows if row.active]
        logger.info("Library loans: %d rows, %d active", len(rows), len(active))
        return active


_LIBRARY_LOCK = asyncio.Lock()
_LIBRARY_SITE: Optional[LibrarySite] = None
_LIBRARY_SITE_CREDS: Optional[tuple[str, str]] = None
_LIBRARY_CACHE: Optional[tuple[float, list[MyLoan]]] = None
_LIBRARY_BACKOFF_UNTIL = 0.0
_LIBRARY_AUTH_FAILURES = 0


def reset_library_session() -> None:
    """Forget the cached session, loans and backoff state."""
    global _LIBRARY_SITE, _LIBRARY_SITE_CREDS, _LIBRARY_CACHE
    global _LIBRARY_BACKOFF_UNTIL, _LIBRARY_AUTH_FAILURES
    _LIBRARY_SITE = None
    _LIBRARY_SITE_CREDS = None
    _LIBRARY_CACHE = None
    _LIBRARY_BACKOFF_UNTIL = 0.0
    _LIBRARY_AUTH_FAILURES = 0


async def get_my_loans(
    user_id: str,
    password: str,
    *,
    force: bool = False,
    timeout: float = 20.0,
) -> list[MyLoan]:
    """Fetch the signed-in member's current loans (cached for a few seconds)."""
    global _LIBRARY_SITE, _LIBRARY_SITE_CREDS, _LIBRARY_CACHE
    global _LIBRARY_BACKOFF_UNTIL, _LIBRARY_AUTH_FAILURES

    if not user_id or not password:
        raise LibraryUnavailable("사이트 계정이 설정되지 않았습니다.")

    async with _LIBRARY_LOCK:
        now = time.monotonic()
        if (
            _LIBRARY_CACHE
            and not force
            and now - _LIBRARY_CACHE[0] < LOAN_CACHE_TTL_SECONDS
        ):
            return list(_LIBRARY_CACHE[1])
        if now < _LIBRARY_BACKOFF_UNTIL:
            raise LibraryUnavailable("사이트 로그인 실패로 잠시 조회를 쉬고 있습니다.")

        creds = (user_id, password)
        if _LIBRARY_SITE is None or _LIBRARY_SITE_CREDS != creds:
            _LIBRARY_SITE = LibrarySite(user_id, password, timeout=timeout)
            _LIBRARY_SITE_CREDS = creds

        try:
            loans = await asyncio.to_thread(_LIBRARY_SITE.fetch_active_loans)
        except LibraryAuthError as e:
            _LIBRARY_AUTH_FAILURES += 1
            index = min(_LIBRARY_AUTH_FAILURES - 1, len(LOAN_AUTH_BACKOFF_SECONDS) - 1)
            wait = LOAN_AUTH_BACKOFF_SECONDS[index]
            _LIBRARY_BACKOFF_UNTIL = time.monotonic() + wait
            _LIBRARY_SITE = None
            _LIBRARY_CACHE = None
            logger.warning(
                "Library login failed (%d in a row); retrying in %ds.",
                _LIBRARY_AUTH_FAILURES,
                wait,
            )
            raise
        except Exception as e:
            _LIBRARY_BACKOFF_UNTIL = time.monotonic() + LOAN_NETWORK_BACKOFF_SECONDS
            _LIBRARY_CACHE = None
            logger.warning("Library loan fetch failed: %s", e)
            raise LibraryUnavailable(
                "사이트 대여현황을 불러오지 못했습니다."
            ) from e

        _LIBRARY_AUTH_FAILURES = 0
        _LIBRARY_CACHE = (time.monotonic(), loans)
        return list(loans)

