import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import httpx
from telegram.error import BadRequest

from drafts import CONTACT, on_draft
from store import Post, Store


class DraftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(tmp) / "test.db")
        self.addCleanup(self.store.close)
        self.data = dict(store=self.store, secrets=NS(recipients=[1, 2], deepseek_api_key="test"),
                         settings=NS(draft_profile="Python"))
        self.ctx = NS(application=NS(bot_data=self.data))

    def query(self, text, user=1):
        row = self.store.add_post(Post("feed", text, None, text, None), ["software"], None)
        self.store.record_delivery(row, 1, True)
        return NS(callback_query=NS(data=f"draft:{row}", from_user=NS(id=user), answer=AsyncMock(),
                  message=NS(chat=NS(id=user), reply_text=AsyncMock())))

    async def test_cache_access_and_cooldown(self):
        detailed = self.query("Python API, выгрузка JSON по расписанию")
        short = self.query("Нужен бот")
        other = self.query("Бюджет 50 000 ₽", user=2)
        with patch("drafts.generate", new_callable=AsyncMock, return_value="Мой отклик") as api:
            for update in (detailed, detailed, short, other):
                await on_draft(update, self.ctx)
            api.assert_awaited_once()
        self.assertEqual(detailed.callback_query.message.reply_text.await_count, 2)
        short.callback_query.message.reply_text.assert_not_awaited()
        other.callback_query.message.reply_text.assert_not_awaited()

    async def test_failure_can_retry(self):
        update = self.query("Нужен бот, бюджет 50 000 ₽")
        with patch("drafts.generate", side_effect=[httpx.ReadTimeout("timeout"), "Отклик"]):
            await on_draft(update, self.ctx)
            self.data["draft_starts"].clear()
            await on_draft(update, self.ctx)
        update.callback_query.message.reply_text.assert_awaited_with("Отклик", disable_web_page_preview=True)

    def test_contact_mask(self):
        text = "API 50 000 ₽ user@mail.ru @user +7 (999) 123-45-67 https://t.me/user"
        self.assertEqual(CONTACT.sub("#", text), "API 50 000 ₽ # # # #")

    async def test_expired_callback_still_returns_draft(self):
        update = self.query("Заказ")
        update.callback_query.answer.side_effect = BadRequest("Query is too old and response timeout expired")
        with patch("drafts.generate", return_value="Отклик") as api:
            await on_draft(update, self.ctx)
            await on_draft(update, self.ctx)
            api.assert_awaited_once()
        self.assertEqual(update.callback_query.message.reply_text.await_count, 2)
