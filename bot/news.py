import asyncio
import hashlib
import html
import os
import re
import textwrap
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from io import BytesIO
from zoneinfo import ZoneInfo

import aiohttp
from PIL import Image, ImageDraw, ImageFont

CHANNEL = os.getenv("TELEGRAM_CHANNEL", "@LiveNovostnichok")
LOCAL_TZ = ZoneInfo(os.getenv("NEWS_TIMEZONE", "Europe/Rome"))
POST_HOUR = int(os.getenv("NEWS_POST_HOUR", "12"))
OFFICIAL_TG = "https://t.me/s/lolka_app"
ROADMAP = "https://lolka.app/roadmap"
PYPI = "https://pypi.org/pypi/pylolka/json"

# Evergreen topics are taken from LOLKA's official roadmap. They are used only
# when there is no sufficiently fresh official announcement; never invent news.
ROADMAP_SPOTLIGHTS = [
    ("ПОЧТА И УПОМИНАНИЯ", "В дорожной карте LOLKA отмечена отдельная панель для непрочитанных сообщений и упоминаний."),
    ("QR-ВХОД", "LOLKA добавила сценарий входа по QR-коду между веб-версией, Lolka X и Android."),
    ("AFK-СТАТУС", "В дорожной карте отмечены AFK-канал и автоматический статус «Неактивен»."),
    ("ТРАНСЛЯЦИИ", "Среди обновлений LOLKA — переключение окна или экрана во время стрима без остановки трансляции."),
    ("ГОЛОСОВЫЕ СЕРВЕРЫ", "В дорожной карте отмечены шардинг ботов и облегчение голосовой части библиотек LOLKA."),
    ("МОБИЛЬНЫЕ ПРИЛОЖЕНИЯ", "В дорожной карте LOLKA перечислены нативные приложения для Android и iOS."),
    ("КАЧЕСТВО СТРИМОВ", "В дорожной карте LOLKA указаны трансляции вплоть до 4K и режимы с высокой частотой кадров."),
]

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
        elif self._capture and tag in ("br",):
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

async def fetch_text(session, url):
    async with session.get(url, headers={"User-Agent": "LOLKASTATS-News/1.0"}) as response:
        response.raise_for_status()
        return await response.text()

async def collect_sources():
    timeout = aiohttp.ClientTimeout(total=18, connect=6)
    parser = TelegramPreviewParser()
    roadmap_html = ""
    pypi_data = None
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            tg_html = await fetch_text(session, OFFICIAL_TG)
            parser.feed(tg_html)
        except Exception as exc:
            print(f"[NEWS] Official Telegram source unavailable: {type(exc).__name__}", flush=True)
        try:
            roadmap_html = await fetch_text(session, ROADMAP)
        except Exception as exc:
            print(f"[NEWS] Official roadmap unavailable: {type(exc).__name__}", flush=True)
        try:
            async with session.get(PYPI) as response:
                if response.status == 200:
                    pypi_data = await response.json()
        except Exception as exc:
            print(f"[NEWS] PyPI source unavailable: {type(exc).__name__}", flush=True)
    return parser.items, roadmap_html, pypi_data

def clean_text(value):
    value = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    value = re.sub(r"https?://\S+", "", value)
    return re.sub(r"\s+", " ", value).strip()

def parse_date(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=LOCAL_TZ)
    except ValueError:
        return None

def build_editorial(items, pypi_data, local_now):
    fresh = []
    for item in items:
        body = clean_text(item.get("text", ""))
        stamp = parse_date(item.get("date"))
        if body and stamp:
            age = local_now - stamp.astimezone(LOCAL_TZ)
            if timedelta(0) <= age <= timedelta(hours=36):
                fresh.append((stamp, body, item.get("post", "")))
    if fresh:
        stamp, body, post_id = max(fresh, key=lambda x: x[0])
        source = f"https://t.me/lolka_app/{post_id.rsplit('/', 1)[-1]}" if post_id else OFFICIAL_TG
        body = body[:620].rstrip()
        return ("НОВОСТИ LOLKA", body + "\n\nИсточник: официальный канал LOLKA", source, "news")

    if pypi_data:
        info = pypi_data.get("info", {})
        version = info.get("version")
        releases = pypi_data.get("releases", {})
        if version and releases.get(version):
            files = releases[version]
            uploaded = max((x.get("upload_time_iso_8601", "") for x in files), default="")
            release_dt = parse_date(uploaded)
            if release_dt and local_now - release_dt.astimezone(LOCAL_TZ) <= timedelta(hours=36):
                return ("ОБНОВЛЕНИЕ LOLKA.PY",
                        f"В Python-библиотеке LOLKA вышла версия {version}. Разработчикам стоит проверить список изменений и совместимость перед обновлением.",
                        "https://pypi.org/project/pylolka/", "news")

    day_index = local_now.date().toordinal() % len(ROADMAP_SPOTLIGHTS)
    title, description = ROADMAP_SPOTLIGHTS[day_index]
    return ("РАЗБОР ФУНКЦИИ LOLKA", f"{description}\n\nЭто материал по официальной дорожной карте, а не сообщение о новом релизе.", ROADMAP, "spotlight")

def render_banner(title, body):
    width, height = 1200, 675
    img = Image.new("RGB", (width, height), (9, 9, 12))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 18, height), fill=(220, 25, 45))
    draw.rectangle((18, 0, width, 8), fill=(220, 25, 45))
    draw.ellipse((920, -220, 1370, 230), fill=(35, 10, 16))
    draw.ellipse((1000, -160, 1320, 160), outline=(125, 18, 34), width=5)
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    regular_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    try:
        title_font = ImageFont.truetype(font_path, 54)
        body_font = ImageFont.truetype(regular_path, 31)
        small_font = ImageFont.truetype(font_path, 23)
    except OSError:
        title_font = body_font = small_font = ImageFont.load_default()
    draw.text((76, 62), "LOLKASTATS  /  LOLKA NEWS", font=small_font, fill=(225, 40, 58))
    title_lines = textwrap.wrap(title.upper(), width=28)[:2]
    y = 145
    for line in title_lines:
        draw.text((76, y), line, font=title_font, fill=(245, 245, 248))
        y += 70
    words = body.split()
    lines, line = [], ""
    for word in words:
        test = (line + " " + word).strip()
        if draw.textbbox((0, 0), test, font=body_font)[2] > 1020:
            lines.append(line)
            line = word
        else:
            line = test
    if line:
        lines.append(line)
    y += 40
    for line in lines[:7]:
        draw.text((80, y), line, font=body_font, fill=(190, 190, 198))
        y += 48
    draw.line((76, 580, 1124, 580), fill=(70, 24, 34), width=2)
    draw.text((76, 605), "ОФИЦИАЛЬНЫЕ ИСТОЧНИКИ  •  БЕЗ СЛУХОВ", font=small_font, fill=(130, 130, 140))
    draw.text((970, 605), "BLACK / RED", font=small_font, fill=(225, 40, 58))
    output = BytesIO()
    img.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output

async def publish_photo(bot_token, caption, photo):
    url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
    form = aiohttp.FormData()
    form.add_field("chat_id", CHANNEL)
    form.add_field("caption", caption[:1024])
    form.add_field("photo", photo.getvalue(), filename="lolkastats-news.png", content_type="image/png")
    timeout = aiohttp.ClientTimeout(total=35, connect=8)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, data=form) as response:
            data = await response.json(content_type=None)
            if response.status >= 300 or not data.get("ok"):
                raise RuntimeError(f"Telegram sendPhoto failed: HTTP {response.status}: {str(data)[:250]}")
            return data["result"]

async def publish_daily_news():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
    local_now = datetime.now(LOCAL_TZ)
    items, roadmap_html, pypi_data = await collect_sources()
    title, body, source, kind = build_editorial(items, pypi_data, local_now)
    # Include the exact official source URL in the caption, not just the image.
    caption = f"🔴 {title}\n\n{body}\n\n🔗 {source}\n\n@LiveNovostnich"
    photo = render_banner(title, body)
    result = await publish_photo(token, caption, photo)
    print(f"[NEWS] Published type={kind} message_id={result.get('message_id')} source={source}", flush=True)
    return {"message_id": result.get("message_id"), "type": kind, "source": source, "title": title}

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
                await publish_daily_news()
                last_post_date = now.date()
            except Exception as exc:
                print(f"[NEWS ERROR] {type(exc).__name__}: {exc}", flush=True)
                last_post_date = now.date()
        await asyncio.sleep(30)
