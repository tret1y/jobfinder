from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    post_id     TEXT NOT NULL,
    url         TEXT,
    text        TEXT NOT NULL,
    published_at TEXT,
    fetched_at  TEXT NOT NULL,
    categories  TEXT,
    excluded_by TEXT,
    sent        INTEGER NOT NULL DEFAULT 0,
    send_attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE(source, post_id)
);

CREATE TABLE IF NOT EXISTS deliveries (
    post_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (post_id, chat_id)
);

CREATE TABLE IF NOT EXISTS category_state (
    key     TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL,
    title   TEXT
);

CREATE TABLE IF NOT EXISTS drafts (
    post_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (post_id, chat_id)
);

CREATE TABLE IF NOT EXISTS custom_keywords (
    category_key TEXT NOT NULL,
    keyword      TEXT NOT NULL,
    PRIMARY KEY (category_key, keyword)
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Post:
    source: str
    post_id: str
    url: str | None
    text: str
    published_at: str | None
    # Бюджет из структурного поля источника (freelancly отдаёт его отдельно
    # от текста). Надёжнее, чем выловленная из произвольного текста сумма.
    budget: str | None = None


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Догоняем схему для баз, созданных до появления новых колонок."""
        cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(posts)")}
        if "send_attempts" not in cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN send_attempts INTEGER NOT NULL DEFAULT 0"
            )
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ── посты ──────────────────────────────────────────────────────────

    def post_seen(self, source: str, post_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM posts WHERE source = ? AND post_id = ?",
            (source, post_id),
        ).fetchone()
        return row is not None

    def add_post(self, post: Post, categories: list[str], excluded_by: str | None) -> int | None:
        """Возвращает id созданной записи, либо None, если пост уже был."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        cur = self._conn.execute(
            """INSERT OR IGNORE INTO posts
               (source, post_id, url, text, published_at, fetched_at, categories, excluded_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                post.source,
                post.post_id,
                post.url,
                post.text,
                post.published_at,
                now,
                ",".join(categories),
                excluded_by,
            ),
        )
        self._conn.commit()
        return cur.lastrowid if cur.rowcount else None

    def mark_sent(self, row_id: int) -> None:
        self._conn.execute("UPDATE posts SET sent = 1 WHERE id = ?", (row_id,))
        self._conn.commit()

    def draft_order(self, row_id: int, chat_id: int):
        return self._conn.execute(
            """SELECT p.text, p.categories, drafts.body AS cached FROM posts p
               JOIN deliveries d ON d.post_id = p.id
               LEFT JOIN drafts ON drafts.post_id = p.id AND drafts.chat_id = d.chat_id
               WHERE p.id = ? AND d.chat_id = ? AND d.delivered = 1""",
            (row_id, chat_id),
        ).fetchone()

    def save_draft(self, row_id: int, chat_id: int, body: str) -> None:
        with self._conn:
            self._conn.execute("INSERT INTO drafts VALUES (?, ?, ?)", (row_id, chat_id, body))

    def pending(self, limit: int = 20, max_attempts: int = 5, max_age_hours: int = 48) -> list[sqlite3.Row]:
        """Заказы, которые не удалось отправить в прошлые проходы.

        Ограничения нужны, чтобы очередь не голодала и лог не засорялся:
        после max_attempts попыток запись сдаётся, а слишком старые
        неотправленные заказы не имеют смысла — заказчик уже нашёл другого.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        ).isoformat(timespec="seconds")
        return list(
            self._conn.execute(
                "SELECT * FROM posts WHERE sent = 0 AND excluded_by IS NULL "
                "AND categories != '' AND send_attempts < ? "
                "AND fetched_at >= ? ORDER BY id LIMIT ?",
                (max_attempts, cutoff, limit),
            ).fetchall()
        )

    def outstanding(self, row_id: int, recipients: list[int], limit: int) -> list[int]:
        states = {r["chat_id"]: r for r in self._conn.execute(
            "SELECT * FROM deliveries WHERE post_id = ?", (row_id,)
        )}
        return [chat for chat in dict.fromkeys(recipients)
                if chat not in states or
                (not states[chat]["delivered"] and states[chat]["attempts"] < limit)]

    def record_delivery(self, row_id: int, chat_id: int, delivered: bool) -> None:
        with self._conn:
            self._conn.execute(
                """INSERT INTO deliveries (post_id, chat_id, delivered, attempts)
                   VALUES (?, ?, ?, 1) ON CONFLICT(post_id, chat_id) DO UPDATE SET
                   delivered = excluded.delivered, attempts = deliveries.attempts + 1""",
                (row_id, chat_id, int(delivered)),
            )

    def retryable_deliveries(self, recipients: list[int], attempts: int, hours: int,
                             *, requeue: bool = False) -> int:
        """Число актуальных недоставок текущим получателям; при запросе вернуть в очередь."""
        if not recipients:
            return 0
        slots = ",".join("?" for _ in recipients)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with self._conn:
            rows = self._conn.execute(
                f"""SELECT d.post_id, d.chat_id FROM deliveries d JOIN posts p ON p.id = d.post_id
                    WHERE d.delivered = 0 AND d.attempts >= ? AND d.chat_id IN ({slots})
                    AND julianday(p.fetched_at) >= julianday(?)
                    AND coalesce(julianday(p.published_at), julianday(p.fetched_at)) >= julianday(?)""",
                (attempts, *recipients, cutoff, cutoff),
            ).fetchall()
            if requeue:
                self._conn.executemany(
                    "UPDATE deliveries SET attempts = 0 WHERE post_id = ? AND chat_id = ?", rows)
                self._conn.executemany(
                    "UPDATE posts SET sent = 0, excluded_by = NULL, send_attempts = 0 WHERE id = ?",
                    [(post_id,) for post_id in {r["post_id"] for r in rows}],
                )
        return len(rows)

    def any_delivered(self, row_id: int) -> bool:
        return bool(self._conn.execute(
            "SELECT 1 FROM deliveries WHERE post_id = ? AND delivered = 1 LIMIT 1",
            (row_id,),
        ).fetchone())

    def give_up(self, row_id: int, reason: str) -> None:
        """Помечает запись как безнадёжную, чтобы она вышла из очереди."""
        self._conn.execute(
            "UPDATE posts SET sent = -1, excluded_by = ? WHERE id = ?",
            (f"отправка не удалась: {reason}", row_id),
        )
        self._conn.commit()

    # ── настройки категорий ────────────────────────────────────────────

    def seed_categories(self, defaults: dict[str, tuple[str, bool]]) -> None:
        for key, (title, enabled) in defaults.items():
            self._conn.execute(
                "INSERT OR IGNORE INTO category_state (key, enabled, title) VALUES (?, ?, ?)",
                (key, int(enabled), title),
            )
        self._conn.commit()

    def category_enabled(self, key: str, fallback: bool) -> bool:
        row = self._conn.execute(
            "SELECT enabled FROM category_state WHERE key = ?", (key,)
        ).fetchone()
        return bool(row["enabled"]) if row else fallback

    def set_category_enabled(self, key: str, enabled: bool) -> None:
        self._conn.execute(
            """INSERT INTO category_state (key, enabled) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET enabled = excluded.enabled""",
            (key, int(enabled)),
        )
        self._conn.commit()

    def all_category_states(self) -> dict[str, bool]:
        rows = self._conn.execute("SELECT key, enabled FROM category_state").fetchall()
        return {r["key"]: bool(r["enabled"]) for r in rows}

    def custom_keywords(self, category_key: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT keyword FROM custom_keywords WHERE category_key = ?",
            (category_key,),
        ).fetchall()
        return [r["keyword"] for r in rows]

    def add_custom_keyword(self, category_key: str, keyword: str) -> bool:
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO custom_keywords (category_key, keyword) VALUES (?, ?)",
            (category_key, keyword.lower().strip()),
        )
        self._conn.commit()
        return bool(cur.rowcount)

    def remove_custom_keyword(self, category_key: str, keyword: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM custom_keywords WHERE category_key = ? AND keyword = ?",
            (category_key, keyword.lower().strip()),
        )
        self._conn.commit()
        return bool(cur.rowcount)

    # ── произвольные пары ключ-значение ───────────────────────────────

    def get_kv(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute(
            """INSERT INTO kv (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )
        self._conn.commit()
