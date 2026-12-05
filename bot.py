from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from filter import classify
from drafts import on_draft
from settings import Settings, ensure_env_permissions, load_secrets, load_settings
from sources import kwork_mail
from sources.freelancly import fetch_section
from sources.telegram import fetch_channel
from store import Post, Store

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "jobfinder.db"

# Сколько раз пытаться отправить заказ, прежде чем снять его с очереди.
MAX_SEND_ATTEMPTS = 5


def _is_too_old(published_at: str | None, max_age_hours: int) -> bool:
    """True, если пост старше max_age_hours. Посты без даты старыми не считаются."""
    if not published_at:
        return False
    try:
        dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt) > timedelta(hours=max_age_hours)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("jobfinder")

# httpx на INFO пишет полный URL запроса, а в URL Telegram лежит токен бота.
# Поднимаем уровень до WARNING, чтобы токен не попадал в journald.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# ─── сбор заказов ──────────────────────────────────────────────────────────


# Сколько проходов подряд без единого полученного поста считать поломкой
# источника (вёрстка сайта поменялась, каналы недоступны) и предупредить владельца.
_SILENCE_THRESHOLD = 3


@dataclass
class RunStats:
    found: int = 0
    delivered: int = 0
    source_errors: int = 0


async def collect(ctx: ContextTypes.DEFAULT_TYPE) -> RunStats | None:
    data = ctx.application.bot_data
    lock = data.setdefault("collect_lock", asyncio.Lock())
    if lock.locked():
        return None
    async with lock:
        stats = RunStats()
        await _collect(ctx, stats)
        data["store"].set_kv("last_run", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        return stats


async def _collect(ctx: ContextTypes.DEFAULT_TYPE, stats: RunStats) -> None:
    settings: Settings = ctx.application.bot_data["settings"]
    store: Store = ctx.application.bot_data["store"]

    # Сначала повторяем то, что не удалось отправить в прошлый раз
    # (Telegram временно не ответил, лимит на сообщения и т.п.) — иначе
    # такой заказ потерян навсегда: он уже лежит в posts и post_seen()
    # больше не даст его обработать как новый.
    # max_attempts спасает от вечного ретрая, если получатель заблокировал
    # бота: после N попыток запись снимается с очереди.
    for row in store.pending(max_attempts=MAX_SEND_ATTEMPTS, max_age_hours=settings.max_age_hours):
        pending_post = Post(
            source=row["source"],
            post_id=row["post_id"],
            url=row["url"],
            text=row["text"],
            published_at=row["published_at"],
        )
        categories = row["categories"].split(",") if row["categories"] else []
        stats.delivered += await _send_order(ctx, row["id"], pending_post, categories, "job", row["source"])

    # Состояния категорий читаем один раз за проход: внутри прохода они
    # не меняются, а вызов на каждый из 15 источников — лишние запросы к БД.
    ctx.application.bot_data["_category_states"] = store.all_category_states()

    total_fetched = 0
    if not settings.sources_enabled:
        log.info("sources.enabled = false, пропускаю обход источников")
        return

    if kwork_mail.enabled():
        try:
            posts, cursor = await asyncio.to_thread(
                kwork_mail.fetch_mail, store.get_kv("kwork_mail_cursor") or "", settings.max_age_hours
            )
        except Exception as exc:
            log.warning("Kwork IMAP: %s", type(exc).__name__)
            _source_health(store, "kwork", error="ошибка чтения почты")
            stats.source_errors += 1
        else:
            total_fetched += len(posts)
            await _process_posts(ctx, posts, "job", "kwork", stats)
            store.set_kv("kwork_mail_cursor", cursor)
            _source_health(store, "kwork", count=len(posts), incremental=True)

    async with httpx.AsyncClient(follow_redirects=True) as client:
        # 1. Агрегатор freelancly — основной поток (FL.ru, Kwork, Freelance.ru).
        for section in settings.freelancly_sections:
            source = f"freelancly/{section}"
            try:
                posts = await fetch_section(client, section)
            except Exception as exc:  # noqa: BLE001
                log.warning("freelancly/%s: %s", section, exc)
                _source_health(store, source, error="ошибка чтения")
                stats.source_errors += 1
                posts = []
            else:
                _source_health(store, source, count=len(posts))
            if not posts:
                log.warning("freelancly/%s: заказы не получены", section)
            total_fetched += len(posts)
            await _process_posts(ctx, posts, "job", source, stats)
            await asyncio.sleep(settings.throttle_seconds)

        # 2. Telegram-каналы — дополнительный поток.
        for channel in settings.channels:
            if not channel.enabled:
                continue
            result = await fetch_channel(client, channel.name, channel.kind)
            if result.error:
                _source_health(store, channel.name, error=result.error[:100])
                stats.source_errors += 1
                log.warning("источник %s: %s", channel.name, result.error)
                await asyncio.sleep(settings.throttle_seconds)
                continue
            # posts_per_channel: сколько последних постов канала смотрим за
            # проход. t.me/s/<канал> и так отдаёт не больше ~20, но ограничение
            # из конфига должно реально что-то ограничивать, а не просто лежать.
            posts = result.posts[: settings.posts_per_channel]
            _source_health(store, channel.name, count=len(result.posts))
            total_fetched += len(posts)
            await _process_posts(ctx, posts, channel.kind, channel.name, stats)
            await asyncio.sleep(settings.throttle_seconds)

    has_feeds = bool(settings.freelancly_sections or any(c.enabled for c in settings.channels))
    stalled = total_fetched == 0 and (has_feeds or stats.source_errors > 0)
    await _check_silence(ctx, stalled)


def _source_health(
    store: Store, source: str, *, count: int = 0, error: str = "", incremental: bool = False
) -> None:
    store.set_kv(f"source_error:{source}", error)
    if error:
        store.set_kv(f"misses:{source}", "0")
        return

    now = datetime.now(timezone.utc).strftime("%d.%m %H:%M UTC")
    store.set_kv(f"last_success:{source}", now)
    message = f"новых проектов: {count}" if incremental else f"получено {count}"
    store.set_kv(f"health:{source}", message)
    misses = 0 if count or incremental else int(store.get_kv(f"misses:{source}") or 0) + 1
    store.set_kv(f"misses:{source}", str(misses))
    if count:
        store.set_kv(f"last_posts:{source}", now)


async def _check_silence(ctx: ContextTypes.DEFAULT_TYPE, stalled: bool) -> None:
    store: Store = ctx.application.bot_data["store"]
    secrets = ctx.application.bot_data["secrets"]

    streak = int(store.get_kv("empty_streak") or "0")
    streak = streak + 1 if stalled else 0
    store.set_kv("empty_streak", str(streak))

    # Уведомляем только на пороге: шуметь каждый проход при длинной аварии
    # (парсер сломался на несколько дней) — хуже, чем промолчать.
    # Текущее состояние всегда видно в /status.
    if streak == _SILENCE_THRESHOLD:
        try:
            await ctx.bot.send_message(
                chat_id=secrets.owner_id,
                text=(
                    f"⚠️ Источники не отдали ни одного поста за {_SILENCE_THRESHOLD} "
                    "проходов подряд. Похоже, что-то сломалось (вёрстка сайта, "
                    "доступность каналов) — проверьте /check и логи."
                ),
            )
        except Exception as exc:  # noqa: BLE001 — предупреждение не критично
            log.error("не удалось отправить предупреждение о тишине источников: %s", exc)


async def _process_posts(
    ctx: ContextTypes.DEFAULT_TYPE,
    posts: list,
    kind: str,
    channel_name: str,
    stats: RunStats,
) -> None:
    settings: Settings = ctx.application.bot_data["settings"]
    store: Store = ctx.application.bot_data["store"]
    # Состояния категорий передаёт collect(): читать их заново внутри
    # каждого источника — лишние запросы к БД в горячем цикле.
    category_states: dict[str, bool] = ctx.application.bot_data.get(
        "_category_states", {}
    )

    for post in posts:
        # Один заказ из freelancly лежит в нескольких рубриках. Идентифицируем
        # его только по номеру заказа, иначе он придёт повторно из каждой рубрики.
        dedup_source = "freelancly" if post.source.startswith("freelancly/") else post.source
        if store.post_seen(dedup_source, post.post_id):
            continue
        post = Post(
            source=dedup_source,
            post_id=post.post_id,
            url=post.url,
            text=post.text,
            published_at=post.published_at,
            budget=post.budget,
        )

        # Заказы старше N часов не отправляем: при первом запуске
        # иначе вывалится вся история канала.
        too_old = _is_too_old(post.published_at, settings.max_age_hours)

        match = classify(post.text, settings, category_states, budget_hint=post.budget)
        row_id = store.add_post(post, match.categories, "устарел" if too_old else match.excluded_by)
        if row_id is None:
            continue
        stats.found += 1
        if not match.is_relevant or too_old:
            continue
        stats.delivered += await _send_order(ctx, row_id, post, match.categories, kind, channel_name)


async def _send_order(
    ctx: ContextTypes.DEFAULT_TYPE,
    row_id: int,
    post,
    categories: list[str],
    kind: str,
    channel_name: str,
) -> int:
    settings: Settings = ctx.application.bot_data["settings"]
    secrets = ctx.application.bot_data["secrets"]
    store: Store = ctx.application.bot_data["store"]

    labels = []
    for key in categories:
        category = settings.categories.get(key)
        labels.append(category.title if category else key)
    category_line = " · ".join(labels) if labels else "без категории"

    # ZWJ (‍) между эмодзи — без него телеграм рисует два отдельных
    # символа «человек» + «кейс» вместо одного «офисный работник».
    prefix = "🧑‍💼 Предприниматели" if kind == "entrepreneur" else "💼 Заказ"
    text = html.escape(post.text)
    if len(text) > 3000:
        text = text[:3000] + "…"

    body = (
        f"{prefix}\n"
        f"<b>Категории:</b> {html.escape(category_line)}\n"
        f"<b>Источник:</b> @{html.escape(channel_name)}\n"
        f"{'─' * 20}\n"
        f"{text}\n"
        f"{'─' * 20}\n"
        f'<a href="{html.escape(post.url or "")}">Открыть в канале</a>'
    )

    # У каждого получателя — свой try: сбой у одного (заблокировал бота,
    # «chat not found») не должен останавливать рассылку остальным.
    delivered = 0
    last_error = ""
    for chat_id in store.outstanding(row_id, secrets.recipients, MAX_SEND_ATTEMPTS):
        if _is_too_old(post.published_at, settings.max_age_hours):
            if store.any_delivered(row_id):
                store.mark_sent(row_id)
            else:
                store.give_up(row_id, "устарел")
            return delivered
        try:
            await ctx.bot.send_message(
                chat_id=chat_id,
                text=body,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                    "Черновик отклика", callback_data=f"draft:{row_id}"
                )]]) if secrets.deepseek_api_key else None,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        except Exception as exc:  # noqa: BLE001 — не хотим ронять цикл из-за одного получателя
            last_error = str(exc)[:200]
            log.error("не удалось отправить заказ %s получателю %s: %s", row_id, chat_id, exc)
            store.record_delivery(row_id, chat_id, False)
        else:
            store.record_delivery(row_id, chat_id, True)
            delivered += 1
        await asyncio.sleep(0.3)  # не упираться в лимит Telegram на сообщения в секунду

    if not store.outstanding(row_id, secrets.recipients, MAX_SEND_ATTEMPTS):
        if store.any_delivered(row_id):
            store.mark_sent(row_id)
        else:
            store.give_up(row_id, last_error or "исчерпаны попытки")
    return delivered


# ─── команды ───────────────────────────────────────────────────────────────


def _is_owner(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    secrets = ctx.application.bot_data["secrets"]
    user = update.effective_user
    return user is not None and user.id == secrets.owner_id


def _categories_keyboard(settings: Settings, store: Store) -> InlineKeyboardMarkup:
    states = store.all_category_states()
    rows = []
    for key, category in settings.categories.items():
        enabled = states.get(key, category.enabled)
        mark = "✅" if enabled else "⬜"
        rows.append(
            [InlineKeyboardButton(f"{mark} {category.title}", callback_data=f"toggle:{key}")]
        )
    return InlineKeyboardMarkup(rows)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        await update.message.reply_text("Бот приватный.")
        return
    await update.message.reply_text(
        "Бот поиска заказов.\n\n"
        "/categories — включить или выключить категории\n"
        "/status — что происходит сейчас\n"
        "/pause и /resume — остановить и возобновить поиск\n"
        "/retry — вернуть недоставленные сообщения в очередь\n"
        "/check — проверить источники прямо сейчас"
    )


async def cmd_categories(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        return
    settings: Settings = ctx.application.bot_data["settings"]
    store: Store = ctx.application.bot_data["store"]
    await update.message.reply_text(
        "Нажмите на категорию, чтобы включить или выключить:",
        reply_markup=_categories_keyboard(settings, store),
    )


async def on_toggle(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    # Отвечаем в любом случае: иначе у чужого пользователя кнопка
    # будет вечно «крутиться», раз Telegram не получит answerCallbackQuery.
    await query.answer()
    if not _is_owner(update, ctx):
        return
    settings: Settings = ctx.application.bot_data["settings"]
    store: Store = ctx.application.bot_data["store"]

    _, key = query.data.split(":", 1)
    category = settings.categories.get(key)
    if category is None:
        await query.edit_message_text("Категория не найдена.")
        return
    states = store.all_category_states()
    current = states.get(key, category.enabled)
    store.set_category_enabled(key, not current)
    await query.edit_message_reply_markup(reply_markup=_categories_keyboard(settings, store))


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        return
    settings: Settings = ctx.application.bot_data["settings"]
    store: Store = ctx.application.bot_data["store"]
    secrets = ctx.application.bot_data["secrets"]

    paused = store.get_kv("paused") == "1"
    states = store.all_category_states()
    active = [
        c.title
        for key, c in settings.categories.items()
        if states.get(key, c.enabled)
    ]
    last = store.get_kv("last_run") or "ещё не запускался"
    silent = store.get_kv("empty_streak")

    lines = [
        f"Окружение: {secrets.app_env}",
        f"Поиск: {'на паузе' if paused else 'работает'}",
        f"Проверка каждые {settings.check_every_minutes} мин",
        f"Последний проход: {last}",
        f"Активные категории: {', '.join(active) if active else 'нет'}",
        f"Источников подключено: {sum(1 for c in settings.channels if c.enabled)}",
    ]
    if settings.sources_enabled:
        names = [f"freelancly/{section}" for section in settings.freelancly_sections]
        names.extend(c.name for c in settings.channels if c.enabled)
        if kwork_mail.enabled():
            names.append("kwork")
        for name in names:
            last_success = store.get_kv(f"last_success:{name}")
            error = store.get_kv(f"source_error:{name}")
            state = store.get_kv(f"health:{name}") if last_success else None
            last_posts = store.get_kv(f"last_posts:{name}") or "ещё не было"
            misses = int(store.get_kv(f"misses:{name}") or 0) if last_success else 0
            warning = f" ⚠️ без постов {misses} проверок" if misses >= _SILENCE_THRESHOLD else ""
            outcome = f"ошибка: {error}" if error else state or "ещё не проверялся"
            lines.append(
                f"{name}: {outcome}\n"
                f"  Успешная проверка: {last_success or 'ещё не было'} · "
                f"Последняя находка: {last_posts}{warning}"
            )
    failed = store.retryable_deliveries(secrets.recipients, MAX_SEND_ATTEMPTS, settings.max_age_hours)
    lines.append(f"Недоставленных сообщений с исчерпанными попытками (актуальные): {failed}")
    if failed:
        lines.append("/retry — вернуть их в очередь")
    if silent and silent != "0":
        lines.append(
            f"⚠️ Источники молчат уже {silent} проход(ов) подряд — "
            f"возможно, сломались каналы или вёрстка агрегатора."
        )
    await update.message.reply_text("\n".join(lines))


async def cmd_pause(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        return
    store: Store = ctx.application.bot_data["store"]
    store.set_kv("paused", "1")
    await update.message.reply_text("Поиск остановлен. /resume — возобновить.")


async def cmd_resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        return
    store: Store = ctx.application.bot_data["store"]
    store.set_kv("paused", "0")
    await update.message.reply_text("Поиск возобновлён.")


async def cmd_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        return
    data = ctx.application.bot_data
    lock = data.setdefault("collect_lock", asyncio.Lock())
    if lock.locked():
        await update.message.reply_text("Идёт проверка. Повторите /retry после её окончания.")
        return
    async with lock:
        count = data["store"].retryable_deliveries(
            data["secrets"].recipients, MAX_SEND_ATTEMPTS, data["settings"].max_age_hours,
            requeue=True,
        )
    await update.message.reply_text(
        f"Возвращено в очередь: {count}. Отправка при следующей проверке."
        if count else "Актуальных сообщений для повторной отправки нет."
    )


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update, ctx):
        return
    store: Store = ctx.application.bot_data["store"]
    if store.get_kv("paused") == "1":
        await update.message.reply_text("Поиск на паузе, сначала /resume.")
        return
    stats = await collect(ctx)
    if stats is None:
        await update.message.reply_text("Проверка уже идёт.")
    else:
        await update.message.reply_text(
            f"Новых постов: {stats.found}. Доставлено сообщений: {stats.delivered}. "
            f"Ошибок источников: {stats.source_errors}."
        )


async def scheduled(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    store: Store = ctx.application.bot_data["store"]
    if store.get_kv("paused") == "1":
        return
    await collect(ctx)


# ─── запуск ────────────────────────────────────────────────────────────────


def main() -> None:
    ensure_env_permissions()
    secrets = load_secrets()
    if not secrets.telegram_token:
        raise SystemExit("Нет TELEGRAM_BOT_TOKEN. Скопируйте .env.example в .env и заполните.")

    settings = load_settings()
    store = Store(DB_PATH)
    store.seed_categories(
        {key: (c.title, c.enabled) for key, c in settings.categories.items()}
    )

    app = Application.builder().token(secrets.telegram_token).build()
    app.bot_data["settings"] = settings
    app.bot_data["store"] = store
    app.bot_data["secrets"] = secrets

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("categories", cmd_categories))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("check", cmd_check, block=False))
    app.add_handler(CallbackQueryHandler(on_toggle, pattern=r"^toggle:"))
    app.add_handler(CallbackQueryHandler(on_draft, pattern=r"^draft:[1-9][0-9]{0,17}$", block=False))

    app.job_queue.run_repeating(
        scheduled,
        interval=settings.check_every_minutes * 60,
        first=5,
    )

    log.info("запуск, проверка каждые %s мин", settings.check_every_minutes)
    # Telegram держит запрос открытым до timeout и возвращает его сразу при нажатии.
    app.run_polling(timeout=settings.poll_interval_seconds, poll_interval=0, drop_pending_updates=True)


if __name__ == "__main__":
    main()
