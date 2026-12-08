"""Crawler module for Jongno Childcare Toy Library (종로구육아종합지원센터 장난감도서관)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, timedelta
import logging
import re
import ssl
import time
from typing import Optional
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

