"""Crawler module for Jongno Childcare Toy Library (종로구육아종합지원센터 장난감도서관)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import ssl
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


@dataclass
class ToySearchResult:
    toy_id: str
    name: str
    status: str
    is_available: bool
    branch: Optional[str] = None


def _fetch_toy_sync(toy_id: str, timeout: float = 15.0) -> Optional[ToyInfo]:
    """Synchronous fetch and parse of a toy's detail page by its unique ID."""
    clean_id = toy_id.strip().upper()
    if not clean_id:
        return None

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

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
    )


def _check_branch_for_toy_sync(
    branch_query: str,
    branch_label: str,
    toy_id: str,
    toy_name: str,
    timeout: float = 10.0,
) -> Optional[str]:
    """Check if a specific branch search contains this toy."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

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


async def get_toy_info(toy_id: str, timeout: float = 15.0) -> Optional[ToyInfo]:
    """Asynchronously fetch and parse toy information by its ID, including branch resolution."""
    info = await asyncio.to_thread(_fetch_toy_sync, toy_id, timeout)
    if not info:
        return None
    info.branch = await resolve_branch(info.toy_id, info.name, timeout)
    return info


def _search_branch_sync(
    branch_query: str,
    branch_label: str,
    query: str,
    timeout: float = 15.0,
) -> list[ToySearchResult]:
    """Search toys within a specific branch."""
    clean_query = query.strip()
    if not clean_query:
        return []

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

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
        logger.error("Failed to search toys in %s with query %s: %s", branch_label, clean_query, e)
        return []

    lists = re.findall(r'<dl class="toySR_list">(.*?)</dl>', html, re.DOTALL)
    results: list[ToySearchResult] = []
    for item in lists:
        m_view = re.search(r"boardView\('([^']+)'\)", item)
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
    return results


async def search_toys(query: str, timeout: float = 15.0) -> list[ToySearchResult]:
    """Asynchronously search toys across all branches (명륜점, 창신점, 옥인점)."""
    tasks = [
        asyncio.to_thread(_search_branch_sync, b_q, b_l, query, timeout)
        for b_q, b_l in BRANCH_LIST
    ]
    results = await asyncio.gather(*tasks)
    combined: list[ToySearchResult] = []
    for r in results:
        combined.extend(r)
    return combined

