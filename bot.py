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
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import sys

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
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from crawler import ToyInfo, ToySearchResult, get_toy_info, search_toys
from storage import ToyStore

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

RESERVATION_URL = "https://www.jnccic.or.kr/main/main.php?categoryid=04&menuid=01&groupid=02"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [
            KeyboardButton("!상태"),
            KeyboardButton("!주기"),
            KeyboardButton("!삭제"),
            KeyboardButton("!도움말"),
        ]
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


def _format_toy_details(info: ToyInfo, interval_minutes: int) -> str:
    """Format toy information into a clear, readable message."""
    status_emoji = "🟢" if info.is_available else "🔴"
    lines = [
        "📦 <b>물품 정보</b>",
        f"• <b>물품명</b>: {info.name}",
        f"• <b>고유번호</b>: <code>{info.toy_id}</code>",
    ]
    if info.branch:
        lines.append(f"• <b>지점</b>: 🏠 <b>{info.branch}</b>")
    if info.category:
        lines.append(f"• <b>분류</b>: {info.category}")
    if info.age_group:
        lines.append(f"• <b>연령</b>: {info.age_group}")
    if info.pickup_method:
        lines.append(f"• <b>수령방법</b>: {info.pickup_method}")
    lines.append(f"• <b>현재상태</b>: {status_emoji} <b>{info.status_text}</b>")
    lines.append(f"• <b>감시주기</b>: {_format_interval(interval_minutes)}마다 확인")
    return "\n".join(lines)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    text = (
        "👋 <b>종로구 장난감도서관 대여 감시 봇</b>입니다.\n\n"
        "원하는 장난감의 물품명이나 고유번호를 등록하면 <b>대여가능</b>으로 변경되는 즉시 알림을 드립니다!\n\n"
        "<b>📌 명령어 안내</b>\n"
        "• <code>/추가 &lt;물품명 또는 고유번호&gt;</code> : 감시할 장난감 추가 (예: <code>/추가 아가보행기1</code> 또는 <code>/추가 JR02269</code>)\n"
        "• <code>/검색 &lt;물품명&gt;</code> : 도서관 장난감 검색 및 대여 가능 여부 확인 (예: <code>/검색 보행기</code>)\n"
        "• <code>/목록</code> : 현재 감시 중인 장난감 목록 조회\n"
        "• <code>/상태</code> : 등록된 장난감 실시간 상태 즉시 확인\n"
        "• <code>/주기 &lt;분&gt;</code> : 감시 주기 변경 (예: <code>/주기 120</code>, 기본 2시간)\n"
        "• <code>/삭제 &lt;고유번호&gt;</code> : 감시 목록에서 삭제 (예: <code>/삭제 JR02269</code>)\n"
        "• <code>/도움말</code> : 사용법 다시 보기\n\n"
        "💡 <i>명령어는 <code>!추가</code>, <code>!검색</code>, <code>!목록</code> 형태로도 사용 가능합니다.</i>"
    )
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=MAIN_KEYBOARD)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return

    # Extract argument
    args = context.args or []
    if not args:
        raw_text = (msg.text or "").strip()
        parts = raw_text.split()
        if len(parts) >= 2:
            args = parts[1:]
        else:
            await msg.reply_text(
                "사용법: <code>/추가 &lt;물품명 또는 고유번호&gt;</code>\n"
                "예시 1: <code>/추가 JR02269</code> (고유번호)\n"
                "예시 2: <code>/추가 아가보행기1</code> (물품명)",
                parse_mode=ParseMode.HTML,
            )
            return

    query = " ".join(args).strip()
    await msg.reply_text(f"🔍 '<code>{query}</code>' 정보를 확인 중입니다...", parse_mode=ParseMode.HTML)

    # 1. Check if direct toy ID lookup works (e.g. JR02269)
    info = await get_toy_info(query)

    # 2. If not found by direct ID, search by toy name
    if not info:
        results = await search_toys(query)
        if not results:
            await msg.reply_text(
                f"❌ '<b>{query}</b>'에 해당하는 물품 또는 고유번호를 찾을 수 없습니다.\n"
                "물품명이나 고유번호(예: <code>JR02269</code>)를 다시 확인해주세요.",
                parse_mode=ParseMode.HTML,
            )
            return

        norm_query = query.replace(" ", "").lower()
        exact_matches = [
            r for r in results if r.name.replace(" ", "").lower() == norm_query
        ]

        target_id: str | None = None
        if len(results) == 1:
            target_id = results[0].toy_id
        elif len(exact_matches) == 1:
            target_id = exact_matches[0].toy_id
        else:
            # Multiple results found - list them so user can pick
            lines = [
                f"🔍 '<b>{query}</b>' 검색 결과 <b>{len(results)}건</b>이 발견되었습니다.\n"
                "아래 목록에서 등록을 원하는 물품의 명령어를 눌러주세요:\n"
            ]
            for i, r in enumerate(results[:10], start=1):
                status_emoji = "🟢" if r.is_available else "🔴"
                branch_tag = f" | 🏠 <b>{r.branch}</b>" if r.branch else ""
                lines.append(
                    f"{i}. <b>{r.name}</b> (<code>{r.toy_id}</code>){branch_tag}\n"
                    f"   상태: {status_emoji} {r.status}\n"
                    f"   👉 <code>/추가 {r.toy_id}</code>\n"
                )
            if len(results) > 10:
                lines.append(f"<i>(총 {len(results)}건 중 상위 10건 표시. 더 정확한 물품명을 입력하시면 바로 등록됩니다)</i>\n")
            lines.append(f"🔗 <a href='{RESERVATION_URL}'>장난감도서관 예약 페이지</a>")
            await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return

        info = await get_toy_info(target_id)
        if not info:
            await msg.reply_text("❌ 물품 상세 정보를 불러오지 못했습니다. 잠시 후 다시 시도해주세요.")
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
    if info.is_available:
        reply_msg += (
            f"🎉 <b>현재 바로 대여 가능합니다!</b>\n"
            f"🔗 <a href='{RESERVATION_URL}'>예약 페이지 바로가기</a>"
        )
    else:
        reply_msg += "🔔 대여가능으로 변경되는 즉시 이 채팅방으로 알림을 보내드립니다."

    await msg.reply_text(reply_msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Search toys by keyword and show list with /추가 commands."""
    msg = update.effective_message
    if not msg:
        return

    args = context.args or []
    if not args:
        raw_text = (msg.text or "").strip()
        parts = raw_text.split()
        if len(parts) >= 2:
            args = parts[1:]
        else:
            await msg.reply_text(
                "사용법: <code>/검색 &lt;물품명&gt;</code>\n"
                "예시: <code>/검색 보행기</code> 또는 <code>/검색 미끄럼틀</code>",
                parse_mode=ParseMode.HTML,
            )
            return

    query = " ".join(args).strip()
    await msg.reply_text(f"🔍 '<b>{query}</b>' 장난감을 검색 중입니다...", parse_mode=ParseMode.HTML)

    results = await search_toys(query)
    if not results:
        await msg.reply_text(
            f"❌ '<b>{query}</b>' 검색 결과가 없습니다.\n다른 단어로 다시 검색해보세요.",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = [
        f"🔍 '<b>{query}</b>' 검색 결과 <b>{len(results)}건</b>\n"
        "감시를 원하는 물품의 명령어를 누르면 등록됩니다:\n"
    ]
    for i, r in enumerate(results[:10], start=1):
        status_emoji = "🟢" if r.is_available else "🔴"
        branch_tag = f" | 🏠 <b>{r.branch}</b>" if r.branch else ""
        lines.append(
            f"{i}. <b>{r.name}</b> (<code>{r.toy_id}</code>){branch_tag}\n"
            f"   상태: {status_emoji} {r.status}\n"
            f"   👉 <code>/추가 {r.toy_id}</code>\n"
        )
    if len(results) > 10:
        lines.append(f"<i>(총 {len(results)}건 중 상위 10건 표시)</i>\n")
    lines.append(f"🔗 <a href='{RESERVATION_URL}'>장난감도서관 바로가기</a>")
    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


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
            f"🗑 <code>{toy_id}</code> 물품이 감시 목록에서 삭제되었습니다.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
    else:
        await msg.reply_text(
            f"⚠️ <code>{toy_id}</code>는 현재 감시 목록에 등록되어 있지 않습니다.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )


async def handle_toy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return

    data = query.data or ""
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
                f"🗑 <b>{toy_name}</b> (<code>{toy_id}</code>) 물품이 감시 목록에서 삭제되었습니다.",
                parse_mode=ParseMode.HTML,
            )
        else:
            await query.answer("이미 삭제된 물품입니다.", show_alert=True)
            await query.edit_message_text(f"⚠️ <code>{toy_id}</code> 물품을 찾을 수 없습니다.")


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
        branch_str = f" [{t.branch}]" if t.branch else ""
        lines.append(
            f"{i}. <b>{t.name}</b> (<code>{t.toy_id}</code>){branch_str}\n"
            f"   상태: {status_emoji} {t.last_status}\n"
            f"   확인: {t.last_checked_at or '확인중'}"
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

    await msg.reply_text(f"🔄 등록된 {len(toys)}개 물품의 실시간 상태를 조회 중입니다...", parse_mode=ParseMode.HTML)

    lines = ["📊 <b>실시간 상태 조회 결과</b>\n"]
    for t in toys:
        info = await get_toy_info(t.toy_id)
        if info:
            await STORE.update_toy_status(chat.id, info.toy_id, info.status_text, info.is_available)
            status_emoji = "🟢" if info.is_available else "🔴"
            branch_str = f" [{info.branch}]" if info.branch else ""
            lines.append(
                f"• <b>{info.name}</b> (<code>{info.toy_id}</code>){branch_str}\n"
                f"  상태: {status_emoji} <b>{info.status_text}</b>"
            )
        else:
            branch_str = f" [{t.branch}]" if t.branch else ""
            lines.append(
                f"• <b>{t.name}</b> (<code>{t.toy_id}</code>){branch_str}\n"
                f"  상태: ⚠️ 조회 실패"
            )

    lines.append(f"\n🔗 <a href='{RESERVATION_URL}'>예약 페이지 열기</a>")
    await msg.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=MAIN_KEYBOARD,
    )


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
    elif cmd in ("도움말", "help", "시작"):
        await cmd_help(update, context)


async def monitor_worker(application: Application) -> None:
    """Background loop checking toy status periodically."""
    logger.info("Background monitor worker started.")
    last_run_per_chat: dict[int, float] = {}

    while True:
        try:
            now = datetime.now().timestamp()
            all_toys = await STORE.get_all_toys()

            if all_toys:
                # Group toys by chat_id
                toys_by_chat: dict[int, list] = {}
                for toy in all_toys:
                    toys_by_chat.setdefault(toy.chat_id, []).append(toy)

                for chat_id, chat_toys in toys_by_chat.items():
                    interval_min = await STORE.get_interval(chat_id, DEFAULT_INTERVAL_MINUTES)
                    interval_sec = interval_min * 60

                    last_run = last_run_per_chat.get(chat_id, 0)
                    if now - last_run < interval_sec:
                        continue

                    last_run_per_chat[chat_id] = now
                    logger.info("Checking %d toys for chat %d (interval: %dm)", len(chat_toys), chat_id, interval_min)

                    for toy in chat_toys:
                        try:
                            info = await get_toy_info(toy.toy_id)
                            if not info:
                                continue

                            # Check if became available (was False -> now True)
                            if not toy.is_available and info.is_available:
                                logger.info("TOY AVAILABLE! Chat: %d, Toy: %s (%s)", chat_id, toy.toy_id, toy.name)
                                branch_header = f" [{info.branch}]" if info.branch else ""
                                branch_line = f"• <b>지점</b>: 🏠 <b>{info.branch}</b>\n" if info.branch else ""
                                alert_text = (
                                    f"🎉 <b>[대여 가능 알림!]</b>\n\n"
                                    f"기다리시던 <b>{info.name}</b> (<code>{info.toy_id}</code>){branch_header}의 대여가 가능해졌습니다!\n\n"
                                    f"{branch_line}"
                                    f"• <b>현재상태</b>: 🟢 <b>{info.status_text}</b>\n"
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
                                    logger.error("Failed to send alert to chat %d: %s", chat_id, send_err)

                            # Update database with current status
                            await STORE.update_toy_status(
                                chat_id=chat_id,
                                toy_id=info.toy_id,
                                last_status=info.status_text,
                                is_available=info.is_available,
                            )
                        except Exception as toy_err:
                            logger.error("Error checking toy %s: %s", toy.toy_id, toy_err)

            # Sleep 15 seconds between dispatch checks
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            logger.info("Monitor worker cancelled.")
            break
        except Exception as e:
            logger.error("Unexpected error in monitor worker: %s", e, exc_info=True)
            await asyncio.sleep(30)


async def post_init(application: Application) -> None:
    """Initialize background tasks and bot commands after application is built."""
    commands = [
        BotCommand("start", "도움말 및 하단 버튼 활성화"),
        BotCommand("status", "실시간 대여 상태 조회"),
        BotCommand("list", "감시 중인 물품 목록"),
        BotCommand("search", "장난감 검색"),
        BotCommand("interval", "감시 주기 확인 및 변경"),
        BotCommand("del", "물품 삭제"),
    ]
    try:
        await application.bot.set_my_commands(commands)
    except Exception:
        logger.exception("Could not set bot commands")

    loop = asyncio.get_running_loop()
    application.bot_data["monitor_task"] = loop.create_task(monitor_worker(application))


async def post_shutdown(application: Application) -> None:
    """Cancel background tasks during shutdown."""
    task = application.bot_data.get("monitor_task")
    if task:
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
    app.add_handler(CallbackQueryHandler(handle_toy_callback))

    # Support Korean commands with '/' or '!' prefix (e.g. /추가, !추가, /목록, !목록, /상태, !상태 등)
    app.add_handler(
        MessageHandler(
            filters.TEXT & filters.Regex(r"^[/!][가-힣]"),
            handle_korean_commands,
        )
    )

    logger.info("Starting toy notifier bot...")
    app.run_polling()


if __name__ == "__main__":
    main()
