import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import sports_to_rss as rss


class SportsToRssTests(unittest.TestCase):
    def test_ignores_author_from_authors_list_by_name_and_id(self):
        post_without_blog = {
            "id": 3691935,
            "title": "«Эльче» – «Севилья»: остановят ли хозяева андалусийцев?",
            "desktop_url": "https://www.sports.ru/football/blogs/3691935.html",
            "published": {"timestamp": 1796797440},
            "blog": {},
            "authors": [
                {
                    "id": 1117427011,
                    "name": "Андрей Макаров",
                    "nick": "Андрей Макаров",
                    "url": "https://www.sports.ru/profile/1117427011/",
                }
            ],
        }
        self.assertTrue(rss.is_ignored_post(post_without_blog, ["андрей макаров"], []))
        self.assertTrue(rss.is_ignored_post(post_without_blog, ["1117427011"], []))
        self.assertFalse(rss.is_ignored_post(post_without_blog, ["макар"], []))

    def test_exact_blog_match_does_not_hit_substrings(self):
        good_post = {
            "id": 1,
            "title": "Разбор матча",
            "blog": {"id": 10, "name": "Футбольный IQ ", "webname": "iq"},
            "authors": [{"id": 20, "name": "Илья Егоров"}],
        }
        self.assertFalse(rss.is_ignored_post(good_post, ["футбол"], []))
        self.assertFalse(rss.is_ignored_post(good_post, ["илья"], []))
        self.assertTrue(rss.is_ignored_post(good_post, ["футбольный iq"], []))

    def test_load_ignore_list_supports_optional_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ignore.txt"
            p.write_text(
                "Блог: 18-й номер\nАвтор: Андрей Макаров\ntitle: Где смотреть\n",
                encoding="utf-8",
            )
            channels, titles = rss.load_ignore_list(p)
        self.assertEqual(channels, ["18-й номер", "андрей макаров"])
        self.assertEqual(titles, ["где смотреть"])

    def test_sochi_word_boundary_prevents_false_positives(self):
        euro_post = {
            "title": "В прессу просочилась информация о новом контракте Салаха",
            "brief": "Журналисты сочинили красивую историю про «Ливерпуль».",
            "blog": {"name": "Англия, Англия"},
        }
        rpl_post = {
            "title": "«Сочи» обыграл соперника в домашнем матче",
            "brief": "Обзор игры на стадионе «Фишт».",
            "blog": {"name": "Южный футбол"},
        }
        regional_ru_post = {
            "title": "Бодро на отдых",
            "brief": "",
            "blog": {
                "name": "Текстильный Край",
                "subtitle": "Обзоры матчей Первой лиги и Кубка России",
            },
        }
        self.assertFalse(rss.is_russian_football(euro_post))
        self.assertTrue(rss.is_russian_football(rpl_post))
        self.assertTrue(rss.is_russian_football(regional_ru_post))

    def test_build_feed_renders_smart_brief_and_author_for_blogless_posts(self):
        posts = [
            {
                "id": 3691935,
                "title": "«Эльче» – «Севилья»",
                "desktop_url": "https://www.sports.ru/football/blogs/3691935.html",
                "published": {"timestamp": 1796797440},
                "brief": "",
                "smart_brief": "Анонс пятничного матча Ла Лиги.",
                "blog": {},
                "authors": [{"id": 1117427011, "name": "Андрей Макаров"}],
            },
            {
                "id": 3692241,
                "title": "Колонка Лукомского",
                "desktop_url": "https://www.sports.ru/football/blogs/3692241.html",
                "published": {"timestamp": 1796831100},
                "brief": "Жозе верил в Микеля.",
                "blog": {"id": 50, "name": "Англия, Англия "},
                "authors": [{"id": 99, "name": "Вадим Лукомский"}],
            },
        ]
        raw_xml = rss.build_feed(posts, "all")
        root = ET.fromstring(raw_xml)
        items = root.findall("./channel/item")
        self.assertEqual(len(items), 2)

        first_desc = items[0].findtext("description")
        self.assertIn("Анонс пятничного матча Ла Лиги.", first_desc)
        self.assertIn("Автор: Андрей Макаров", first_desc)
        self.assertNotIn("<p></p>", first_desc)
        self.assertEqual(
            items[0].findtext(f"{{{rss.DC_NS}}}creator"),
            "Андрей Макаров",
        )
        self.assertEqual(
            items[0].findtext("guid"),
            "https://www.sports.ru/football/blogs/3691935.html",
        )

        second_desc = items[1].findtext("description")
        self.assertIn("Блог: Англия, Англия | Автор: Вадим Лукомский", second_desc)
        self.assertEqual(
            items[1].findtext(f"{{{rss.DC_NS}}}creator"),
            "Англия, Англия · Вадим Лукомский",
        )
        self.assertEqual(items[1].findtext("category"), "Англия, Англия")


if __name__ == "__main__":
    unittest.main()
