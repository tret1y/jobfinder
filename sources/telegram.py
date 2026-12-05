from __future__ import annotations

import re
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

from store import Post

# t.me/s/<name> отдаёт HTML-страницу с постами канала.
# Это публичная витрина: не нужен ни логин, ни членство в канале.
_REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "ru,en;q=0.9",
}


@dataclass
class FetchResult:
    source: str
    posts: list[Post]
    error: str | None = None


def _clean_text(el) -> str:
    for br in el.find_all("br"):
        br.replace_with("\n")
    text = el.get_text("\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def fetch_channel(client: httpx.AsyncClient, name: str, kind: str) -> FetchResult:
    url = f"https://t.me/s/{name}"
    try:
        resp = await client.get(url, headers=_REQUEST_HEADERS, timeout=15)
    except httpx.HTTPError as exc:
        return FetchResult(source=name, posts=[], error=f"сетевая ошибка: {exc}")

    if resp.status_code != 200:
        return FetchResult(source=name, posts=[], error=f"HTTP {resp.status_code}")

    soup = BeautifulSoup(resp.text, "html.parser")
    blocks = soup.select("div.tgme_widget_message")
    posts: list[Post] = []

    for block in blocks:
        data_post = block.get("data-post")
        if not data_post:
            continue
        text_el = block.select_one("div.tgme_widget_message_text")
        if text_el is None:
            continue
        text = _clean_text(text_el)
        if not text:
            continue
        link_el = block.select_one("a.tgme_widget_message_date, a.tgme_widget_message_meta")
        url_el = link_el.get("href") if link_el else None
        time_el = block.select_one("time")
        published = time_el.get("datetime") if time_el else None

        posts.append(
            Post(
                source=name,
                post_id=str(data_post),
                url=url_el or f"https://t.me/{data_post}",
                text=text,
                published_at=published,
            )
        )

    if not posts:
        # Канал часто отвечает заглушкой, если он приватный или не существует.
        if "tgme_page_icon" in resp.text and "tgme_channel_info" not in resp.text:
            return FetchResult(source=name, posts=[], error="канал не публичен или не существует")
        if "tgme_channel_info" not in resp.text:
            return FetchResult(source=name, posts=[], error="не удалось распознать страницу канала")
    # Номер сообщения растёт внутри канала и доступен даже у постов без даты.
    posts.sort(key=_message_number, reverse=True)
    return FetchResult(source=name, posts=posts)


def _message_number(post: Post) -> int:
    try:
        return int(post.post_id.rsplit("/", 1)[-1])
    except ValueError:
        return -1
