"""Comprehensive test suite for toy_notifier_bot."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock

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
    handle_korean_commands,
)
from crawler import ToyInfo, get_toy_info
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

    async def asyncTearDown(self):
        bot.STORE = self._orig_store
        if self.test_db.exists():
            self.test_db.unlink()

    async def test_crawler_valid_toy(self):
        """Test crawling actual website for 아가보행기1 (JR02269)."""
        info = await get_toy_info("JR02269")
        self.assertIsNotNone(info)
        self.assertEqual(info.toy_id, "JR02269")
        self.assertIn("보행기", info.name)
        self.assertEqual(info.branch, "명륜점")
        self.assertFalse(info.is_available)
        self.assertEqual(info.return_date, "2026-09-29")
        self.assertIn("대여중", info.status_text)
        self.assertIsNotNone(info.category)
        self.assertIsNotNone(info.age_group)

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


if __name__ == "__main__":
    unittest.main()
