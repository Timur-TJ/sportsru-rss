#!/usr/bin/env python3
"""Convert Sports.ru football blog listings to RSS 2.0. Python 3.9+."""
import argparse
import gzip
import json
import re
import ssl
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from html import escape, unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

API = "https://www.sports.ru/core/post/list/"
PAGE = "https://www.sports.ru/football/blogs/"
DC_NS = "http://purl.org/dc/elements/1.1/"
DEFAULT_IGNORE_FILE = Path(__file__).resolve().parent / "ignore_list.txt"

ET.register_namespace("dc", DC_NS)

# Маркеры для исключения материалов о российском футболе
RU_STOPWORDS = {
    "рпл", "спартак", "зенит", "цска", "локомотив", "краснодар",
    "динамо москва", "ростов", "рубин", "крылья советов", "ахмат",
    "пари нн", "факел", "оренбург", "балтика", "химки",
    "сборная россии", "сборной россии", "первая лига", "первой лиги",
    "фнл", "кубок россии", "кубка россии", "дзюба",
}
# «Сочи» проверяем по границам слова, чтобы не резать «просочилась» / «сочинил»
RU_SOCHI_RE = re.compile(r"(?<![а-яё])сочи(?:нц[а-яё]+|нск[а-яё]+)?(?![а-яё])")


def normalize_text(value):
    """Приводит строку к нижнему регистру, заменяет ё→е и схлопывает пробелы."""
    return " ".join(unescape(value or "").lower().replace("ё", "е").split())


def extract_authors(post):
    """Возвращает список словарей авторов из реального поля API `authors` (с фолбэком)."""
    result = []
    raw_authors = post.get("authors")
    if isinstance(raw_authors, list):
        result.extend(a for a in raw_authors if isinstance(a, dict))
    for fallback_key in ("author", "user"):
        obj = post.get(fallback_key)
        if isinstance(obj, dict) and obj:
            result.append(obj)
    return result


def extract_brief(post):
    """Возвращает краткое описание статьи из `brief`, `smart_brief` или `teaser_text`."""
    for key in ("brief", "smart_brief", "teaser_text"):
        raw = (post.get(key) or "").strip()
        if raw:
            return unescape(raw).strip()
    return ""


def load_ignore_list(path):
    """Загружает правила игнорирования блогов, авторов и заголовков из текстового файла."""
    if not path.is_file():
        return [], []
    channel_rules = []
    title_rules = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        norm = normalize_text(line)
        if norm.startswith(("title:", "заголовок:")):
            phrase = norm.split(":", 1)[1].strip()
            if phrase:
                title_rules.append(phrase)
            continue
        for prefix in ("blog:", "блог:", "author:", "автор:", "id:"):
            if norm.startswith(prefix):
                norm = norm[len(prefix):].strip()
                break
        if norm:
            channel_rules.append(norm)
    return channel_rules, title_rules


def is_russian_football(post):
    """Проверяет, относится ли пост к российскому футболу по заголовку, анонсу и блогу."""
    tags = " ".join(
        t.get("name", "")
        for t in (post.get("tags") or [])
        if isinstance(t, dict)
    )
    blog = post.get("blog") or {}
    text_to_check = normalize_text(
        " ".join([
            post.get("title") or "",
            tags,
            extract_brief(post),
            blog.get("name") or "",
            blog.get("subtitle") or "",
        ])
    )
    if RU_SOCHI_RE.search(text_to_check):
        return True
    return any(stopword in text_to_check for stopword in RU_STOPWORDS)


def is_ignored_post(post, channel_rules, title_rules):
    """Проверяет, попадает ли блог, автор, ID профиля или заголовок под правила ignore_list.txt."""
    title = normalize_text(post.get("title") or "")
    if any(phrase in title for phrase in title_rules):
        return True

    if not channel_rules:
        return False

    blog = post.get("blog") or {}
    authors = extract_authors(post)

    exact_names = set()
    for candidate in (blog.get("name"), blog.get("webname")):
        norm = normalize_text(candidate)
        if norm:
            exact_names.add(norm)

    ids = set()
    if blog.get("id"):
        ids.add(str(blog["id"]).strip())

    url_parts = [
        (blog.get("url") or "").lower(),
        (blog.get("desktop_url") or "").lower(),
    ]

    for author in authors:
        for candidate in (author.get("name"), author.get("nick")):
            norm = normalize_text(candidate)
            if norm:
                exact_names.add(norm)
        if author.get("id"):
            ids.add(str(author["id"]).strip())
        url_parts.append((author.get("url") or "").lower())
        url_parts.append((author.get("desktop_url") or "").lower())

    urls = " ".join(u for u in url_parts if u)

    for rule in channel_rules:
        if rule.isdigit():
            if rule in ids or f"/{rule}/" in urls or f"/{rule}." in urls:
                return True
        elif rule.startswith(("http://", "https://")):
            cleaned_rule = rule.rstrip("/")
            if cleaned_rule and cleaned_rule in urls:
                return True
        else:
            if rule in exact_names:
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
        ET.SubElement(item, "title").text = unescape(post["title"]).strip()
        ET.SubElement(item, "link").text = url
        ET.SubElement(item, "guid", isPermaLink="true").text = url
        published = datetime.fromtimestamp(post["published"]["timestamp"], timezone.utc)
        ET.SubElement(item, "pubDate").text = format_datetime(published)

        blog_name = unescape((post.get("blog") or {}).get("name") or "").strip()
        author_names = []
        for author in extract_authors(post):
            name = unescape(author.get("name") or author.get("nick") or "").strip()
            if name and name not in author_names:
                author_names.append(name)
        author_str = ", ".join(author_names)

        if blog_name and author_str and normalize_text(blog_name) != normalize_text(author_str):
            creator_text = f"{blog_name} · {author_str}"
        else:
            creator_text = blog_name or author_str
        if creator_text:
            ET.SubElement(item, f"{{{DC_NS}}}creator").text = creator_text

        image_url = (post.get("feed_image") or {}).get("link") or post.get("media_src")
        description = []
        if image_url and image_url.startswith("https://"):
            description.append('<p><img src="' + escape(image_url, quote=True) + '" alt=""></p>')

        brief_text = extract_brief(post)
        if brief_text:
            description.append("<p>" + escape(brief_text) + "</p>")

        meta_parts = []
        if blog_name:
            meta_parts.append(f"Блог: {escape(blog_name)}")
        if author_str and normalize_text(author_str) != normalize_text(blog_name):
            meta_parts.append(f"Автор: {escape(author_str)}")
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
    parser.add_argument("--pages", type=int, default=150, help="Maximum API pages, 1–200 (default: 150)")
    parser.add_argument("--hours", type=int, default=48, help="Publication window in hours (default: 48)")
    parser.add_argument("--mode", choices=["new", "best"], default="new")
    parser.add_argument("--output", type=Path, default=Path("sports-football.xml"))
    parser.add_argument("--ignore-file", type=Path, default=DEFAULT_IGNORE_FILE, help="Path to ignore list file")
    args = parser.parse_args()
    if not 1 <= args.pages <= 200:
        parser.error("--pages must be between 1 and 200")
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
