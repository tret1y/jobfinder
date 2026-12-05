"""Источник: freelancly.site — агрегатор заказов с FL.ru, Kwork, Freelance.ru.

Отдаёт ленту без авторизации. Читаем только базовые страницы направлений
(они перечислены в их sitemap.xml). Страницы с параметрами `?skill=...`
не трогаем: robots.txt запрещает обход `/*?` для автоматических клиентов.

Структура карточки заказа:
    <article class="card-interactive">
      <time datetime="2026-12-03T15:47:17Z">
      <span>4 000 ₽</span>
      <h2><a href="/jobs/1423704">Заголовок</a></h2>
      <p>Описание…</p>
"""
from __future__ import annotations

import re

import httpx
from bs4 import BeautifulSoup

from store import Post

BASE = "https://freelancly.site"

# Направления, релевантные нашим категориям.
DEFAULT_SECTIONS = [
    "programming",
    "python",
    "telegram-bots",
    "automation",
    "mobile",
    "data",
    "devops",
    "html-css",
    "wordpress",
    "qa",
]

_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "ru,en;q=0.9",
}

# Флаг «платный отклик» и прочие метки карточки.


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


async def fetch_section(client: httpx.AsyncClient, section: str) -> list[Post]:
    url = f"{BASE}/orders/{section}"
    try:
        resp = await client.get(url, headers=_REQUEST_HEADERS, timeout=25)
    except httpx.HTTPError:
        return []
    if resp.status_code != 200:
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    posts: list[Post] = []

    for article in soup.select("article.card-interactive"):
        link = article.find("a", href=re.compile(r"^/jobs/\d+"))
        if link is None:
            continue

        job_id = re.search(r"/jobs/(\d+)", link["href"]).group(1)
        title = _text(link)

        # Площадка — первый span в шапке карточки (FL.ru, Kwork, Freelance.ru).
        platform = ""
        header = article.find("span", class_=re.compile("text-ink-soft"))
        if header:
            platform = _text(header).split("·")[0].strip()

        time_el = article.find("time")
        published = time_el.get("datetime") if time_el else None

        money_el = article.find("span", class_=re.compile("tabular-nums"))
        budget = _text(money_el) if money_el else ""

        desc_el = article.find("p")
        description = _text(desc_el) if desc_el else ""

        flags = " ".join(_text(c) for c in article.select("span.chip.tone-warn"))

        # Собираем всё в текст: так работает наш общий фильтр категорий.
        body_parts = [title]
        if budget:
            body_parts.append(f"Бюджет: {budget}.")
        if platform:
            body_parts.append(f"Площадка: {platform}.")
        if flags:
            body_parts.append(f"({flags})")
        if description:
            body_parts.append(description)

        posts.append(
            Post(
                source=f"freelancly/{section}",
                post_id=job_id,
                url=f"{BASE}{link['href'].split('?')[0]}",
                text=" ".join(body_parts),
                published_at=published,
                budget=budget or None,
            )
        )

    return posts
