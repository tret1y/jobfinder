"""Проверка каналов: какие живы, что в них присылают.

Запуск:
    python check_channels.py                 # проверить каналы из config.toml
    python check_channels.py name1 name2     # проверить конкретные каналы

Результат печатается в консоль и пишется в channels_report.txt.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone

import httpx

from filter import classify
from settings import load_settings
from sources.telegram import fetch_channel

REPORT_PATH = "channels_report.txt"


def _age_hours(published: str | None) -> float | None:
    if not published:
        return None
    try:
        dt = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600


async def check_one(client: httpx.AsyncClient, name: str, settings) -> dict:
    result = await fetch_channel(client, name, "job")
    total = len(result.posts)
    relevant = 0
    recent_relevant = 0
    for post in result.posts:
        match = classify(post.text, settings)
        if match.is_relevant:
            relevant += 1
            age = _age_hours(post.published_at)
            if age is not None and age <= 24 * 7:
                recent_relevant += 1
    return {
        "name": name,
        "error": result.error,
        "total": total,
        "relevant": relevant,
        "recent_relevant": recent_relevant,
        "sample": next((p.text for p in result.posts[:3]), ""),
    }


async def main(names: list[str]) -> None:
    settings = load_settings()
    if not names:
        names = [c.name for c in settings.channels if c.enabled]

    lines: list[str] = [f"Проверка каналов, {datetime.now().isoformat(timespec='seconds')}", ""]

    async with httpx.AsyncClient(follow_redirects=True) as client:
        for name in names:
            data = await check_one(client, name, settings)
            if data["error"]:
                verdict = f"ОШИБКА: {data['error']}"
            elif data["relevant"] == 0:
                verdict = "шум: релевантных постов нет"
            elif data["recent_relevant"] < 2:
                verdict = "слабый: мало релевантных за неделю"
            else:
                verdict = "годный"
            lines.append(
                f"{name:<28} постов={data['total']:<3} релевантно={data['relevant']:<3} "
                f"за неделю={data['recent_relevant']:<3} -> {verdict}"
            )
            print(lines[-1])
            await asyncio.sleep(2)

    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"\nОтчёт сохранён в {REPORT_PATH}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
