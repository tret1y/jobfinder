import unittest

import httpx

from sources.freelancly import fetch_section
from sources.telegram import fetch_channel


class ParserTests(unittest.IsolatedAsyncioTestCase):
    async def test_freelancly_card(self):
        page = """<article class="card-interactive"><a href="/jobs/42?ref=list">Python API</a>
            <time datetime="2026-11-01"></time><span class="tabular-nums">50 000 ₽</span>
            <p>Описание проекта</p></article>"""
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=page))
        async with httpx.AsyncClient(transport=transport) as client:
            post, = await fetch_section(client, "python")
        self.assertEqual(post.post_id, "42")
        self.assertEqual(post.url, "https://freelancly.site/jobs/42")
        self.assertEqual(post.budget, "50 000 ₽")
        self.assertEqual(post.published_at, "2026-11-01")
        self.assertIn("Описание проекта", post.text)

    async def test_telegram_orders_by_message_number_before_limit(self):
        page = "".join(
            f'<div class="tgme_widget_message" data-post="sample/{number}">'
            '<div class="tgme_widget_message_text">Python</div></div>'
            for number in (9, 41, 12)
        )
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=page))
        async with httpx.AsyncClient(transport=transport) as client:
            result = await fetch_channel(client, "sample", "job")
        self.assertEqual([post.post_id for post in result.posts[:2]], ["sample/41", "sample/12"])

    async def test_telegram_empty_channel_and_unrecognized_page(self):
        for page, failed in [('<div class="tgme_channel_info"></div>', False), ("", True)]:
            with self.subTest(page=page):
                transport = httpx.MockTransport(lambda req: httpx.Response(200, text=page))
                async with httpx.AsyncClient(transport=transport) as client:
                    result = await fetch_channel(client, "sample", "job")
                self.assertEqual(result.posts, [])
                self.assertEqual(result.error is not None, failed)

    async def test_telegram_message(self):
        page = """<div class="tgme_widget_message" data-post="sample/42">
            <div class="tgme_widget_message_text">Python<br>API</div>
            <a class="tgme_widget_message_date" href="https://t.me/sample/42">
            <time datetime="2026-11-01"></time></a></div>"""
        transport = httpx.MockTransport(lambda req: httpx.Response(200, text=page))
        async with httpx.AsyncClient(transport=transport) as client:
            result = await fetch_channel(client, "sample", "job")
        self.assertIsNone(result.error)
        post, = result.posts
        self.assertEqual(post.post_id, "sample/42")
        self.assertEqual(post.text, "Python\nAPI")
        self.assertEqual(post.url, "https://t.me/sample/42")
        self.assertEqual(post.published_at, "2026-11-01")
