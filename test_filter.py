"""Быстрый тест фильтра: прогоняет примеры через classify и проверяет ожидаемые категории."""
from __future__ import annotations

import unittest

from filter import classify
from settings import load_settings

SAMPLES = [
    ("Нужен Telegram-бот для приёма заявок, Python, FastAPI, бюджет 30 000 ₽", 'software'),
    ("Ищу Flutter-разработчика для Android-приложения, оплата по неделям", 'software'),
    ("Сделать лендинг на Tilda, срочно, 5 000 ₽", 'web'),
    ("Нужен сисадмин, настройка nginx и backup на Ubuntu, удалённо", 'tech'),
    ("Нужно прикрутить LLM к чату, интересует RAG", 'ai'),
    ("Требуется Java-разработчик в офис Москвы, полная занятость", ''),
    ("Ищу копирайтера, рерайт статей, 500 ₽ за текст", 'copywrite'),
    ("Нужен администратор канала, ведение контент-плана, 15 000 ₽ в месяц", ''),
    ("Нужен администратор канала, 60 000 ₽ в месяц, ведение и модерация", 'admin'),
    ("Нужен парсер Ozon, автоматизация выгрузки", 'software'),
    ("Ищу тестировщика для ручного QA мобильного приложения", 'tech'),
    ("Нужен человек для накрутки подписчиков, оплата за результат", ''),

    # Ниже — случаи, которые раньше ломались (см. разбор code review):
    # контент-менеджер/smm дублируют ключи категории admin, а не только
    # стоп-слова — категория должна побеждать мягкий стоп-лист.
    ("Нужен контент-менеджер канала, 80 000 ₽", 'admin'),
    ("Требуется SMM-менеджер для канала, 70 000 ₽", 'admin'),
    # «дизайн» мягкий стоп-слово — не должен глушить реальный веб-заказ.
    ("Сверстать лендинг по готовому дизайну в Figma, 40 000 ₽", 'web'),
    # «подписчиков» мягкий — не должен глушить заказ на бота.
    ("Нужен бот для рассылки, есть база 5000 подписчиков", 'software'),
    # чистый дизайн без категории — должен быть отсеян мягким стоп-словом.
    ("Ищу дизайнера логотипа, 5000 ₽", ''),
    # число без маркера и без суффикса (телефон, год) — не должно считаться зарплатой.
    ("Нужен Python-разработчик, парсинг, тел. 89991234567", 'software'),
    ("Нужен Python-разработчик, парсинг, срок до 2026 года", 'software'),
    # сумма через пробел-разделители тысяч должна читаться целиком, а не куском.
    ("Нужен администратор канала, бюджет 1 500 000 ₽ на год", 'admin'),
    ("Нарисовать логотип для кофейни", ""),
    ("Сделать сайт по готовому дизайну", "web"),
]


class FilterTests(unittest.TestCase):
    def test_examples(self):
        settings = load_settings()
        for text, category in SAMPLES:
            with self.subTest(text=text):
                match = classify(text, settings)
                self.assertEqual(match.categories, [category] if category else [])
                self.assertEqual(match.is_relevant, bool(category))

    def test_salary_and_threshold(self):
        settings = load_settings()
        for amount, expected in [("49 999 ₽", False), ("50 000 ₽", True)]:
            match = classify("Ищу администратора канала, админ канала, оплата " + amount, settings)
            self.assertEqual(match.is_relevant, expected)
        self.assertIsNone(classify("Python, срок до 2026 года", settings).salary)


if __name__ == "__main__":
    unittest.main()
