from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

import tomllib
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.toml"


@dataclass(frozen=True)
class Secrets:
    telegram_token: str
    owner_id: int
    recipients: list[int]
    deepseek_api_key: str | None
    app_env: str


@dataclass(frozen=True)
class Category:
    key: str
    title: str
    base: bool
    enabled: bool
    keywords: list[str]
    min_salary: int = 0


@dataclass(frozen=True)
class Channel:
    name: str
    url: str
    kind: str  # "job" | "entrepreneur"
    enabled: bool


@dataclass(frozen=True)
class Settings:
    poll_interval_seconds: int
    check_every_minutes: int
    posts_per_channel: int
    max_age_hours: int
    throttle_seconds: float
    categories: dict[str, Category]
    exclude_words: list[str]
    soft_exclude_words: list[str]
    channels: list[Channel]
    sources_enabled: bool
    freelancly_sections: list[str]
    draft_profile: str = ""


def load_secrets() -> Secrets:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    owner_raw = os.getenv("OWNER_ID", "").strip()
    if not owner_raw.isdigit():
        raise RuntimeError("OWNER_ID должен быть числом (см. .env.example)")
    owner_id = int(owner_raw)
    # RECIPIENTS — через запятую, кому шлём заказы. Если пусто — OWNER_ID.
    recipients_raw = os.getenv("RECIPIENTS", "").strip()
    ids = [int(x) for x in recipients_raw.split(",") if x.strip().isdigit()]
    return Secrets(
        telegram_token=token,
        owner_id=owner_id,
        recipients=ids or [owner_id],
        deepseek_api_key=os.getenv("DEEPSEEK_API_KEY") or None,
        app_env=os.getenv("APP_ENV", "dev"),
    )


def load_settings(path: Path = CONFIG_PATH) -> Settings:
    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    categories: dict[str, Category] = {}
    for key, data in raw.get("categories", {}).items():
        categories[key] = Category(
            key=key,
            title=str(data.get("title", key)).strip(),
            base=bool(data.get("base", False)),
            enabled=bool(data.get("enabled", True)),
            keywords=[str(w).lower() for w in data.get("keywords", [])],
            min_salary=int(data.get("min_salary", 0)),
        )

    channels: list[Channel] = []
    for item in raw.get("sources", {}).get("channel", []):
        channels.append(
            Channel(
                name=str(item["name"]),
                url=str(item["url"]),
                kind=str(item.get("type", "job")),
                enabled=bool(item.get("enabled", True)),
            )
        )

    behavior = raw.get("behavior", {})
    sources = raw.get("sources", {})
    return Settings(
        draft_profile=str(raw.get("drafts", {}).get("profile", "")).strip(),
        poll_interval_seconds=int(raw.get("telegram", {}).get("poll_interval_seconds", 30)),
        check_every_minutes=int(behavior.get("check_every_minutes", 10)),
        posts_per_channel=int(behavior.get("posts_per_channel", 30)),
        max_age_hours=int(behavior.get("max_age_hours", 72)),
        throttle_seconds=float(behavior.get("throttle_seconds", 2.0)),
        categories=categories,
        exclude_words=[str(w).lower() for w in raw.get("exclude", {}).get("words", [])],
        soft_exclude_words=[str(w).lower() for w in raw.get("exclude", {}).get("soft_words", [])],
        channels=channels,
        sources_enabled=bool(sources.get("enabled", True)),
        freelancly_sections=[str(s) for s in sources.get("freelancly_sections", [])],
    )


def ensure_env_permissions() -> None:
    """На Unix ограничиваем права на .env до 600, чтобы ключи не читались другими."""
    if os.name == "nt":
        return
    env_path = BASE_DIR / ".env"
    if env_path.exists():
        env_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
