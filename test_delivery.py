import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from settings import load_settings
from store import Post, Store


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "test.db")
        self.addCleanup(self.store.close)
        self.settings = replace(load_settings(), sources_enabled=False)
        data = dict(settings=self.settings, store=self.store,
                    secrets=SimpleNamespace(recipients=[11, 22], owner_id=11, deepseek_api_key=None))
        self.send = AsyncMock()
        self.ctx = SimpleNamespace(application=SimpleNamespace(bot_data=data),
                                   bot=SimpleNamespace(send_message=self.send))
        self.post = Post("feed", "42", "https://example.org", "Python", None)
        self.enterContext(patch("bot.asyncio.sleep", new_callable=AsyncMock))

    async def test_partial_delivery_then_retry(self):
        self.send.side_effect = [None, TimeoutError(), None]
        await bot._process_posts(self.ctx, [self.post], "job", "feed", bot.RunStats())
        await bot.collect(self.ctx)
        await bot.collect(self.ctx)
        self.assertEqual([c.kwargs["chat_id"] for c in self.send.await_args_list], [11, 22, 22])
        self.assertFalse(self.store.pending())

    async def test_old_and_legacy_pending(self):
        date = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        old = replace(self.post, published_at=date)
        await bot._process_posts(self.ctx, [old], "job", "feed", bot.RunStats())
        self.assertFalse(self.store.pending())
        self.store.add_post(replace(old, post_id="legacy"), ["software"], None)
        await bot.collect(self.ctx)
        self.send.assert_not_awaited()
        self.assertFalse(self.store.pending())

    async def test_overlapping_runs(self):
        started, finish = asyncio.Event(), asyncio.Event()
        async def wait_for_finish(ctx, stats):
            started.set()
            await finish.wait()
        with patch("bot._collect", side_effect=wait_for_finish):
            first = asyncio.create_task(bot.collect(self.ctx))
            await started.wait()
            self.assertIsNone(await bot.collect(self.ctx))
            finish.set()
            self.assertIsInstance(await first, bot.RunStats)

    async def test_source_health(self):
        self.ctx.application.bot_data["settings"] = replace(
            self.settings, sources_enabled=True, channels=[], freelancly_sections=["x", "y"])
        with patch("bot.fetch_section", side_effect=[TimeoutError(), []]):
            stats = await bot.collect(self.ctx)
        self.assertEqual(stats.source_errors, 1)
        self.assertEqual(self.store.get_kv("source_error:freelancly/x"), "ошибка чтения")
        self.assertIsNone(self.store.get_kv("last_success:freelancly/x"))
        self.assertEqual(self.store.get_kv("health:freelancly/y"), "получено 0")
        self.assertTrue(self.store.get_kv("last_success:freelancly/y"))

    async def test_empty_kwork_poll_is_healthy(self):
        self.ctx.application.bot_data["settings"] = replace(
            self.settings, sources_enabled=True, channels=[], freelancly_sections=[])
        with patch("bot.kwork_mail.enabled", return_value=True), patch(
            "bot.kwork_mail.fetch_mail", return_value=([], "1:42")
        ):
            for _ in range(3):
                stats = await bot.collect(self.ctx)
        self.assertEqual(stats.source_errors, 0)
        self.assertEqual(self.store.get_kv("empty_streak"), "0")
        self.assertEqual(self.store.get_kv("misses:kwork"), "0")
        self.assertTrue(self.store.get_kv("last_success:kwork"))
        self.send.assert_not_awaited()

    async def test_retry_only_current_failed_recipient(self):
        self.send.side_effect = [None, TimeoutError()]
        with patch("bot.MAX_SEND_ATTEMPTS", 1):
            await bot._process_posts(self.ctx, [self.post], "job", "feed", bot.RunStats())
            self.assertEqual(self.store.retryable_deliveries([11, 22], 1, 72), 1)
            self.assertEqual(self.store.retryable_deliveries([11], 1, 72, requeue=True), 0)
            update = SimpleNamespace(effective_user=SimpleNamespace(id=11),
                                     message=SimpleNamespace(reply_text=AsyncMock()))
            await bot.cmd_retry(update, self.ctx)
            self.send.side_effect = None
            await bot.collect(self.ctx)
            self.assertEqual([c.kwargs["chat_id"] for c in self.send.await_args_list], [11, 22, 22])
            self.assertEqual(self.store.retryable_deliveries([11, 22], 1, 72), 0)

    def test_source_history_survives_empty_checks(self):
        bot._source_health(self.store, "feed", count=1)
        last = self.store.get_kv("last_posts:feed")
        self.assertTrue(last)
        for _ in range(3):
            bot._source_health(self.store, "feed", count=0)
        self.assertEqual(self.store.get_kv("last_posts:feed"), last)
        self.assertEqual(self.store.get_kv("misses:feed"), "3")
        success = self.store.get_kv("last_success:feed")
        bot._source_health(self.store, "feed", error="HTTP 503")
        self.assertEqual(self.store.get_kv("source_error:feed"), "HTTP 503")
        self.assertEqual(self.store.get_kv("last_success:feed"), success)
        self.assertEqual(self.store.get_kv("last_posts:feed"), last)
        bot._source_health(self.store, "feed", count=0)
        self.assertEqual(self.store.get_kv("source_error:feed"), "")
