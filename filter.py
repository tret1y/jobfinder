from __future__ import annotations

import re
from dataclasses import dataclass, field

from settings import Category, Settings

# Короткие ключи опасно искать подстрокой: «бота с» найдётся в «работа с»,
# «ии» — в «информации», «api» — в «rapid». Для них требуем границы слова.
_LATIN_SHORT = re.compile(r"^[a-z0-9.#+]{1,4}$")
_CYRILLIC_SHORT = re.compile(r"^[а-яё]{1,4}$")

# Словесная граница: слева и справа не должно быть буквы или цифры
# (латиница, кириллица). Дефис и точка считаются границей.
_BOUNDARY_LEFT = r"(?<![a-zа-яё0-9])"
_BOUNDARY_RIGHT = r"(?![a-zа-яё0-9])"

# Число с разделением групп пробелом/неразрывным пробелом («70 000», «1 500 000»)
# либо просто 2-6 цифр подряд («70000», «50»).
_NUMBER = r"\d{1,3}(?:[\s ]\d{3})+|\d{2,6}"
# Суффиксы, умножающие число на 1000 («50к», «50k», «50 тыс», «50 т.р»).
_MULTIPLIER_SUFFIX = r"(?:к|k|тыс\.?|т\.?р\.?|тр)"
# Суффиксы, просто обозначающие рубли, без умножения.
_CURRENCY_SUFFIX = r"(?:руб\.?|₽|р\.)"
_SUFFIX = rf"(?:{_MULTIPLIER_SUFFIX}|{_CURRENCY_SUFFIX})"
# Слова, после которых число — почти наверняка сумма оплаты, а не что-то
# другое (телефон, год, количество). Без них просто число ≥1000 в тексте
# слишком часто оказывается номером телефона или датой.
_MARKER = (
    r"(?:бюджет|оплата|ставка|гонорар|цена|стоимость|сумма|зарплата|з/?п|"
    r"выплата|вознаграждение|доход|заплач\w*|плат\w*)"
)

# Между маркером и числом допустимо до трёх коротких слов: «цена вопроса —
# 50000», «бюджет составляет 70000», «сумма сделки 65000». Чистое жадное
# `\s*\S+\s*` ломалось на формулировках, где число отделено словами.
_GAP = r"(?:[^\d]{1,40}?)"

# Число после маркера оплаты: суффикс необязателен («бюджет 50 000»).
_MARKER_SALARY = re.compile(
    rf"{_MARKER}{_GAP}({_NUMBER})\s*({_SUFFIX})?",
    re.IGNORECASE,
)
# Число с явным денежным суффиксом само по себе маркер («70 000 ₽», «50к»).
_SUFFIXED_SALARY = re.compile(
    rf"({_NUMBER})\s*({_SUFFIX})",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    return text.lower().replace("ё", "е")


def _matches(text: str, keyword: str) -> bool:
    keyword = keyword.lower().replace("ё", "е")
    # Для коротких ключей («ии», «api», «бот») требуем совпадение целым словом.
    # Иначе «ии» найдётся в «информации», а «бота» — в «работе».
    if _LATIN_SHORT.match(keyword) or _CYRILLIC_SHORT.match(keyword):
        pattern = rf"{_BOUNDARY_LEFT}{re.escape(keyword)}{_BOUNDARY_RIGHT}"
        return re.search(pattern, text) is not None
    return keyword in text


def _max_salary(text: str) -> int | None:
    """Наибольшая сумма, упомянутая в тексте рядом с маркером оплаты или
    денежным суффиксом. Голые числа («тел. 8999...», «до 2026 года»)
    не считаются: без маркера и суффикса слишком легко спутать с чем угодно.
    None, если суммы не нашлось.
    """
    best: int | None = None
    for pattern in (_MARKER_SALARY, _SUFFIXED_SALARY):
        for match in pattern.finditer(text):
            digits = re.sub(r"[\s ]", "", match.group(1))
            suffix = (match.group(2) or "").strip().lower().rstrip(".")
            value = int(digits)
            if suffix in {"к", "k", "тыс", "т.р", "тр", "т.р."}:
                value *= 1000
            # Отсекаем совсем мелкие числа — случайный год/количество,
            # попавшее под маркер («бюджет на 2026 год»).
            if value < 1000:
                continue
            # Отсекаем год: «бюджет на 2026 год» — это не сумма.
            if 1900 <= value <= 2100 and not suffix:
                tail = text[match.end(): match.end() + 12]
                if re.search(r"\s*(год|года|году|г\.)", tail):
                    continue
            if best is None or value > best:
                best = value
    return best


def _budget_salary(budget_hint: str) -> int | None:
    """Сумма из структурного поля бюджета источника (например, карточки
    freelancly) — там маркер не нужен, вся строка уже про деньги.
    """
    flat = _normalize(budget_hint)
    best: int | None = None
    for match in re.finditer(rf"({_NUMBER})\s*({_SUFFIX})?", flat, re.IGNORECASE):
        digits = re.sub(r"[\s ]", "", match.group(1))
        suffix = (match.group(2) or "").strip().lower().rstrip(".")
        value = int(digits)
        if suffix in {"к", "k", "тыс", "т.р", "тр", "т.р."}:
            value *= 1000
        if value < 100:
            continue
        if best is None or value > best:
            best = value
    return best


@dataclass
class MatchResult:
    text: str
    categories: list[str] = field(default_factory=list)
    excluded_by: str | None = None
    low_salary: bool = False
    salary: int | None = None

    @property
    def is_relevant(self) -> bool:
        return self.excluded_by is None and bool(self.categories)


def classify(
    text: str,
    settings: Settings,
    category_states: dict[str, bool] | None = None,
    budget_hint: str | None = None,
) -> MatchResult:
    """Определяет категории заказа и проверяет стоп-слова.

    category_states — состояние категорий из бота (/categories), с ним
    выключенная владельцем категория реально не участвует в поиске, а не
    только пропадает из клавиатуры. Без него используется enabled из конфига.

    budget_hint — бюджет из структурного поля источника (например, карточки
    freelancly), если он есть. Сумма оттуда надёжнее, чем выловленная из
    произвольного текста поста.
    """
    flat = _normalize(text)
    result = MatchResult(text=text)

    # Жёсткие стоп-слова отбрасывают заказ сразу, независимо от категорий.
    for word in settings.exclude_words:
        if _matches(flat, word):
            result.excluded_by = word
            return result

    if budget_hint:
        result.salary = _budget_salary(budget_hint)
    if result.salary is None:
        result.salary = _max_salary(flat)

    for key, category in settings.categories.items():
        enabled = category_states.get(key, category.enabled) if category_states else category.enabled
        if not enabled:
            continue
        for keyword in category.keywords:
            if _matches(flat, keyword):
                if category.min_salary:
                    if result.salary is None or result.salary < category.min_salary:
                        result.low_salary = True
                        break
                result.categories.append(key)
                break

    # Мягкие стоп-слова («дизайн», «подписчики», дубли ключей admin/copywrite)
    # отбрасывают заказ только если ни одна категория не сработала — иначе
    # они глушат настоящие заказы чаще, чем ловят мусор.
    if not result.categories:
        for word in settings.soft_exclude_words:
            if _matches(flat, word):
                result.excluded_by = word
                break

    return result


def enabled_categories(settings: Settings) -> list[Category]:
    return [c for c in settings.categories.values() if c.enabled]
