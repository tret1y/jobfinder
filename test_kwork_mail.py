import unittest
from email.message import EmailMessage

from sources.kwork_mail import parse_projects


class KworkMailTests(unittest.TestCase):
    def message(self, body, subtype):
        message = EmailMessage()
        message["Subject"] = "Новый проект Python"
        message["Date"] = "Sat, 05 Dec 2026 10:00:00 +0000"
        message.set_content(body, subtype=subtype)
        return message.as_bytes()

    def test_html_digest(self):
        raw = self.message('<a href="https://kwork.ru/projects/12/view?ref=mail">Python API</a>'
                           '<a href="https://kwork.ru/projects/12">Подробнее</a>'
                           '<a href="https://example.org/projects/13">Чужая ссылка</a>'
                           '<a href="https://kwork.ru/projects/14">Лендинг</a>', "html")
        posts = parse_projects(raw)
        self.assertEqual([p.post_id for p in posts], ["12", "14"])
        self.assertEqual(posts[0].text, "Python API")
        self.assertEqual(posts[0].url, "https://kwork.ru/projects/12")

    def test_plain(self):
        post, = parse_projects(self.message("Python API https://kwork.ru/projects/99", "plain"))
        self.assertEqual(post.text, "Python API")
        self.assertEqual(post.published_at, "2026-12-05T10:00:00+00:00")

    def test_digest_offer_links(self):
        raw = self.message('<table><tr><td><a href="https://kwork.ru/new_offer?project=42">'
                           'ИИ-визуализация</a><p>Дизайн</p></td><td>Покупатель</td>'
                           '<td>30 000 ₽</td></tr></table>', "html")
        post, = parse_projects(raw)
        self.assertEqual(post.url, "https://kwork.ru/projects/42")
        self.assertEqual(post.budget, "30 000 ₽")
        self.assertIn("ИИ-визуализация", post.text)
