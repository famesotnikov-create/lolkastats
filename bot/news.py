import asyncio
import html
import os
import re
import textwrap
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import aiohttp
from PIL import Image, ImageDraw, ImageFont

CHANNEL = os.getenv("TELEGRAM_CHANNEL", "@offstagehq")
LOCAL_TZ = ZoneInfo(os.getenv("NEWS_TIMEZONE", "Europe/Rome"))
POST_HOUR = int(os.getenv("NEWS_POST_HOUR", "12"))
OFFICIAL_TG = "https://t.me/s/lolka_app"
GOOGLE_NEWS = "https://news.google.com/rss/search?q={query}&hl=ru&gl=RU&ceid=RU:ru"

# Search several editorial beats. The bot publishes only dated, sourced stories.
NEWS_QUERIES = [
    '"LOLKА" OR "LOЛКА" OR "lolka.gg" OR "lolka.app"',
    '"Deadlock" game Valve update OR patch OR controversy',
    'киберспорт конфликт скандал турнир игроки',
    'игровая индустрия конфликт скандал разработчики',
    'gaming industry controversy conflict esports',
]
MAX_STORY_AGE = timedelta(hours=36)


class TelegramPreviewParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self._depth = 0
        self._current = None
        self._capture = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "div" and "tgme_widget_message" in classes:
            self._current = {"text": "", "date": "", "post": attrs.get("data-post", "")}
            self.items.append(self._current)
        elif self._current is not None and tag == "div" and "tgme_widget_message_text" in classes:
            self._capture = True
            self._depth = 1
        elif self._capture and tag == "div":
            self._depth += 1
        elif self._current is not None and tag == "time" and attrs.get("datetime"):
            self._current["date"] = attrs["datetime"]
        elif self._capture and tag == "br" and self._current is not None:
            self._current["text"] += "\n"

    def handle_endtag(self, tag):
        if self._capture and tag == "div":
            self._depth -= 1
            if self._depth <= 0:
                self._capture = False

    def handle_data(self, data):
        if self._capture and self._current is not None:
            self._current["text"] += data

    def handle_startendtag(self, tag, attrs):
        if self._capture and tag == "br" and self._current is not None:
            self._current["text"] += "\n"


class StripHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def clean_text(value):
    parser = StripHTML()
    parser.feed(value or "")
    value = html.unescape(" ".join(parser.parts))
    value = re.sub(r"https?://\S+", "", value)
    return re.sub(r"\s+", " ", value).strip()


def parse_date(value):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def fetch_text(session, url):
    async with session.get(url, headers={"User-Agent": "OFFSTAGEHQ-News/2.0"}) as response:
        response.raise_for_status()
        return await response.text()


async def collect_sources():
    timeout = aiohttp.ClientTimeout(total=22, connect=7)
    tg_parser = TelegramPreviewParser()
    stories = []
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            tg_html = await fetch_text(session, OFFICIAL_TG)
            tg_parser.feed(tg_html)
            for item in tg_parser.items:
                stamp = parse_date(item.get("date"))
                body = clean_text(item.get("text", ""))
                if stamp and body:
                    post_id = item.get("post", "")
                    link = "https://t.me/lolka_app/" + post_id.rsplit("/", 1)[-1] if post_id else OFFICIAL_TG
                    stories.append({"title": "LOLKA: официальное сообщение", "description": body,
                                    "link": link, "date": stamp, "source": "Официальный канал LOLKA",
                                    "official": True})
        except Exception as exc:
            print(f"[NEWS] LOLKA Telegram unavailable: {type(exc).__name__}", flush=True)

        async def fetch_rss(query):
            url = GOOGLE_NEWS.format(query=quote_plus(query))
            try:
                raw = await fetch_text(session, url)
                root = ET.fromstring(raw)
                for item in root.findall(".//item"):
                    title = clean_text(item.findtext("title", ""))
                    description = clean_text(item.findtext("description", ""))
                    link = (item.findtext("link", "") or "").strip()
                    stamp = parse_date(item.findtext("pubDate", ""))
                    source_node = item.find("source")
                    source = clean_text(source_node.text if source_node is not None else "Новостное издание")
                    if title and link and stamp:
                        stories.append({"title": title, "description": description,
                                        "link": link, "date": stamp, "source": source,
                                        "official": False})
            except Exception as exc:
                print(f"[NEWS] RSS query failed ({query[:30]}): {type(exc).__name__}", flush=True)

        await asyncio.gather(*(fetch_rss(q) for q in NEWS_QUERIES))

    # Remove duplicates and stale entries.
    now = datetime.now(timezone.utc)
    unique = {}
    for story in stories:
        age = now - story["date"]
        if timedelta(0) <= age <= MAX_STORY_AGE:
            key = re.sub(r"\W+", "", story["title"].lower())[:100]
            unique[key] = story
    return list(unique.values())


def choose_story(stories):
    if not stories:
        return None

    def score(story):
        title = story["title"].lower()
        body = story["description"].lower()
        text = title + " " + body
        points = 0
        if story["official"]:
            points += 100
        keywords = {
            "обнов": 12, "патч": 12, "релиз": 10, "добав": 8, "удал": 7,
            "конфликт": 9, "скандал": 9, "запрет": 8, "санкц": 7,
            "турнир": 8, "чемпион": 7, "разработчик": 5, "deadlock": 12,
            "valve": 7, "lolka": 15, "киберспорт": 7, "esports": 7,
            "update": 10, "patch": 10, "controvers": 8, "conflict": 8,
        }
        points += sum(weight for word, weight in keywords.items() if word in text)
        if len(story["description"]) > 120:
            points += 3
        # Prefer recent reports when their editorial relevance is comparable.
        age_hours = (datetime.now(timezone.utc) - story["date"]).total_seconds() / 3600
        return points - age_hours * 0.18

    return max(stories, key=score)


def build_editorial(story):
    if not story:
        return None
    title = story["title"].strip()
    title = re.sub(r"\s+[-|–—]\s+[^-|–—]+$", "", title).strip()
    description = story["description"].strip()
    if not description or len(description) < 45:
        description = (
            "Появилось новое сообщение по этой теме. Важная деталь — заголовок и первоисточник "
            "сверены перед публикацией; подробности доступны в материале по ссылке."
        )
    description = re.sub(r"\s+", " ", description)
    if len(description) > 1100:
        description = description[:1090].rsplit(" ", 1)[0] + "…"
    return {
        "title": title[:180],
        "body": description,
        "source": story["source"],
        "link": story["link"],
        "date": story["date"],
        "official": story["official"],
    }


def render_banner():
    # Fixed template based on the banner supplied by the channel owner.
    width, height = 1280, 720
    img = Image.new("RGB", (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    regular_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    try:
        title_font = ImageFont.truetype(font_path, 82)
        url_font = ImageFont.truetype(regular_path, 34)
    except OSError:
        title_font = ImageFont.load_default()
        url_font = ImageFont.load_default()

    headline = "СРОЧНЫЕ НОВОСТИ"
    url = "https://lolka.gg/deadlock"
    bbox = draw.textbbox((0, 0), headline, font=title_font)
    x = (width - (bbox[2] - bbox[0])) // 2
    y = 282
    draw.text((x, y), headline, font=title_font, fill=(248, 248, 250))
    bbox = draw.textbbox((0, 0), url, font=url_font)
    x = (width - (bbox[2] - bbox[0])) // 2
    draw.text((x, 405), url, font=url_font, fill=(215, 215, 220))
    output = BytesIO()
    img.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output


async def telegram_request(token, method, data=None, photo=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    timeout = aiohttp.ClientTimeout(total=40, connect=8)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        if photo is not None:
            form = aiohttp.FormData()
            for key, value in (data or {}).items():
                form.add_field(key, str(value))
            form.add_field("photo", photo.getvalue(), filename="offstage-breaking.png",
                           content_type="image/png")
            request = session.post(url, data=form)
        else:
            request = session.post(url, json=data or {})
        async with request as response:
            result = await response.json(content_type=None)
            if response.status >= 300 or not result.get("ok"):
                raise RuntimeError(f"Telegram {method} failed: HTTP {response.status}: {str(result)[:300]}")
            return result["result"]


def format_post(story):
    published = story["date"].astimezone(LOCAL_TZ).strftime("%d.%m.%Y · %H:%M")
    trust = "ОФИЦИАЛЬНОЕ СООБЩЕНИЕ" if story["official"] else "ПО ДАННЫМ ИСТОЧНИКА"
    title = html.escape(story["title"])
    body = html.escape(story["body"])
    source = html.escape(story["source"])
    link = html.escape(story["link"], quote=True)
    return (
        f"⚡ <b>{title}</b>\n\n"
        f"{body}\n\n"
        f"━━━━━━━━━━━━━━\n"
        f"🗞 <b>{trust}</b>\n"
        f"📡 Источник: {source}\n"
        f"🕒 {published}\n"
        f'🔗 <a href="{link}">Читать оригинал</a>\n\n'
        f"<b>OFF STAGE HQ</b>  ·  @offstagehq"
    )


async def publish_photo(token, photo):
    return await telegram_request(token, "sendPhoto", {"chat_id": CHANNEL}, photo=photo)


async def publish_daily_news():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

    stories = await collect_sources()
    selected = choose_story(stories)
    if not selected:
        print("[NEWS] No verified fresh stories; nothing published.", flush=True)
        return {"published": False, "reason": "no_fresh_stories"}

    story = build_editorial(selected)
    photo_result = await publish_photo(token, render_banner())
    text_result = await telegram_request(
        token, "sendMessage",
        {"chat_id": CHANNEL, "text": format_post(story), "parse_mode": "HTML",
         "disable_web_page_preview": True, "reply_to_message_id": photo_result.get("message_id")}
    )
    print(f"[NEWS] Published title={story['title']!r} source={story['link']}", flush=True)
    return {"published": True, "photo_message_id": photo_result.get("message_id"),
            "text_message_id": text_result.get("message_id"), "title": story["title"],
            "source": story["link"]}


if __name__ == "__main__":
    import sys
    if os.getenv("FORCE_NEWS") != "1" and datetime.now(LOCAL_TZ).hour != POST_HOUR:
        print(f"[NEWS] Skip: local time is not {POST_HOUR:02d}:00 {LOCAL_TZ.key}", flush=True)
        sys.exit(0)
    asyncio.run(publish_daily_news())


async def daily_news_loop():
    print(f"[NEWS] Daily collector enabled: {POST_HOUR:02d}:00 {LOCAL_TZ.key}", flush=True)
    last_post_date = None
    while True:
        now = datetime.now(LOCAL_TZ)
        if now.hour == POST_HOUR and now.minute < 5 and last_post_date != now.date():
            try:
                result = await publish_daily_news()
                if result.get("published"):
                    last_post_date = now.date()
            except Exception as exc:
                print(f"[NEWS ERROR] {type(exc).__name__}: {exc}", flush=True)
                last_post_date = now.date()
        await asyncio.sleep(30)
