#!/usr/bin/env python3
"""Convert Sports.ru football blog listings to RSS 2.0. Python 3.9+."""
import argparse
import gzip
import json
import ssl
import time
from html import escape, unescape
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

API = "https://www.sports.ru/core/post/list/"
PAGE = "https://www.sports.ru/football/blogs/"
DEFAULT_IGNORE_FILE = Path(__file__).resolve().parent / "ignore_list.txt"

# Маркеры для исключения материалов о российском футболе
RU_STOPWORDS = {
    "рпл", "спартак", "зенит", "цска", "локомотив", "краснодар",
    "динамо москва", "ростов", "рубин", "крылья советов", "ахмат",
    "пари нн", "факел", "оренбург", "балтика", "сочи", "химки",
    "сборная россии", "первая лига", "фнл", "кубок россии", "дзюба"
}


def load_ignore_list(path):
    """Загружает правила игнорирования каналов, авторов и заголовков из текстового файла."""
    if not path.is_file():
        return [], []
    channel_rules = []
    title_rules = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        lowered = line.lower()
        if lowered.startswith("title:"):
            phrase = lowered[6:].strip()
            if phrase:
                title_rules.append(phrase)
        else:
            channel_rules.append(lowered)
    return channel_rules, title_rules


def is_russian_football(post):
    """Проверяет, относится ли пост к российскому футболу по заголовку и тегам."""
    tags = " ".join(t.get("name", "").lower() for t in post.get("tags", []))
    title = unescape(post.get("title") or "").lower()
    brief = unescape(post.get("brief") or "").lower()
    blog_name = (post.get("blog") or {}).get("name", "").lower()

    text_to_check = f"{title} {tags} {brief} {blog_name}"
    return any(stopword in text_to_check for stopword in RU_STOPWORDS)


def is_ignored_post(post, channel_rules, title_rules):
    """Проверяет, попадает ли блог, автор, ID профиля или заголовок под правила ignore_list.txt."""
    title = unescape(post.get("title") or "").lower()
    if any(phrase in title for phrase in title_rules):
        return True

    if not channel_rules:
        return False

    blog = post.get("blog") or {}
    author = post.get("author") or {}
    user = post.get("user") or {}

    names = [
        (blog.get("name") or "").lower(),
        (author.get("name") or "").lower(),
        (user.get("name") or "").lower(),
    ]
    ids = {
        str(blog.get("id") or ""),
        str(author.get("id") or ""),
        str(user.get("id") or ""),
    }
    urls = " ".join([
        (blog.get("desktop_url") or "").lower(),
        (author.get("desktop_url") or "").lower(),
        (user.get("desktop_url") or "").lower(),
    ])

    for rule in channel_rules:
        if rule.isdigit():
            if rule in ids or f"/{rule}/" in urls or f"/{rule}." in urls:
                return True
        else:
            if any(rule in name for name in names if name):
                return True

    return False


def fetch_json_with_retry(url, context, retries=4, delay=5):
    """Выполняет GET-запрос с повторными попытками при 502/503/504 и сетевых таймаутах."""
    last_error = None
    for attempt in range(1, retries + 1):
        request = Request(
            url,
            headers={
                "User-Agent": "SportsBlogRSS/1.0",
                "Accept": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=30, context=context) as response:
                body = response.read()
            if body.startswith(b"\x1f\x8b"):
                body = gzip.decompress(body)
            return json.loads(body)
        except HTTPError as e:
            last_error = e
            if e.code not in {429, 500, 502, 503, 504} or attempt == retries:
                raise
            wait = delay * attempt
            print(f"HTTP {e.code} от Sports.ru, повтор {attempt}/{retries} через {wait} сек...")
            time.sleep(wait)
        except (URLError, TimeoutError, OSError) as e:
            last_error = e
            if attempt == retries:
                raise
            wait = delay * attempt
            print(f"Сетевой таймаут ({e}), повтор {attempt}/{retries} через {wait} сек...")
            time.sleep(wait)
    raise last_error


def fetch_posts(mode, pages, hours=48, channel_rules=(), title_rules=()):
    posts = {}
    cursor = None
    cutoff = datetime.now(timezone.utc).timestamp() - hours * 3600
    context = ssl.create_default_context()
    # Some macOS Python installations do not configure a default CA bundle.
    if ssl.get_default_verify_paths().cafile is None and Path("/etc/ssl/cert.pem").is_file():
        context.load_verify_locations(cafile="/etc/ssl/cert.pem")
    for _ in range(pages):
        args = {
            "filter": {
                "type": "section-name",
                "name": "football",
                "sub-name": "",
                "article_type": mode,
            }
        }
        if cursor is not None:
            args["feeding"] = {"type": "time", "last_published": cursor}
        url = API + "?" + urlencode({"args": json.dumps(args, separators=(",", ":"))})
        data = fetch_json_with_retry(url, context)
        if not isinstance(data, dict) or not isinstance(data.get("documents"), list):
            raise ValueError("Unexpected API response; previous RSS file was preserved")
        for post in data["documents"]:
            if not post.get("is_draft") and not post.get("is_hidden"):
                if post["published"]["timestamp"] >= cutoff:
                    if not is_russian_football(post) and not is_ignored_post(post, channel_rules, title_rules):
                        posts[str(post["id"])] = post
        next_cursor = data.get("last_published")
        if not data.get("has_more_documents") or (next_cursor and next_cursor <= cutoff):
            break
        if not next_cursor or (cursor is not None and next_cursor >= cursor):
            raise ValueError("API pagination stopped advancing; previous RSS file was preserved")
        cursor = next_cursor
        time.sleep(0.3)
    else:
        raise ValueError("Page limit reached before the requested time window; increase --pages")
    if not posts:
        raise ValueError("No posts returned; previous RSS file was preserved")
    return sorted(posts.values(), key=lambda p: p["published"]["timestamp"], reverse=True)


def build_feed(posts, mode):
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    for tag, value in [
        ("title", "Sports.ru — европейский футбол: " + ("новые статьи" if mode == "all" else "популярные статьи")),
        ("link", PAGE + ("#new" if mode == "all" else "#best")),
        ("description", "Лента статей из раздела блогов Sports.ru (без РПЛ). Неофициальный конвертер."),
        ("language", "ru"),
        ("ttl", "180"),
        ("lastBuildDate", format_datetime(datetime.now(timezone.utc))),
    ]:
        ET.SubElement(channel, tag).text = value
    for post in posts:
        item = ET.SubElement(channel, "item")
        url = post["desktop_url"]
        ET.SubElement(item, "title").text = unescape(post["title"])
        ET.SubElement(item, "link").text = url
        ET.SubElement(item, "guid", isPermaLink="true").text = url
        published = datetime.fromtimestamp(post["published"]["timestamp"], timezone.utc)
        ET.SubElement(item, "pubDate").text = format_datetime(published)
        image_url = (post.get("feed_image") or {}).get("link") or post.get("media_src")
        description = []
        if image_url and image_url.startswith("https://"):
            description.append('<p><img src="' + escape(image_url, quote=True) + '" alt=""></p>')
        description.append("<p>" + escape(unescape(post.get("brief") or "")) + "</p>")

        blog_name = (post.get("blog") or {}).get("name") or ""
        author_obj = post.get("author") or post.get("user") or {}
        author_name = author_obj.get("name") or ""
        author_id = author_obj.get("id") or ""

        meta_parts = []
        if blog_name:
            meta_parts.append(f"Блог: {escape(blog_name)}")
        if author_name:
            id_suffix = f" (ID: {escape(str(author_id))})" if author_id else ""
            meta_parts.append(f"Автор: {escape(author_name)}{id_suffix}")
        if meta_parts:
            description.append("<p><small>" + " | ".join(meta_parts) + "</small></p>")

        description.append('<p><a href="' + escape(url, quote=True) + '">Читать статью на Sports.ru</a></p>')
        ET.SubElement(item, "description").text = "".join(description)
        if blog_name:
            ET.SubElement(item, "category").text = blog_name
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages", type=int, default=100, help="Maximum API pages, 1–100 (default: 100)")
    parser.add_argument("--hours", type=int, default=48, help="Publication window in hours (default: 48)")
    parser.add_argument("--mode", choices=["new", "best"], default="new")
    parser.add_argument("--output", type=Path, default=Path("sports-football.xml"))
    parser.add_argument("--ignore-file", type=Path, default=DEFAULT_IGNORE_FILE, help="Path to ignore list file")
    args = parser.parse_args()
    if not 1 <= args.pages <= 100:
        parser.error("--pages must be between 1 and 100")
    if not 1 <= args.hours <= 720:
        parser.error("--hours must be between 1 and 720")
    mode = "all" if args.mode == "new" else "best"
    channel_rules, title_rules = load_ignore_list(args.ignore_file)
    posts = fetch_posts(mode, args.pages, args.hours, channel_rules, title_rules)
    xml = build_feed(posts, mode)
    ET.fromstring(xml)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_bytes(xml)
    temporary.replace(args.output)
    print(f"Saved {len(posts)} articles to {args.output}")


if __name__ == "__main__":
    main()
