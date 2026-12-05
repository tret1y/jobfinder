"""Разовая пересылка всех найденных заказов на рабочий аккаунт.

Запуск на сервере:
    cd /opt/jobfinder && RESEND_TO=<ваш chat id> sudo -E -u deploy .venv/bin/python resend_all.py

Только читает posts и шлёт их получателю RESEND_TO; sent в БД не трогает.
После запуска файл можно удалить — он нужен только для первичного наполнения.
"""
from __future__ import annotations

import asyncio
import html
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
_resend_to_raw = os.getenv("RESEND_TO", "").strip()
if not _resend_to_raw.isdigit():
    raise SystemExit("Укажите RESEND_TO (ваш Telegram chat id) в переменных окружения.")
TARGET = int(_resend_to_raw)
# Заказы старше этого числа часов не пересылаем: заказчик уже нашёл исполнителя.
MAX_AGE_HOURS = int(os.getenv("RESEND_MAX_AGE_HOURS", "48"))
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jobfinder.db")


async def main() -> None:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    # fetched_at — когда заказ попал к нам. Ограничение по возрасту важно:
    # без него разовый запуск вываливает месячную давность (заказы от 1 ноября).
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    ).isoformat(timespec="seconds")
    rows = list(
        conn.execute(
            "SELECT source, url, text, categories, fetched_at FROM posts "
            "WHERE categories != '' AND excluded_by IS NULL AND sent = 1 "
            "AND fetched_at >= ? ORDER BY id",
            (cutoff,),
        )
    )
    print(f"к пересылке: {len(rows)} (старше {MAX_AGE_HOURS} ч пропущены)")

    sent_ok = 0
    async with httpx.AsyncClient(timeout=30) as client:
        for i, row in enumerate(rows, 1):
            body = (
                f"💼 <b>{html.escape(row['categories'])}</b> · @{html.escape(row['source'])}\n"
                f"{html.escape(row['text'][:3500])}\n\n"
                f'<a href="{html.escape(row["url"] or "")}">Открыть в канале</a>'
            )
            resp = await client.post(
                f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                json={
                    "chat_id": TARGET,
                    "text": body,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            data = resp.json()
            if data.get("ok"):
                sent_ok += 1
            else:
                print(f"  {i}: ошибка — {data.get('description')}")
            # Telegram ограничивает ~30 сообщений в секунду, держим паузу.
            await asyncio.sleep(0.6)

    print(f"отправлено: {sent_ok} из {len(rows)}")


if __name__ == "__main__":
    asyncio.run(main())
