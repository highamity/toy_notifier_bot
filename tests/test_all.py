"""Comprehensive test suite for toy_notifier_bot."""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
import sys
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot
from bot import (
    _format_toy_details,
    cmd_add,
    cmd_help,
    cmd_interval,
    cmd_list,
    cmd_remove,
    cmd_start,
    cmd_status,
    handle_detail,
    handle_korean_commands,
    handle_plain_text_search,
    handle_search_page,
)
import crawler
from crawler import (
    BranchSearchPage,
    ChildroomDay,
    ChildroomSlot,
    MyLoan,
    ToyInfo,
    ToySearchResult,
    _parse_childroom_slot,
    get_toy_info,
)
from storage import ToyStore


class TestToyNotifier(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.test_db = Path(__file__).resolve().parent / "test_suite.db"
        if self.test_db.exists():
            self.test_db.unlink()
        self.store = ToyStore(self.test_db)
        # Patch bot.STORE to use test db
        self._orig_store = bot.STORE
        bot.STORE = self.store
        self._orig_username = bot.BOT_USERNAME
        bot.BOT_USERNAME = "test_bot"
        self._orig_library = (
            bot.LIBRARY_ID,
            bot.LIBRARY_PW,
            bot.LIBRARY_SYNC_SCOPE,
            bot.LIBRARY_SYNC_CHAT_IDS,
        )
        bot.LIBRARY_ID = ""
        bot.LIBRARY_PW = ""
        bot.LIBRARY_SYNC_SCOPE = "group"
        bot.LIBRARY_SYNC_CHAT_IDS = set()
        crawler.reset_library_session()
        bot.LAST_AUTO_SEARCH.clear()
        bot.INFO_CACHE.clear()
        bot.BORROWED_LOCKS.clear()

    async def asyncTearDown(self):
        bot.STORE = self._orig_store
        bot.BOT_USERNAME = self._orig_username
        (
            bot.LIBRARY_ID,
            bot.LIBRARY_PW,
            bot.LIBRARY_SYNC_SCOPE,
            bot.LIBRARY_SYNC_CHAT_IDS,
        ) = self._orig_library
        crawler.reset_library_session()
        if self.test_db.exists():
            self.test_db.unlink()

    async def test_crawler_valid_toy(self):
        """Test crawling actual website for 아가보행기1 (JR02269)."""
        info = await get_toy_info("JR02269")
        self.assertIsNotNone(info)
        self.assertEqual(info.toy_id, "JR02269")
        self.assertIn("보행기", info.name)
        self.assertEqual(info.branch, "명륜점")
        if not info.is_available:
            self.assertIn("대여중", info.status_text)
        self.assertIsNotNone(info.category)
        self.assertIsNotNone(info.age_group)
        self.assertIsNotNone(info.image_url)

    async def test_crawler_invalid_toy(self):
        """Test crawling invalid toy ID returns None."""
        info = await get_toy_info("NONEXISTENT_99999")
        self.assertIsNone(info)

    async def test_storage_lifecycle(self):
        """Test SQLite storage CRUD operations and settings."""
        chat_id = 987654321

        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 0)

        # Add toy
        await self.store.add_toy(chat_id, "JR02269", "아가보행기1", "명륜점", "대여중 (2026-09-29 반납예정)", False)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].toy_id, "JR02269")
        self.assertEqual(items[0].name, "아가보행기1")
        self.assertEqual(items[0].branch, "명륜점")
        self.assertFalse(items[0].is_available)

        # Interval settings
        self.assertEqual(await self.store.get_interval(chat_id), 120)
        await self.store.set_interval(chat_id, 3)
        self.assertEqual(await self.store.get_interval(chat_id), 3)

        # Update status to available
        await self.store.update_toy_status(chat_id, "JR02269", "대여가능", True)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertTrue(items[0].is_available)
        self.assertEqual(items[0].last_status, "대여가능")

        # Remove toy
        removed = await self.store.remove_toy(chat_id, "JR02269")
        self.assertTrue(removed)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 0)

    def test_format_toy_details(self):
        """Test formatting of toy details message."""
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=False,
            status_text="대여중 (2026-09-29 반납예정)",
            return_date="2026-09-29",
            category="장난감 - 승용/대형",
            age_group="6개월 이상",
            pickup_method="방문대여가능",
        )
        msg = _format_toy_details(info, 120)
        self.assertIn("아가보행기1", msg)
        self.assertIn("JR02269", msg)
        self.assertIn("명륜점", msg)
        self.assertIn("대여중 (2026-09-29 반납예정)", msg)
        self.assertIn("2시간마다 확인", msg)

    async def test_bot_commands(self):
        """Test bot command handlers using mock updates."""
        chat_id = 112233
        notice = AsyncMock()
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        update.effective_message.text = "/start"

        context = MagicMock()
        context.args = []

        # 1. /start
        await cmd_start(update, context)
        update.effective_message.reply_text.assert_called()
        self.assertIn("종로구", update.effective_message.reply_text.call_args[0][0])

        # 2. /추가 JR02269
        context.args = ["JR02269"]
        await cmd_add(update, context)
        last_reply = notice.edit_text.call_args[0][0]
        self.assertIn("정상적으로 등록되었습니다", last_reply)
        self.assertIn("아가보행기1", last_reply)

        # Check in DB
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].toy_id, "JR02269")

        # 3. /목록
        context.args = []
        await cmd_list(update, context)
        list_reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("아가보행기1", list_reply)
        self.assertIn("JR02269", list_reply)

        # 4. /주기 5
        context.args = ["5"]
        await cmd_interval(update, context)
        int_reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("5분", int_reply)
        self.assertEqual(await self.store.get_interval(chat_id), 5)

        # 5. /삭제 JR02269
        context.args = ["JR02269"]
        await cmd_remove(update, context)
        del_reply = update.effective_message.reply_text.call_args[0][0]
        self.assertIn("삭제되었습니다", del_reply)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 0)

        # 6. Korean slash command: /추가 JR02269
        update.effective_message.text = "/추가 JR02269"
        context.args = []
        await handle_korean_commands(update, context)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].toy_id, "JR02269")

        # 7. Exclamation command: !삭제 JR02269
        update.effective_message.text = "!삭제 JR02269"
        await handle_korean_commands(update, context)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 0)

        # 8. Add by exact product name: /추가 아가보행기1
        update.effective_message.text = "/추가 아가보행기1"
        await handle_korean_commands(update, context)
        items = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].toy_id, "JR02269")

        # 9. Search command: /검색 보행기
        update.effective_message.text = "/검색 보행기"
        await handle_korean_commands(update, context)
        search_reply = notice.edit_text.call_args[0][0]
        self.assertIn("검색 결과", search_reply)
        self.assertIn("아가보행기", search_reply)

    # ------------------------------------------------------------------
    # Pagination / detail view
    # ------------------------------------------------------------------

    @staticmethod
    def _fake_page(branch: str, start: int, count: int, total: int) -> BranchSearchPage:
        results = [
            ToySearchResult(
                toy_id=f"{branch}-{start + i}",
                name=f"장난감 {start + i}",
                status="대여중",
                is_available=False,
                branch=branch,
            )
            for i in range(count)
        ]
        return BranchSearchPage(branch=branch, results=results, total=total, page=1)

    def test_search_pagination_helpers(self):
        pages = [
            self._fake_page("명륜점", 1, 10, 43),
            self._fake_page("창신점", 1, 10, 33),
            self._fake_page("옥인점", 1, 10, 30),
        ]
        session = bot.SearchSession(
            token="abcd1234", chat_id=1, query="퍼즐", created_at=time.monotonic()
        )
        for page in pages:
            session.branch_total[page.branch] = page.total
            session.branch_next[page.branch] = 2
        session.results = bot._dedupe(bot._interleave(pages))

        self.assertEqual(len(session.results), 30)
        self.assertEqual(bot._total_pages(session), 11)
        self.assertEqual(
            [session.results[i].branch for i in range(3)],
            ["명륜점", "창신점", "옥인점"],
        )

        text = bot._render_search_page(session, 1)
        self.assertIn("106건", text)
        self.assertIn("1/11 페이지", text)
        self.assertEqual(text.count("상태: "), 10)
        self.assertIn('href="https://t.me/test_bot?start=d_abcd1234_', text)
        self.assertIn("📄 상세</a>", text)

        keyboard = bot._search_keyboard(session, 1)
        callbacks = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertIn("sp:abcd1234:2", callbacks)
        self.assertNotIn("sp:abcd1234:0", callbacks)
        self.assertFalse(any(cb and cb.startswith("dt:") for cb in callbacks))

        last_keyboard = bot._search_keyboard(session, 11)
        last_callbacks = [b.callback_data for row in last_keyboard.inline_keyboard for b in row]
        self.assertIn("sp:abcd1234:10", last_callbacks)
        self.assertNotIn("sp:abcd1234:12", last_callbacks)

    def test_search_render_escapes_html(self):
        session = bot.SearchSession(
            token="esc", chat_id=1, query="<b>&", created_at=time.monotonic()
        )
        session.branch_total["명륜점"] = 1
        session.results = [
            ToySearchResult("A&B", "<script>&", "대여중 & 대기", False, "명륜점")
        ]
        text = bot._render_search_page(session, 1)
        self.assertIn("&lt;script&gt;&amp;", text)
        self.assertNotIn("<script>", text)
        self.assertIn("A&amp;B", text)

    async def test_search_page_callback(self):
        session = bot.SearchSession(
            token="tok12345", chat_id=777, query="퍼즐", created_at=time.monotonic()
        )
        for branch in ("명륜점", "창신점", "옥인점"):
            session.branch_total[branch] = 40
            session.branch_next[branch] = 2
        session.results = [
            ToySearchResult(f"T{i:03d}", f"장난감 {i}", "대여중", False, "명륜점")
            for i in range(1, 11)
        ]
        bot.SEARCH_SESSIONS[session.token] = session
        self.addCleanup(bot.SEARCH_SESSIONS.pop, session.token, None)

        async def fake_page(branch_query, branch_label, query, page=1, timeout=15.0):
            start = (page - 1) * 10 + 1
            results = [
                ToySearchResult(
                    toy_id=f"{branch_label}-{start + i}",
                    name=f"추가 {start + i}",
                    status="대여중",
                    is_available=False,
                    branch=branch_label,
                )
                for i in range(10)
            ]
            return BranchSearchPage(branch_label, results, 40, page)

        callback = MagicMock()
        callback.data = "sp:tok12345:2"
        callback.message.chat_id = 777
        callback.answer = AsyncMock()
        callback.edit_message_text = AsyncMock()
        update = MagicMock()
        update.callback_query = callback

        with patch.object(bot, "search_branch_page", side_effect=fake_page):
            await handle_search_page(update, MagicMock())

        callback.answer.assert_awaited()
        callback.edit_message_text.assert_awaited()
        text = callback.edit_message_text.call_args[0][0]
        self.assertIn("2/12 페이지", text)
        self.assertIn("추가 11", text)

    async def test_search_page_callback_expired(self):
        callback = MagicMock()
        callback.data = "sp:missing:2"
        callback.message.chat_id = 777
        callback.answer = AsyncMock()
        callback.edit_message_text = AsyncMock()
        update = MagicMock()
        update.callback_query = callback

        await handle_search_page(update, MagicMock())

        callback.answer.assert_awaited()
        self.assertTrue(callback.answer.call_args.kwargs.get("show_alert"))
        callback.edit_message_text.assert_not_awaited()

    async def test_detail_callback_sends_photo(self):
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=False,
            status_text="대여중 (2026-12-22 반납예정)",
            branch="명륜점",
            category="장난감 - 승용/대형",
            age_group="6개월 이상",
            pickup_method="방문대여가능",
            image_url="https://example.com/toy.jpg",
        )
        bot.DETAIL_CACHE.clear()

        callback = MagicMock()
        callback.data = "dt:JR02269"
        callback.answer = AsyncMock()
        callback.message.reply_photo = AsyncMock()
        callback.message.reply_text = AsyncMock()
        update = MagicMock()
        update.callback_query = callback

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"image-bytes")
        ):
            await handle_detail(update, MagicMock())

        callback.message.reply_photo.assert_awaited()
        kwargs = callback.message.reply_photo.call_args.kwargs
        self.assertEqual(kwargs["photo"], b"image-bytes")
        self.assertIn("아가보행기1", kwargs["caption"])
        self.assertIn("명륜점", kwargs["caption"])
        self.assertIn("대여중", kwargs["caption"])
        callback.message.reply_text.assert_not_awaited()

    async def test_detail_callback_falls_back_to_text(self):
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=True,
            status_text="대여가능",
            branch="명륜점",
            image_url="https://example.com/toy.jpg",
        )
        bot.DETAIL_CACHE.clear()

        callback = MagicMock()
        callback.data = "dt:JR02269"
        callback.answer = AsyncMock()
        callback.message.reply_photo = AsyncMock()
        callback.message.reply_text = AsyncMock()
        update = MagicMock()
        update.callback_query = callback

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=None)
        ):
            await handle_detail(update, MagicMock())

        callback.message.reply_photo.assert_not_awaited()
        callback.message.reply_text.assert_awaited()
        self.assertIn("대여가능", callback.message.reply_text.call_args[0][0])

    async def test_start_deep_link_shows_detail(self):
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=False,
            status_text="대여중",
            branch="명륜점",
            image_url="https://example.com/toy.jpg",
        )
        bot.DETAIL_CACHE.clear()
        session = bot.SearchSession(
            token="deadbeef", chat_id=555, query="보행기", created_at=time.monotonic()
        )
        bot.SEARCH_SESSIONS[session.token] = session
        self.addCleanup(bot.SEARCH_SESSIONS.pop, session.token, None)

        update = MagicMock()
        update.effective_message.reply_photo = AsyncMock()
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = ["d_deadbeef_SlIwMjI2OQ"]

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"image-bytes")
        ):
            await cmd_start(update, context)

        update.effective_message.reply_photo.assert_awaited()
        caption = update.effective_message.reply_photo.call_args.kwargs["caption"]
        self.assertIn("아가보행기1", caption)
        self.assertIn("명륜점", caption)

    async def test_start_deep_link_expired(self):
        update = MagicMock()
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = ["d_missing_JR02269"]

        await cmd_start(update, context)

        update.effective_message.reply_text.assert_awaited()
        self.assertIn("만료", update.effective_message.reply_text.call_args[0][0])

    def test_detail_url_requires_username(self):
        original = bot.BOT_USERNAME
        try:
            bot.BOT_USERNAME = ""
            self.assertIsNone(bot._detail_url("tok", "JR02269"))
            bot.BOT_USERNAME = "my_bot"
            self.assertEqual(
                bot._detail_url("tok", "JR02269"),
                "https://t.me/my_bot?start=d_tok_SlIwMjI2OQ",
            )
        finally:
            bot.BOT_USERNAME = original

    def test_public_detail_url_uses_stateless_token(self):
        original = bot.BOT_USERNAME
        try:
            bot.BOT_USERNAME = "my_bot"
            self.assertEqual(
                bot._detail_url(bot.PUBLIC_DETAIL_TOKEN, "JR02269"),
                "https://t.me/my_bot?start=d_pub_SlIwMjI2OQ",
            )
        finally:
            bot.BOT_USERNAME = original

    async def test_start_public_deep_link_works_without_session(self):
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=False,
            status_text="대여중",
            branch="명륜점",
            image_url="https://example.com/toy.jpg",
        )
        bot.DETAIL_CACHE.clear()
        bot.SEARCH_SESSIONS.pop(bot.PUBLIC_DETAIL_TOKEN, None)

        update = MagicMock()
        update.effective_message.reply_photo = AsyncMock()
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = ["d_pub_SlIwMjI2OQ"]

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"image-bytes")
        ):
            await cmd_start(update, context)

        update.effective_message.reply_photo.assert_awaited()
        caption = update.effective_message.reply_photo.call_args.kwargs["caption"]
        self.assertIn("아가보행기1", caption)

    # ------------------------------------------------------------------
    # Plain-text auto search (1:1 chats)
    # ------------------------------------------------------------------

    @staticmethod
    def _plain_update(text: str, chat_type: str = "private", chat_id: int = 9001):
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_chat.type = chat_type
        update.effective_message.text = text
        notice = AsyncMock()
        update.notice = notice
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        update.effective_message.reply_photo = AsyncMock()
        return update

    async def test_plain_text_search_in_private_chat(self):
        async def fake_pages(query, page=1, timeout=15.0, branches=None):
            return [
                BranchSearchPage(
                    "명륜점",
                    [ToySearchResult("JR09999", "보행기", "대여가능", True, "명륜점")],
                    1,
                    1,
                )
            ]

        update = self._plain_update("보행기")
        with patch.object(bot, "search_toys_page", side_effect=fake_pages) as mock_search:
            await handle_plain_text_search(update, MagicMock())

        mock_search.assert_awaited()
        self.assertIn("검색 중", update.effective_message.reply_text.call_args[0][0])
        self.assertIn("검색 결과", update.notice.edit_text.call_args[0][0])

    async def test_plain_text_ignored_in_group(self):
        update = self._plain_update("보행기", chat_type="group")
        with patch.object(bot, "search_toys_page", AsyncMock()) as mock_search:
            await handle_plain_text_search(update, MagicMock())

        mock_search.assert_not_awaited()
        update.effective_message.reply_text.assert_not_awaited()

    async def test_plain_text_ignores_bang_commands(self):
        update = self._plain_update("!상태")
        with patch.object(bot, "search_toys_page", AsyncMock()) as mock_search:
            await handle_plain_text_search(update, MagicMock())

        mock_search.assert_not_awaited()
        update.effective_message.reply_text.assert_not_awaited()

    async def test_plain_text_cooldown(self):
        pages = [
            BranchSearchPage(
                "명륜점",
                [ToySearchResult("JR09999", "보행기", "대여가능", True, "명륜점")],
                1,
                1,
            )
        ]
        update = self._plain_update("보행기")
        with patch.object(
            bot, "search_toys_page", AsyncMock(return_value=pages)
        ) as mock_search:
            await handle_plain_text_search(update, MagicMock())
            await handle_plain_text_search(update, MagicMock())

        self.assertEqual(mock_search.await_count, 1)

    async def test_plain_text_toy_id_opens_detail(self):
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=True,
            status_text="대여가능",
            branch="명륜점",
            image_url="https://example.com/toy.jpg",
        )
        bot.DETAIL_CACHE.clear()
        update = self._plain_update("JR02269")

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"image-bytes")
        ), patch.object(bot, "search_toys_page", AsyncMock()) as mock_search:
            await handle_plain_text_search(update, MagicMock())

        mock_search.assert_not_awaited()
        update.effective_message.reply_photo.assert_awaited()
        self.assertIn(
            "아가보행기1",
            update.effective_message.reply_photo.call_args.kwargs["caption"],
        )

    async def test_plain_text_search_no_results(self):
        empty_pages = [
            BranchSearchPage("명륜점", [], 0, 1),
            BranchSearchPage("창신점", [], 0, 1),
            BranchSearchPage("옥인점", [], 0, 1),
        ]
        update = self._plain_update("없는장난감")

        with patch.object(bot, "search_toys_page", AsyncMock(return_value=empty_pages)):
            await handle_plain_text_search(update, MagicMock())

        self.assertIn("검색 결과가 없습니다", update.notice.edit_text.call_args[0][0])

    # ------------------------------------------------------------------
    # Borrowed toys / return-date reminders
    # ------------------------------------------------------------------

    def test_parse_due_date(self):
        today = date(2026, 9, 20)
        self.assertEqual(bot._parse_due_date("2026-09-29", today), date(2026, 9, 29))
        self.assertEqual(bot._parse_due_date("2026.09.29", today), date(2026, 9, 29))
        self.assertEqual(bot._parse_due_date("2026/09/29", today), date(2026, 9, 29))
        self.assertEqual(bot._parse_due_date("09-29", today), date(2026, 9, 29))
        # A past month/day rolls over to next year.
        self.assertEqual(bot._parse_due_date("01-05", today), date(2027, 1, 5))
        self.assertIsNone(bot._parse_due_date("nope", today))
        self.assertIsNone(bot._parse_due_date("02-30", today))
        self.assertIsNone(bot._parse_due_date("", today))

    def test_due_stage(self):
        self.assertEqual(bot._due_stage(7), "d7")
        self.assertEqual(bot._due_stage(3), "d3")
        self.assertEqual(bot._due_stage(1), "d1")
        self.assertEqual(bot._due_stage(0), "d0")
        self.assertEqual(bot._due_stage(-1), "overdue")
        self.assertEqual(bot._due_stage(-10), "overdue")
        self.assertIsNone(bot._due_stage(5))

    async def test_borrowed_storage_lifecycle(self):
        chat_id = 4242
        changed = await self.store.upsert_borrowed_toy(
            chat_id, "jr02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=False
        )
        self.assertTrue(changed)

        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual(len(toys), 1)
        toy = toys[0]
        self.assertEqual(toy.toy_id, "JR02269")
        self.assertEqual(toy.due_date, "2026-09-29")
        self.assertFalse(toy.due_manual)

        # Same site date keeps the notified stages.
        await self.store.mark_borrowed_notified(chat_id, "JR02269", "d7")
        changed = await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=None
        )
        self.assertFalse(changed)
        toy = (await self.store.get_borrowed_toys(chat_id))[0]
        self.assertIn("d7", toy.notified)

        # A manual date wins over later site refreshes and resets stages.
        changed = await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-10-05", manual_due=True
        )
        self.assertTrue(changed)
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=None
        )
        toy = (await self.store.get_borrowed_toys(chat_id))[0]
        self.assertEqual(toy.due_date, "2026-10-05")
        self.assertTrue(toy.due_manual)
        self.assertEqual(toy.notified, set())

        all_toys = await self.store.get_all_borrowed_toys()
        self.assertEqual(len(all_toys), 1)
        self.assertTrue(await self.store.remove_borrowed_toy(chat_id, "jr02269"))
        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])

    async def test_borrow_and_return_commands(self):
        chat_id = 5566
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=False,
            status_text="대여중 (2026-09-29 반납예정)",
            return_date="2026-09-29",
            image_url="https://example.com/toy.jpg",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 JR02269"
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()
        context = MagicMock()
        context.args = ["JR02269"]

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"img")
        ):
            await bot.cmd_borrow(update, context)

        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual(len(toys), 1)
        self.assertEqual(toys[0].due_date, "2026-09-29")
        self.assertFalse(toys[0].due_manual)
        update.effective_message.reply_photo.assert_awaited()
        caption = update.effective_message.reply_photo.call_args.kwargs["caption"]
        self.assertIn("아가보행기1", caption)
        self.assertIn("반납예정일", caption)

        # Manual due-date override.
        context.args = ["JR02269", "2026-10-05"]
        update.effective_message.text = "/빌림 JR02269 2026-10-05"
        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"img")
        ):
            await bot.cmd_borrow(update, context)

        toy = (await self.store.get_borrowed_toys(chat_id))[0]
        self.assertEqual(toy.due_date, "2026-10-05")
        self.assertTrue(toy.due_manual)

        # List (refreshes from the site first and edits the notice message).
        context.args = []
        update.effective_message.text = "/빌린목록"
        notice = AsyncMock()
        update.effective_message.reply_text.return_value = notice
        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)):
            await bot.cmd_borrowed(update, context)
        text = notice.edit_text.call_args[0][0]
        self.assertIn("아가보행기1", text)
        self.assertIn("반납일", text)
        self.assertIn("<code>/반납 JR02269</code>", text)
        self.assertIn("📄 상세", text)
        self.assertIn("start=d_pub_", text)

        # Return.
        context.args = ["JR02269"]
        update.effective_message.text = "/반납 JR02269"
        await bot.cmd_return(update, context)
        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])

    async def test_borrow_candidates_show_detail_link(self):
        chat_id = 6677
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 보행기"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = ["보행기"]

        results = [
            ToySearchResult("JR10", "보행기A", "대여중", False, "명륜점"),
            ToySearchResult("JR11", "보행기B", "대여중", False, "창신점"),
        ]
        with patch.object(bot, "get_toy_info", AsyncMock(return_value=None)), patch.object(
            bot, "search_toys", AsyncMock(return_value=results)
        ):
            await bot.cmd_borrow(update, context)

        text = notice.edit_text.call_args[0][0]
        self.assertIn("📄 상세", text)
        self.assertIn("start=d_pub_", text)
        self.assertIn("<code>/빌림 JR10</code>", text)

    async def test_borrowed_list_refreshes_and_drops_returned(self):
        chat_id = 5151
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=True
        )
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=True,
            status_text="대여가능",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌린목록"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = []

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)) as lookup:
            await bot.cmd_borrowed(update, context)

        lookup.assert_awaited_once()
        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])
        text = notice.edit_text.call_args[0][0]
        self.assertIn("반납 완료로 확인되어 제외", text)
        self.assertIn("빌린 장난감이 없습니다", text)

    async def test_borrowed_list_refresh_updates_due_date(self):
        chat_id = 5152
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=False
        )
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=False,
            status_text="대여중 (2026-10-02 반납예정)",
            return_date="2026-10-02",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌린목록"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = []

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)):
            await bot.cmd_borrowed(update, context)

        toy = (await self.store.get_borrowed_toys(chat_id))[0]
        self.assertEqual(toy.due_date, "2026-10-02")
        self.assertFalse(toy.due_manual)
        self.assertIn("2026-10-02", notice.edit_text.call_args[0][0])

    def test_borrowed_list_pages_split_long_lists(self):
        from storage import BorrowedToy

        toys = [
            BorrowedToy(
                chat_id=1,
                toy_id=f"JR{i:05d}",
                name=f"장난감{i}",
                branch="명륜점",
                due_date="2026-12-10",
                due_manual=False,
                notified_stages="",
                created_at="2026-12-01",
                updated_at="2026-12-01",
            )
            for i in range(80)
        ]
        pages = bot._borrowed_list_pages(toys, date(2026, 12, 6))
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page) <= 4096 for page in pages))
        self.assertIn(f"1/{len(pages)}", pages[0])
        self.assertIn(f"{len(pages)}/{len(pages)}", pages[-1])
        self.assertIn("/반납 JR00000", pages[0])

    def test_split_message_respects_limit(self):
        text = "\n".join(f"줄 {i} " + "가" * 100 for i in range(60))
        chunks = bot._split_message(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(
            all(len(chunk) <= bot.MESSAGE_CHUNK_LIMIT for chunk in chunks)
        )
        self.assertEqual("\n".join(chunks), text)

    async def test_finish_progress_edits_notice(self):
        notice = AsyncMock()
        msg = MagicMock()
        msg.reply_text = AsyncMock()

        await bot._finish_progress(notice, msg, "✅ 결과", reply_markup="MARK")

        notice.edit_text.assert_awaited_once()
        self.assertEqual(notice.edit_text.call_args[0][0], "✅ 결과")
        self.assertEqual(notice.edit_text.call_args.kwargs["reply_markup"], "MARK")
        msg.reply_text.assert_not_awaited()

    async def test_finish_progress_falls_back_to_new_message(self):
        notice = AsyncMock()
        notice.edit_text = AsyncMock(
            side_effect=Exception("message can't be edited")
        )
        msg = MagicMock()
        msg.reply_text = AsyncMock()

        await bot._finish_progress(notice, msg, "✅ 결과")

        msg.reply_text.assert_awaited_once()
        self.assertEqual(msg.reply_text.call_args[0][0], "✅ 결과")

    async def test_finish_progress_splits_long_result(self):
        notice = AsyncMock()
        msg = MagicMock()
        msg.reply_text = AsyncMock()
        text = "\n".join(f"줄 {i} " + "가" * 100 for i in range(60))

        await bot._finish_progress(
            notice, msg, text, reply_markup="MARK", keyboard_last=True
        )

        self.assertGreater(msg.reply_text.await_count, 0)
        self.assertIsNone(notice.edit_text.call_args.kwargs["reply_markup"])
        self.assertEqual(msg.reply_text.call_args.kwargs["reply_markup"], "MARK")
        rebuilt = "\n".join(
            [notice.edit_text.call_args[0][0]]
            + [call[0][0] for call in msg.reply_text.call_args_list]
        )
        self.assertEqual(rebuilt, text)

    async def test_borrow_photo_keeps_progress_notice(self):
        chat_id = 6061
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=False,
            status_text="대여중 (2026-09-29 반납예정)",
            return_date="2026-09-29",
            image_url="https://example.com/toy.jpg",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 JR02269"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        update.effective_message.reply_photo = AsyncMock()
        context = MagicMock()
        context.args = ["JR02269"]

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=b"img")
        ):
            await bot.cmd_borrow(update, context)

        update.effective_message.reply_photo.assert_awaited()
        notice.edit_text.assert_not_awaited()

    async def test_borrow_without_photo_edits_notice(self):
        chat_id = 6062
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=False,
            status_text="대여중 (2026-09-29 반납예정)",
            return_date="2026-09-29",
            image_url=None,
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 JR02269"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        update.effective_message.reply_photo = AsyncMock()
        context = MagicMock()
        context.args = ["JR02269"]

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)):
            await bot.cmd_borrow(update, context)

        update.effective_message.reply_photo.assert_not_awaited()
        self.assertIn("반납예정일", notice.edit_text.call_args[0][0])

    async def test_korean_borrow_routing(self):
        chat_id = 6060
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=False,
            status_text="대여중 (2026-09-29 반납예정)",
            return_date="2026-09-29",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 JR02269"
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()
        context = MagicMock()
        context.args = []

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)), patch.object(
            bot, "fetch_toy_image", AsyncMock(return_value=None)
        ):
            await handle_korean_commands(update, context)

        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual(len(toys), 1)
        self.assertEqual(toys[0].toy_id, "JR02269")

    async def test_borrow_rejects_available_toy(self):
        chat_id = 6677
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=True,
            status_text="대여가능",
            return_date=None,
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 JR02269"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = ["JR02269"]

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=info)):
            await bot.cmd_borrow(update, context)

        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])
        last_text = notice.edit_text.call_args[0][0]
        self.assertIn("대여중", last_text)

    async def test_send_due_reminders_sends_each_stage_once(self):
        chat_id = 7788
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=True
        )
        application = MagicMock()
        application.bot.send_message = AsyncMock()

        await bot._send_due_reminders(application, date(2026, 9, 22))
        await bot._send_due_reminders(application, date(2026, 9, 22))

        self.assertEqual(application.bot.send_message.await_count, 1)
        text = application.bot.send_message.call_args.kwargs["text"]
        self.assertIn("7일", text)
        toy = (await self.store.get_borrowed_toys(chat_id))[0]
        self.assertIn("d7", toy.notified)

        # D-6 is not a reminder day.
        application.bot.send_message.reset_mock()
        await bot._send_due_reminders(application, date(2026, 9, 23))
        application.bot.send_message.assert_not_awaited()

    async def test_send_due_reminders_does_not_hit_the_site(self):
        chat_id = 7789
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=True
        )
        application = MagicMock()
        application.bot.send_message = AsyncMock()

        with patch.object(bot, "get_toy_info", AsyncMock(return_value=None)) as lookup:
            await bot._send_due_reminders(application, date(2026, 9, 22))

        lookup.assert_not_awaited()
        application.bot.send_message.assert_awaited()

    async def test_check_borrowed_toys_auto_removes_available(self):
        chat_id = 8899
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=True
        )
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            branch="명륜점",
            is_available=True,
            status_text="대여가능",
            return_date=None,
        )
        application = MagicMock()
        application.bot.send_message = AsyncMock()

        await bot._check_borrowed_toys(application, chat_id, {"JR02269": info})

        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])
        self.assertIn("반납 완료", application.bot.send_message.call_args.kwargs["text"])

    async def test_check_borrowed_toys_keeps_toy_on_lookup_failure(self):
        chat_id = 9900
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=True
        )
        application = MagicMock()
        application.bot.send_message = AsyncMock()

        await bot._check_borrowed_toys(application, chat_id, {"JR02269": None})

        self.assertEqual(len(await self.store.get_borrowed_toys(chat_id)), 1)
        application.bot.send_message.assert_not_awaited()

    async def test_check_pass_dedupes_shared_toy_across_chats(self):
        info = ToyInfo(
            toy_id="JR02269",
            name="아가보행기1",
            is_available=True,
            status_text="대여가능",
        )
        for chat_id in (1001, 1002):
            await self.store.upsert_borrowed_toy(
                chat_id,
                "JR02269",
                "아가보행기1",
                "명륜점",
                "2026-09-29",
                manual_due=True,
            )
        application = MagicMock()
        application.bot.send_message = AsyncMock()

        with patch.object(
            bot, "get_toy_info", AsyncMock(return_value=info)
        ) as lookup:
            await bot._run_check_pass(application, {})

        self.assertEqual(lookup.await_count, 1)
        self.assertEqual(application.bot.send_message.await_count, 2)
        self.assertEqual(await self.store.get_borrowed_toys(1001), [])
        self.assertEqual(await self.store.get_borrowed_toys(1002), [])

    async def test_check_pass_respects_chat_interval(self):
        chat_id = 1003
        await self.store.upsert_borrowed_toy(
            chat_id, "JR02269", "아가보행기1", "명륜점", "2026-09-29", manual_due=True
        )
        await self.store.set_interval(chat_id, 60)
        application = MagicMock()
        application.bot.send_message = AsyncMock()
        last_run: dict[int, float] = {}

        with patch.object(
            bot, "get_toy_info", AsyncMock(return_value=None)
        ) as lookup:
            await bot._run_check_pass(application, last_run)
            self.assertEqual(lookup.await_count, 1)
            await bot._run_check_pass(application, last_run)

        self.assertEqual(lookup.await_count, 1)

    # ------------------------------------------------------------------
    # Site account sync (마이페이지 → 대여관리)
    # ------------------------------------------------------------------

    @staticmethod
    def _loan_fixture(name: str) -> str:
        path = Path(__file__).resolve().parent / "fixtures" / name
        return path.read_text(encoding="utf-8")

    def test_parse_loan_page(self):
        html = self._loan_fixture("loan_page1.html")
        loans, max_page = crawler.parse_loan_page(html)

        self.assertEqual(max_page, 2)
        self.assertEqual(
            [loan.toy_id for loan in loans],
            ["JR00001", "9780000000001", "JR00002", "JR00003"],
        )
        self.assertEqual(
            [loan.toy_id for loan in loans if loan.active], ["JR00001", "JR00002"]
        )
        first = loans[0]
        self.assertEqual(first.name, "테스트 장난감 하나")
        self.assertEqual(first.loan_date, "2026-11-01")
        self.assertEqual(first.due_date, "2026-12-20")
        self.assertIsNone(first.return_date)
        self.assertEqual(loans[1].return_date, "2026-10-10")
        self.assertFalse(loans[1].active)
        self.assertFalse(loans[3].active)  # cancelled request

    async def test_library_site_logs_in_and_reads_all_pages(self):
        page1 = self._loan_fixture("loan_page1.html")
        page2 = self._loan_fixture("loan_page2.html")
        requests: list[tuple[str, bytes | None]] = []

        class FakeSite(crawler.LibrarySite):
            def _open(self, url, data=None, referer=None):
                requests.append((url, data))
                if url == crawler.LIBRARY_LOGIN_POST_URL:
                    return "<html>login</html>"
                if data is not None:
                    return page2
                return page1

        site = FakeSite("tester", "secret")
        loans = site.fetch_active_loans()

        self.assertEqual(
            [loan.toy_id for loan in loans], ["JR00001", "JR00002", "JR00004"]
        )
        logins = [item for item in requests if item[0] == crawler.LIBRARY_LOGIN_POST_URL]
        self.assertEqual(len(logins), 1)
        form = urllib.parse.parse_qs((logins[0][1] or b"").decode())
        self.assertEqual(form["user_id"], ["tester"])
        self.assertEqual(form["user_pwd"], ["secret"])

        page_posts = [item for item in requests if item[0] == crawler.SEARCH_URL]
        self.assertEqual(len(page_posts), 1)
        body = (page_posts[0][1] or b"").decode()
        self.assertIn("board=list", body)
        self.assertIn("page=2", body)
        self.assertIn("boardtype=plend", body)

    async def test_library_site_relogins_on_expired_session(self):
        page1 = self._loan_fixture("loan_page1.html")
        signed_out = (
            '<script>location.href = "../main/main.php?categoryid=01&menuid=01&groupid=00";'
            "</script>"
        )
        calls = {"login": 0, "loan": 0}

        class FakeSite(crawler.LibrarySite):
            def _open(self, url, data=None, referer=None):
                if url == crawler.LIBRARY_LOGIN_POST_URL:
                    calls["login"] += 1
                    return "<html>ok</html>"
                calls["loan"] += 1
                return signed_out if calls["loan"] == 1 else page1

        site = FakeSite("tester", "secret")
        loans = site.fetch_active_loans()

        self.assertEqual(calls["login"], 2)  # initial login + one retry
        self.assertEqual(
            [loan.toy_id for loan in loans], ["JR00001", "JR00002"]
        )

    async def test_library_site_raises_auth_error_when_login_never_works(self):
        signed_out = (
            '<script>location.href = "../main/main.php?categoryid=01&menuid=01&groupid=00";'
            "</script>"
        )

        class FakeSite(crawler.LibrarySite):
            def _open(self, url, data=None, referer=None):
                return signed_out

        site = FakeSite("tester", "wrong")
        with self.assertRaises(crawler.LibraryAuthError):
            site.fetch_active_loans()

    async def test_get_my_loans_caches_and_backs_off(self):
        crawler.reset_library_session()
        loans = [MyLoan("JR00001", "테스트", active=True)]
        fake = MagicMock()
        fake.fetch_active_loans.return_value = loans
        with patch.object(crawler, "LibrarySite", return_value=fake):
            first = await crawler.get_my_loans("tester", "secret")
            second = await crawler.get_my_loans("tester", "secret")

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(fake.fetch_active_loans.call_count, 1)

        crawler.reset_library_session()
        failing = MagicMock()
        failing.fetch_active_loans.side_effect = crawler.LibraryAuthError("로그인 실패")
        with patch.object(crawler, "LibrarySite", return_value=failing):
            with self.assertRaises(crawler.LibraryAuthError):
                await crawler.get_my_loans("tester", "wrong")
            with self.assertRaises(crawler.LibraryUnavailable):
                await crawler.get_my_loans("tester", "wrong")

        # The backoff window prevents a second login attempt.
        self.assertEqual(failing.fetch_active_loans.call_count, 1)

    def test_library_sync_scope(self):
        bot.LIBRARY_ID = "tester"
        bot.LIBRARY_PW = "secret"
        bot.LIBRARY_SYNC_SCOPE = "group"
        self.assertTrue(bot._library_sync_enabled(-100))
        self.assertFalse(bot._library_sync_enabled(100))

        bot.LIBRARY_SYNC_SCOPE = "all"
        self.assertTrue(bot._library_sync_enabled(100))

        bot.LIBRARY_SYNC_SCOPE = "off"
        self.assertFalse(bot._library_sync_enabled(-100))

        bot.LIBRARY_SYNC_SCOPE = "group"
        bot.LIBRARY_SYNC_CHAT_IDS = {-100}
        self.assertTrue(bot._library_sync_enabled(-100))
        self.assertFalse(bot._library_sync_enabled(-200))

        bot.LIBRARY_PW = ""
        self.assertFalse(bot._library_sync_enabled(-100))

    async def test_sync_borrowed_toys_lifecycle(self):
        chat_id = -1000
        result = await self.store.sync_borrowed_toys(
            chat_id,
            [
                MyLoan("jr00001", "테스트 장난감 하나", due_date="2026-12-20", active=True),
                MyLoan("JR00002", "테스트 장난감 둘", active=True),
            ],
        )
        self.assertEqual(
            sorted(toy.toy_id for toy in result.added), ["JR00001", "JR00002"]
        )
        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual([toy.toy_id for toy in toys], ["JR00001", "JR00002"])
        self.assertTrue(all(toy.source == "site" for toy in toys))

        result = await self.store.sync_borrowed_toys(
            chat_id,
            [MyLoan("JR00002", "테스트 장난감 둘", due_date="2026-12-05", active=True)],
        )
        self.assertEqual([toy.toy_id for toy in result.removed], ["JR00001"])
        self.assertEqual([toy.toy_id for toy in result.updated], ["JR00002"])
        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual(len(toys), 1)
        self.assertEqual(toys[0].due_date, "2026-12-05")

        result = await self.store.sync_borrowed_toys(chat_id, [])
        self.assertEqual([toy.toy_id for toy in result.removed], ["JR00002"])
        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])

    async def test_sync_borrowed_toys_keeps_manual_entries(self):
        chat_id = -1001
        await self.store.upsert_borrowed_toy(
            chat_id, "JR00009", "직접 등록", "명륜점", "2026-12-09", manual_due=True
        )
        await self.store.upsert_borrowed_toy(
            chat_id, "JR00010", "사이트에 없음", "", "2026-12-11", manual_due=True
        )

        result = await self.store.sync_borrowed_toys(
            chat_id,
            [MyLoan("JR00009", "사이트 이름", due_date="2026-12-01", active=True)],
        )
        self.assertEqual(result.added, [])
        self.assertEqual(result.removed, [])

        toys = {toy.toy_id: toy for toy in await self.store.get_borrowed_toys(chat_id)}
        promoted = toys["JR00009"]
        self.assertEqual(promoted.source, "site")
        self.assertEqual(promoted.name, "사이트 이름")
        self.assertEqual(promoted.due_date, "2026-12-09")  # manual date wins
        self.assertTrue(promoted.due_manual)
        self.assertEqual(promoted.branch, "명륜점")
        self.assertEqual(toys["JR00010"].source, "manual")

    async def test_sync_keeps_due_date_when_site_has_none(self):
        chat_id = -1002
        await self.store.sync_borrowed_toys(
            chat_id, [MyLoan("JR00011", "테스트", due_date="2026-12-01", active=True)]
        )
        await self.store.sync_borrowed_toys(
            chat_id, [MyLoan("JR00011", "테스트", due_date=None, active=True)]
        )
        toy = (await self.store.get_borrowed_toys(chat_id))[0]
        self.assertEqual(toy.due_date, "2026-12-01")
        self.assertEqual(toy.source, "site")

    async def test_check_pass_syncs_group_chat_from_site(self):
        chat_id = -1100
        bot.LIBRARY_ID = "tester"
        bot.LIBRARY_PW = "secret"
        bot.LIBRARY_SYNC_SCOPE = "group"
        # The group is known to the bot through its /주기 setting.
        await self.store.set_interval(chat_id, 60)
        application = MagicMock()
        application.bot.send_message = AsyncMock()
        loans = [
            MyLoan("JR00001", "테스트 장난감 하나", due_date="2026-12-20", active=True)
        ]

        with patch.object(
            bot, "get_my_loans", AsyncMock(return_value=loans)
        ) as fetch, patch.object(
            bot, "get_toy_info", AsyncMock(return_value=None)
        ) as lookup:
            await bot._run_check_pass(application, {})

        fetch.assert_awaited_once()
        # Only the newly added toy needs a branch lookup; no availability checks.
        self.assertEqual(lookup.await_count, 1)
        self.assertEqual(lookup.await_args.args[0], "JR00001")
        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual([toy.toy_id for toy in toys], ["JR00001"])
        self.assertEqual(toys[0].source, "site")
        text = application.bot.send_message.call_args.kwargs["text"]
        self.assertIn("새로 빌린 장난감", text)
        self.assertIn("12/20", text)

        # Same list next time -> no message.
        application.bot.send_message.reset_mock()
        with patch.object(bot, "get_my_loans", AsyncMock(return_value=loans)):
            await bot._run_check_pass(application, {})
        application.bot.send_message.assert_not_awaited()

        # Returned at the library -> removed and announced.
        with patch.object(bot, "get_my_loans", AsyncMock(return_value=[])):
            await bot._run_check_pass(application, {})
        self.assertEqual(await self.store.get_borrowed_toys(chat_id), [])
        text = application.bot.send_message.call_args.kwargs["text"]
        self.assertIn("반납 완료", text)

    async def test_check_pass_skips_sync_for_private_chat(self):
        chat_id = 1200
        bot.LIBRARY_ID = "tester"
        bot.LIBRARY_PW = "secret"
        await self.store.upsert_borrowed_toy(
            chat_id, "JR00021", "개인 물품", "", "2026-12-01", manual_due=True
        )
        application = MagicMock()
        application.bot.send_message = AsyncMock()
        info = ToyInfo(
            toy_id="JR00021",
            name="개인 물품",
            is_available=False,
            status_text="대여중",
        )

        with patch.object(bot, "get_my_loans", AsyncMock()) as fetch, patch.object(
            bot, "get_toy_info", AsyncMock(return_value=info)
        ):
            await bot._run_check_pass(application, {})

        fetch.assert_not_awaited()
        self.assertEqual(len(await self.store.get_borrowed_toys(chat_id)), 1)

    async def test_borrowed_list_uses_site_sync_in_group(self):
        chat_id = -1300
        bot.LIBRARY_ID = "tester"
        bot.LIBRARY_PW = "secret"
        loans = [
            MyLoan("JR00031", "그룹 장난감", due_date="2026-12-24", active=True)
        ]
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌린목록"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)

        with patch.object(
            bot, "get_my_loans", AsyncMock(return_value=loans)
        ), patch.object(bot, "get_toy_info", AsyncMock(return_value=None)):
            await bot.cmd_borrowed(update, MagicMock())

        text = notice.edit_text.call_args[0][0]
        self.assertIn("사이트 대여현황 기준", text)
        self.assertIn("그룹 장난감", text)
        self.assertIn("JR00031", text)
        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual([toy.source for toy in toys], ["site"])

    async def test_borrowed_list_falls_back_when_site_fails(self):
        chat_id = -1400
        bot.LIBRARY_ID = "tester"
        bot.LIBRARY_PW = "secret"
        await self.store.upsert_borrowed_toy(
            chat_id, "JR00041", "저장된 물품", "", "2026-12-02", manual_due=True
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌린목록"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)

        with patch.object(
            bot,
            "get_my_loans",
            AsyncMock(
                side_effect=crawler.LibraryUnavailable(
                    "사이트 대여현황을 불러오지 못했습니다."
                )
            ),
        ):
            await bot.cmd_borrowed(update, MagicMock())

        text = notice.edit_text.call_args[0][0]
        self.assertIn("저장된 목록 기준", text)
        self.assertIn("저장된 물품", text)
        self.assertEqual(len(await self.store.get_borrowed_toys(chat_id)), 1)

    # ------------------------------------------------------------------
    # Branch filters
    # ------------------------------------------------------------------

    def test_parse_branch_filter(self):
        self.assertEqual(
            bot._extract_branch_filter(["보행기", "@전체"], True),
            (["보행기"], None, True),
        )
        self.assertEqual(
            bot._extract_branch_filter(["명륜", "보행기"], True),
            (["보행기"], "명륜점", True),
        )
        # Bare branch names are only accepted when explicitly allowed.
        self.assertEqual(
            bot._extract_branch_filter(["명륜", "보행기"], False),
            (["명륜", "보행기"], None, False),
        )
        self.assertEqual(
            bot._extract_branch_filter(["보행기", "@창신"], False),
            (["보행기"], "창신점", True),
        )
        self.assertEqual(
            bot._extract_branch_filter(["@없는곳", "보행기"], True),
            (["@없는곳", "보행기"], None, False),
        )

    async def test_branch_storage(self):
        chat_id = 1234
        self.assertIsNone(await self.store.get_default_branch(chat_id))

        await self.store.set_default_branch(chat_id, "명륜점", default_interval=10)
        self.assertEqual(await self.store.get_default_branch(chat_id), "명륜점")
        self.assertEqual(await self.store.get_interval(chat_id), 10)

        # Changing the interval must not reset the default branch.
        await self.store.set_interval(chat_id, 30)
        self.assertEqual(await self.store.get_default_branch(chat_id), "명륜점")

        # Resetting to all branches must not reset the interval.
        await self.store.set_default_branch(chat_id, None, default_interval=10)
        self.assertIsNone(await self.store.get_default_branch(chat_id))
        self.assertEqual(await self.store.get_interval(chat_id), 30)

    async def test_branch_command(self):
        chat_id = 2222
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = []

        update.effective_message.text = "/지점 명륜"
        await handle_korean_commands(update, context)
        self.assertEqual(await self.store.get_default_branch(chat_id), "명륜점")
        self.assertIn("명륜점", update.effective_message.reply_text.call_args[0][0])

        update.effective_message.text = "/지점"
        await handle_korean_commands(update, context)
        self.assertIn("현재 기본 지점", update.effective_message.reply_text.call_args[0][0])

        update.effective_message.text = "/지점 화성"
        await handle_korean_commands(update, context)
        self.assertIn("확인할 수 없습니다", update.effective_message.reply_text.call_args[0][0])

        update.effective_message.text = "/지점 전체"
        await handle_korean_commands(update, context)
        self.assertIsNone(await self.store.get_default_branch(chat_id))

    async def test_search_uses_default_branch(self):
        chat_id = 3333
        await self.store.set_default_branch(chat_id, "명륜점", default_interval=120)
        update = self._plain_update("보행기", chat_id=chat_id)
        pages = [
            BranchSearchPage(
                "명륜점",
                [ToySearchResult("JR1", "보행기", "대여중", False, "명륜점")],
                1,
                1,
            )
        ]

        with patch.object(
            bot, "search_toys_page", AsyncMock(return_value=pages)
        ) as mock_search:
            await handle_plain_text_search(update, MagicMock())

        self.assertEqual(
            mock_search.call_args.kwargs["branches"], [("명륜동", "명륜점")]
        )
        text = update.notice.edit_text.call_args[0][0]
        self.assertIn("명륜점", text)
        self.assertIn("검색 결과", text)

    async def test_search_all_override(self):
        chat_id = 4444
        await self.store.set_default_branch(chat_id, "명륜점", default_interval=120)
        update = self._plain_update("보행기 @전체", chat_id=chat_id)
        pages = [
            BranchSearchPage(
                "창신점",
                [ToySearchResult("JR2", "보행기", "대여중", False, "창신점")],
                1,
                1,
            )
        ]

        with patch.object(
            bot, "search_toys_page", AsyncMock(return_value=pages)
        ) as mock_search:
            await handle_plain_text_search(update, MagicMock())

        self.assertIsNone(mock_search.call_args.kwargs["branches"])
        self.assertIn("전체 지점", update.notice.edit_text.call_args[0][0])

    async def test_search_branch_switch_callback(self):
        await self.store.set_default_branch(555, "명륜점", default_interval=120)
        session = bot.SearchSession(
            token="sw1",
            chat_id=555,
            query="보행기",
            created_at=time.monotonic(),
            branch_filter="명륜점",
            default_branch="명륜점",
        )
        bot.SEARCH_SESSIONS[session.token] = session
        self.addCleanup(bot.SEARCH_SESSIONS.pop, session.token, None)

        pages = [
            BranchSearchPage(
                "창신점",
                [ToySearchResult("JR3", "보행기", "대여중", False, "창신점")],
                1,
                1,
            )
        ]
        callback = MagicMock()
        callback.data = "sb:sw1:all"
        callback.message.chat_id = 555
        callback.answer = AsyncMock()
        callback.edit_message_text = AsyncMock()
        update = MagicMock()
        update.callback_query = callback

        with patch.object(bot, "search_toys_page", AsyncMock(return_value=pages)):
            await bot.handle_search_branch_switch(update, MagicMock())

        self.assertIsNone(session.branch_filter)
        text = callback.edit_message_text.call_args[0][0]
        self.assertIn("전체 지점", text)

    async def test_add_prefers_default_branch(self):
        chat_id = 6666
        await self.store.set_default_branch(chat_id, "명륜점", default_interval=120)
        info = ToyInfo(
            toy_id="JR1",
            name="보행기",
            branch="명륜점",
            is_available=False,
            status_text="대여중",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/추가 보행기"
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = []

        async def fake_info(toy_id):
            return info if toy_id == "JR1" else None

        with patch.object(bot, "get_toy_info", side_effect=fake_info), patch.object(
            bot,
            "search_toys",
            AsyncMock(
                return_value=[
                    ToySearchResult("JR1", "보행기", "대여중", False, "명륜점")
                ]
            ),
        ) as mock_search:
            await handle_korean_commands(update, context)

        self.assertEqual(
            mock_search.call_args.kwargs["branches"], [("명륜동", "명륜점")]
        )
        toys = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(len(toys), 1)
        self.assertEqual(toys[0].toy_id, "JR1")

    async def test_add_falls_back_to_all_branches(self):
        chat_id = 7777
        await self.store.set_default_branch(chat_id, "명륜점", default_interval=120)
        info = ToyInfo(
            toy_id="JR2",
            name="보행기",
            branch="창신점",
            is_available=False,
            status_text="대여중",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/추가 보행기"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = []

        async def fake_info(toy_id):
            return info if toy_id == "JR2" else None

        async def fake_search(query, timeout=15.0, branches=None):
            if branches:
                return []
            return [ToySearchResult("JR2", "보행기", "대여중", False, "창신점")]

        with patch.object(bot, "get_toy_info", side_effect=fake_info), patch.object(
            bot, "search_toys", side_effect=fake_search
        ) as mock_search:
            await handle_korean_commands(update, context)

        self.assertEqual(mock_search.await_count, 2)
        self.assertIsNone(mock_search.call_args.kwargs.get("branches"))
        self.assertIn("전체 지점에서 찾았습니다", notice.edit_text.call_args[0][0])
        toys = await self.store.get_toys_for_chat(chat_id)
        self.assertEqual(toys[0].toy_id, "JR2")

    async def test_borrow_prefers_default_branch(self):
        chat_id = 8888
        await self.store.set_default_branch(chat_id, "명륜점", default_interval=120)
        info = ToyInfo(
            toy_id="JR4",
            name="보행기",
            branch="명륜점",
            is_available=False,
            status_text="대여중 (2026-09-29 반납예정)",
            return_date="2026-09-29",
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 보행기"
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = []

        async def fake_info(toy_id):
            return info if toy_id == "JR4" else None

        with patch.object(bot, "get_toy_info", side_effect=fake_info), patch.object(
            bot,
            "search_toys",
            AsyncMock(
                return_value=[
                    ToySearchResult("JR4", "보행기", "대여중", False, "명륜점")
                ]
            ),
        ) as mock_search:
            await handle_korean_commands(update, context)

        self.assertEqual(
            mock_search.call_args.kwargs["branches"], [("명륜동", "명륜점")]
        )
        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual(len(toys), 1)
        self.assertEqual(toys[0].due_date, "2026-09-29")
        self.assertFalse(toys[0].due_manual)

    async def test_borrow_all_override_with_date(self):
        chat_id = 9999
        await self.store.set_default_branch(chat_id, "명륜점", default_interval=120)
        info = ToyInfo(
            toy_id="JR5",
            name="보행기",
            branch="창신점",
            is_available=False,
            status_text="대여중",
            return_date=None,
        )
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.text = "/빌림 보행기 @전체 2026-09-29"
        update.effective_message.reply_text = AsyncMock()
        context = MagicMock()
        context.args = []

        async def fake_info(toy_id):
            return info if toy_id == "JR5" else None

        with patch.object(bot, "get_toy_info", side_effect=fake_info), patch.object(
            bot,
            "search_toys",
            AsyncMock(
                return_value=[
                    ToySearchResult("JR5", "보행기", "대여중", False, "창신점")
                ]
            ),
        ) as mock_search:
            await handle_korean_commands(update, context)

        self.assertIsNone(mock_search.call_args.kwargs["branches"])
        toys = await self.store.get_borrowed_toys(chat_id)
        self.assertEqual(len(toys), 1)
        self.assertEqual(toys[0].toy_id, "JR5")
        self.assertEqual(toys[0].due_date, "2026-09-29")
        self.assertTrue(toys[0].due_manual)

    # ------------------------------------------------------------------
    # 하늘열린육아방 reservation status
    # ------------------------------------------------------------------

    def test_parse_childroom_slot(self):
        li = (
            "<li><a href=\"javascript:goApply2('2026-12-07','1','1');\">"
            "1회차(10:00 ~ 11:50) <span class='c_man'>팀수 \t: 2 / 7</span>&nbsp;"
            "<span class='c_man'>인원수 : 4 / 15</span>"
            "<span class='r_app rBtn'>이용가능</span></a></li>"
        )
        slot = _parse_childroom_slot(li)
        self.assertIsNotNone(slot)
        self.assertEqual(slot.round_no, 1)
        self.assertEqual(slot.time_range, "10:00 ~ 11:50")
        self.assertEqual((slot.team_used, slot.team_cap), (2, 7))
        self.assertEqual((slot.people_used, slot.people_cap), (4, 15))
        self.assertTrue(slot.available)
        self.assertEqual(slot.status, "이용가능")

        full = (
            "<li><a href=\"javascript:alert('이용 마감되었습니다.');\">"
            "1회차(10:00 ~ 11:50) <span class='r_end rBtn'>기관예약</span></a></li>"
        )
        slot = _parse_childroom_slot(full)
        self.assertIsNotNone(slot)
        self.assertFalse(slot.available)
        self.assertEqual(slot.status, "기관예약")
        self.assertEqual(slot.team_cap, 0)

    def test_parse_childroom_date(self):
        base = date(2026, 12, 5)
        self.assertEqual(bot._parse_childroom_date("오늘", base), base)
        self.assertEqual(bot._parse_childroom_date("내일", base), date(2026, 12, 6))
        self.assertEqual(bot._parse_childroom_date("12-10", base), date(2026, 12, 10))
        self.assertEqual(
            bot._parse_childroom_date("2026-12-10", base), date(2026, 12, 10)
        )
        # Nearest occurrence: January in December means next year, December 1 stays past.
        self.assertEqual(bot._parse_childroom_date("01-05", base), date(2027, 1, 5))
        self.assertEqual(bot._parse_childroom_date("12-01", base), date(2026, 12, 1))
        self.assertIsNone(bot._parse_childroom_date("13-40", base))
        self.assertIsNone(bot._parse_childroom_date("보행기", base))

    def test_render_childroom_day(self):
        day = ChildroomDay(
            date=date(2026, 12, 7),
            slots=[
                ChildroomSlot(1, "10:00 ~ 11:50", 0, 7, 0, 15, "이용가능", True),
                ChildroomSlot(2, "13:00 ~ 14:50", 7, 7, 15, 15, "기관예약", False),
            ],
        )
        text = bot._render_childroom_day(day, date(2026, 12, 5))
        self.assertIn("2026-12-07", text)
        self.assertIn("1회차", text)
        self.assertIn("이용가능", text)
        self.assertIn("기관예약", text)
        self.assertIn("팀 0/7", text)

        closed = ChildroomDay(date=date(2026, 12, 6), closed=True)
        text = bot._render_childroom_day(closed, date(2026, 12, 5))
        self.assertIn("휴관일", text)

    async def test_childroom_command(self):
        day = ChildroomDay(
            date=date(2026, 12, 7),
            slots=[ChildroomSlot(1, "10:00 ~ 11:50", 0, 7, 0, 15, "이용가능", True)],
        )
        update = MagicMock()
        update.effective_chat.id = 1001
        update.effective_message.text = "/육아방 2026-12-07"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = []

        with patch.object(bot, "get_childroom_day", AsyncMock(return_value=day)):
            await handle_korean_commands(update, context)

        text = notice.edit_text.call_args[0][0]
        self.assertIn("2026-12-07", text)
        self.assertIn("1회차", text)
        self.assertIn("reply_markup", notice.edit_text.call_args.kwargs)

    async def test_childroom_unopened_month(self):
        update = MagicMock()
        update.effective_chat.id = 1001
        update.effective_message.text = "/육아방 2027-01-05"
        notice = AsyncMock()
        update.effective_message.reply_text = AsyncMock(return_value=notice)
        context = MagicMock()
        context.args = []

        with patch.object(bot, "get_childroom_day", AsyncMock(return_value=None)):
            await handle_korean_commands(update, context)

        self.assertIn("아직 열리지 않았습니다", notice.edit_text.call_args[0][0])

    async def test_childroom_closed_today_shows_next_open(self):
        today = date(2026, 12, 6)
        closed = ChildroomDay(date=today, closed=True)
        nxt = ChildroomDay(
            date=date(2026, 12, 7),
            slots=[ChildroomSlot(1, "10:00 ~ 11:50", 0, 7, 0, 15, "이용가능", True)],
        )

        with patch.object(
            bot, "get_childroom_day", AsyncMock(return_value=closed)
        ), patch.object(
            bot, "get_childroom_nearest_open", AsyncMock(return_value=nxt)
        ):
            text = await bot._build_childroom_text(today, today)

        self.assertIn("휴관일", text)
        self.assertIn("다음 운영일", text)
        self.assertIn("2026-12-07", text)

    async def test_childroom_callback(self):
        day = ChildroomDay(
            date=date(2026, 12, 8),
            slots=[ChildroomSlot(2, "13:00 ~ 14:50", 1, 7, 2, 15, "이용가능", True)],
        )
        callback = MagicMock()
        callback.data = "cr:2026-12-08"
        callback.message.chat_id = 1001
        callback.answer = AsyncMock()
        callback.edit_message_text = AsyncMock()
        update = MagicMock()
        update.callback_query = callback

        with patch.object(bot, "get_childroom_day", AsyncMock(return_value=day)):
            await bot.handle_childroom_callback(update, MagicMock())

        callback.edit_message_text.assert_awaited()
        text = callback.edit_message_text.call_args[0][0]
        self.assertIn("2026-12-08", text)
        self.assertIn("2회차", text)
        self.assertIn("reply_markup", callback.edit_message_text.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
