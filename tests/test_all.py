"""Comprehensive test suite for toy_notifier_bot."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import time
import unittest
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
from crawler import BranchSearchPage, ToyInfo, ToySearchResult, get_toy_info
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
        bot.LAST_AUTO_SEARCH.clear()

    async def asyncTearDown(self):
        bot.STORE = self._orig_store
        bot.BOT_USERNAME = self._orig_username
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
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_message.reply_text = AsyncMock()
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
        reply_calls = update.effective_message.reply_text.call_args_list
        last_reply = reply_calls[-1][0][0]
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
        search_reply = update.effective_message.reply_text.call_args[0][0]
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

    # ------------------------------------------------------------------
    # Plain-text auto search (1:1 chats)
    # ------------------------------------------------------------------

    @staticmethod
    def _plain_update(text: str, chat_type: str = "private", chat_id: int = 9001):
        update = MagicMock()
        update.effective_chat.id = chat_id
        update.effective_chat.type = chat_type
        update.effective_message.text = text
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.reply_photo = AsyncMock()
        return update

    async def test_plain_text_search_in_private_chat(self):
        async def fake_pages(query, page=1, timeout=15.0):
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
        texts = [call[0][0] for call in update.effective_message.reply_text.call_args_list]
        self.assertTrue(any("검색 중" in t for t in texts))
        self.assertTrue(any("검색 결과" in t for t in texts))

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

        texts = [call[0][0] for call in update.effective_message.reply_text.call_args_list]
        self.assertTrue(any("검색 결과가 없습니다" in t for t in texts))


if __name__ == "__main__":
    unittest.main()
