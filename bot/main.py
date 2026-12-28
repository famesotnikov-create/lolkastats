import os
import asyncio
import sqlite3
import secrets
import textwrap
import re
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
from urllib.parse import urlencode

import aiohttp
from datetime import datetime, timezone, timedelta
from pathlib import Path

import lolka as discord
from aiohttp import web
from news import publish_daily_news, daily_news_loop

# Tracks every server where this bot is installed. It cannot see servers
# where it has not been added, or platform-wide private/internal metrics.
DB_PATH = os.getenv("DATABASE_PATH", "data/lolkastats.sqlite3")
DATABASE_URL = os.getenv("DATABASE_URL")
PORT = int(os.getenv("PORT", "8080"))
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_daily_messages (
  guild_id TEXT NOT NULL, day TEXT NOT NULL, user_id TEXT NOT NULL,
  username TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(guild_id, day, user_id)
);
CREATE TABLE IF NOT EXISTS guild_members (
  guild_id TEXT NOT NULL, user_id TEXT NOT NULL, username TEXT NOT NULL,
  joined_at TEXT, last_seen TEXT, messages INTEGER NOT NULL DEFAULT 0,
  is_bot INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(guild_id, user_id)
);
CREATE TABLE IF NOT EXISTS guild_daily_joins (
  guild_id TEXT NOT NULL, day TEXT NOT NULL,
  joins INTEGER NOT NULL DEFAULT 0, leaves INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(guild_id, day)
);
CREATE TABLE IF NOT EXISTS guild_daily_voice (
  guild_id TEXT NOT NULL, day TEXT NOT NULL, joins INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(guild_id, day)
);
CREATE TABLE IF NOT EXISTS tracked_guilds (
  guild_id TEXT PRIMARY KEY, name TEXT NOT NULL, member_count INTEGER DEFAULT 0,
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_states (state TEXT PRIMARY KEY, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS guild_daily_totals (guild_id TEXT NOT NULL, day TEXT NOT NULL, messages INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild_id,day));
CREATE TABLE IF NOT EXISTS member_consents (guild_id TEXT NOT NULL, user_id TEXT NOT NULL, username TEXT NOT NULL, consented_at TEXT NOT NULL, PRIMARY KEY(guild_id,user_id));
CREATE TABLE IF NOT EXISTS privacy_migrations (version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS member_progress (guild_id TEXT NOT NULL, user_id TEXT NOT NULL, xp INTEGER NOT NULL DEFAULT 0, last_xp_at TEXT, PRIMARY KEY(guild_id,user_id));
"""

if DATABASE_URL:
    import psycopg2
    from psycopg2.extras import RealDictCursor

    class PostgresDatabase:
        def __init__(self, url):
            self.connection = psycopg2.connect(url, sslmode="require")
            self.connection.autocommit = True

        def execute(self, query, params=()):
            cursor = self.connection.cursor(cursor_factory=RealDictCursor)
            cursor.execute(query.replace("?", "%s"), params)
            return cursor

        def executescript(self, script):
            cursor = self.connection.cursor()
            for statement in script.split(";"):
                if statement.strip():
                    cursor.execute(statement)

        def commit(self):
            pass

    db = PostgresDatabase(DATABASE_URL)
    STORAGE_BACKEND = "postgres"
else:
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    db.row_factory = sqlite3.Row
    STORAGE_BACKEND = "sqlite_ephemeral"

db.executescript(SCHEMA)
db.commit()

# Remove personal records collected before explicit member opt-in was introduced.
if not db.execute('SELECT 1 FROM privacy_migrations WHERE version=1').fetchone():
    db.execute('DELETE FROM guild_daily_messages')
    db.execute('DELETE FROM guild_members')
    db.execute('INSERT INTO privacy_migrations(version) VALUES(1)')
    db.commit()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True
intents.voice_states = True


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def today():
    return datetime.now(timezone.utc).date().isoformat()


def track_guild(guild):
    stamp = now_iso()
    db.execute(
        """INSERT INTO tracked_guilds(guild_id,name,member_count,first_seen,last_seen)
           VALUES(?,?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET
           name=excluded.name, member_count=excluded.member_count, last_seen=excluded.last_seen""",
        (str(guild.id), guild.name, int(guild.member_count or 0), stamp, stamp)
    )


def ensure_member(guild, user, joined_at=None):
    db.execute(
        """INSERT INTO guild_members(guild_id,user_id,username,joined_at,last_seen,is_bot)
           VALUES(?,?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
           username=excluded.username,
           joined_at=COALESCE(guild_members.joined_at,excluded.joined_at),
           last_seen=excluded.last_seen""",
        (str(guild.id), str(user.id), getattr(user, "display_name", user.name),
         joined_at.isoformat() if joined_at else None, now_iso(),
         int(getattr(user, "bot", False)))
    )


class StatsClient(discord.Bot):
    async def setup_hook(self):
        await start_api()


client = StatsClient(intents=intents)


@client.event
async def on_connect():
    print(f"[GATEWAY] Connected to LOLKA Gateway at {now_iso()}", flush=True)


COMMAND_DEFINITIONS = [
    {"name": "stats", "description": "Общая статистика этого сервера", "type": 1},
    {"name": "activity", "description": "Активность сервера за последние 7 дней", "type": 1},
    {"name": "rank", "description": "Топ участников по сообщениям за 7 дней", "type": 1},
    {"name": "profile", "description": "Статистика участника за 7 дней", "type": 1},
    {"name": "consent", "description": "Включить личный профиль, XP и персональный рейтинг", "type": 1},
    {"name": "withdraw", "description": "Отключить участие и удалить личную статистику", "type": 1},
    {"name": "help", "description": "Список команд LOLKASTATS", "type": 1},
    {"name": "level", "description": "Уровень и опыт участника", "type": 1},
    {"name": "voice", "description": "Кто сейчас в голосовых каналах", "type": 1},
    {"name": "online", "description": "Текущий онлайн сервера", "type": 1},
    {"name": "networktop", "description": "Топ участников среди подключённых серверов", "type": 1},
    {"name": "servertop", "description": "Топ серверов сети LOLKASTATS", "type": 1},
]


async def register_commands():
    """Register guild-scoped commands only; never let a slow global API block bot startup."""
    token = os.getenv("LOLKA_BOT_TOKEN")
    app_id = os.getenv("LOLKA_CLIENT_ID", "1025073102816256")
    if not token:
        print("[COMMANDS] Missing bot token; cannot register commands", flush=True)
        return
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    base = "https://lolka.app/api/bot/v10"
    timeout = aiohttp.ClientTimeout(total=8, connect=4, sock_read=6)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        for guild in client.guilds:
            url = f"{base}/applications/{app_id}/guilds/{guild.id}/commands"
            try:
                async with session.put(url, json=COMMAND_DEFINITIONS) as response:
                    body = await response.text()
                    if response.status >= 300:
                        print(f"[COMMANDS] Guild registration failed for {guild.name}: HTTP {response.status}: {body[:300]}", flush=True)
                    else:
                        try:
                            registered = await response.json()
                            names = [item.get("name") for item in registered]
                        except Exception:
                            names = []
                        print(f"[COMMANDS] Guild commands registered for {guild.name}: {names}", flush=True)
            except Exception as exc:
                print(f"[COMMANDS] Guild registration error for {guild.name}: {type(exc).__name__}: {exc}", flush=True)
    print("[COMMANDS] Guild registration pass finished; global registration skipped to keep startup reliable.", flush=True)




_telegram_task = None
_news_task = None

async def telegram_api(method, payload=None):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
    url = f"https://api.telegram.org/bot{token}/{method}"
    timeout = aiohttp.ClientTimeout(total=35, connect=8)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload or {}) as response:
            data = await response.json(content_type=None)
            if response.status >= 300 or not data.get("ok"):
                raise RuntimeError(f"Telegram API {method} failed: HTTP {response.status}: {str(data)[:300]}")
            return data.get("result")

async def telegram_send_message(chat_id, text):
    return await telegram_api("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": False})

async def telegram_publish(text):
    channel = os.getenv("TELEGRAM_CHANNEL", "@offstagehq")
    return await telegram_api("sendMessage", {"chat_id": channel, "text": text, "disable_web_page_preview": False})

async def process_telegram_update(update):
    admin_id = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    sender_id = str(sender.get("id", ""))
    if not text.startswith("/") or chat_id is None:
        return
    command, _, argument = text.partition(" ")
    command = command.split("@", 1)[0].lower()
    if command in ("/start", "/id"):
        await telegram_send_message(chat_id, f"LOLKASTATS News подключён. Твой Telegram ID: {sender_id}.\\nКанал публикаций: {os.getenv('TELEGRAM_CHANNEL', '@offstagehq')}.")
    elif command == "/help":
        await telegram_send_message(chat_id, "Команды редакции:\\n/id — показать свой Telegram ID\\n/publish текст — опубликовать пост в канале (только владелец).")
    elif command == "/publish":
        if not admin_id or sender_id != admin_id:
            await telegram_send_message(chat_id, "Публикация закрыта: аккаунт не авторизован как редактор.")
            return
        if not argument:
            await telegram_send_message(chat_id, "Добавь текст после /publish.")
            return
        result = await telegram_publish(argument)
        await telegram_send_message(chat_id, f"Опубликовано в {os.getenv('TELEGRAM_CHANNEL', '@offstagehq')}. ID сообщения: {result.get('message_id', '—')}")
        print(f"[TELEGRAM] Published channel post message_id={result.get('message_id')}", flush=True)
    elif command == "/news":
        if not admin_id or sender_id != admin_id:
            await telegram_send_message(chat_id, "Сбор и публикация доступны только владельцу.")
            return
        await telegram_send_message(chat_id, "Собираю свежие данные из официальных источников LOLKA…")
        result = await publish_daily_news()
        await telegram_send_message(chat_id, f"Готово: опубликован выпуск «{result['title']}». ID: {result['message_id']}")
    elif command == "/test":
        if not admin_id or sender_id != admin_id:
            await telegram_send_message(chat_id, "Тестовая публикация доступна только владельцу.")
            return
        result = await telegram_publish("LOLKASTATS News — тест подключения. Это проверочное сообщение, его можно удалить.")
        await telegram_send_message(chat_id, f"Тест опубликован. ID сообщения: {result.get('message_id', '—')}")


async def telegram_webhook(request):
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not secret or not secrets.compare_digest(supplied, secret):
        return web.Response(status=403, text="forbidden")
    try:
        update = await request.json()
        await process_telegram_update(update)
        return web.Response(text="ok")
    except Exception as exc:
        print(f"[TELEGRAM WEBHOOK ERROR] {type(exc).__name__}: {exc}", flush=True)
        return web.Response(status=500, text="error")


async def start_telegram_publisher():
    global _news_task
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not token:
        print("[TELEGRAM] Publisher not started; TELEGRAM_BOT_TOKEN is not set.", flush=True)
        return
    if not secret:
        print("[TELEGRAM] Publisher not started; TELEGRAM_WEBHOOK_SECRET is not set.", flush=True)
        return
    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL", "https://lolkastats-bot.onrender.com/telegram/webhook")
    try:
        result = await telegram_api("setWebhook", {
            "url": webhook_url,
            "secret_token": secret,
            "allowed_updates": ["message"],
            "drop_pending_updates": False
        })
        print(f"[TELEGRAM] Webhook active for {os.getenv('TELEGRAM_CHANNEL', '@offstagehq')}: {bool(result)}", flush=True)
    except Exception as exc:
        print(f"[TELEGRAM WEBHOOK SETUP ERROR] {type(exc).__name__}: {exc}", flush=True)
        return
    if _news_task is None or _news_task.done():
        _news_task = asyncio.create_task(daily_news_loop(), name="daily-news-publisher")

async def start_telegram_publisher():
    global _telegram_task, _news_task
    if _telegram_task is not None and not _telegram_task.done():
        return
    if not os.getenv("TELEGRAM_BOT_TOKEN"):
        print("[TELEGRAM] Publisher not started; TELEGRAM_BOT_TOKEN is not set.", flush=True)
        return
    _telegram_task = asyncio.create_task(telegram_polling(), name="telegram-publisher")
    if _news_task is None or _news_task.done():
        _news_task = asyncio.create_task(daily_news_loop(), name="daily-news-publisher")


@client.event
async def on_ready():
    print(f"[READY] Logged in as {client.user} (id={getattr(client.user, 'id', 'unknown')}); "
          f"guilds={len(client.guilds)}; latency={getattr(client, 'latency', 'n/a')}", flush=True)
    # Start the HTTP API from on_ready as well: some LOLKA client builds do not
    # invoke discord.py's setup_hook override consistently.
    await start_api()
    await start_telegram_publisher()
    try:
        await asyncio.wait_for(register_commands(), timeout=12)
    except Exception as exc:
        print(f"[COMMANDS] Registration skipped after {type(exc).__name__}: {exc}; continuing startup.", flush=True)
    # Populate pylolka's internal command-ID cache as well as the REST registry.
    try:
        await client.sync_commands()
        print("[COMMANDS] pylolka command cache synchronized", flush=True)
    except Exception as exc:
        print(f"[COMMANDS] pylolka sync failed: {type(exc).__name__}: {exc}", flush=True)
    for guild in client.guilds:
        track_guild(guild)
    db.commit()


@client.event
async def on_interaction(interaction):
    # Dispatch by command name as a fallback: LOLKA can return a command ID
    # that is not present in pylolka's internal ID cache after REST registration.
    data = getattr(interaction, "data", {}) or {}
    interaction_id = str(getattr(interaction, "id", "unknown"))
    command_name = data.get("name")
    guild_id = getattr(interaction, "guild_id", None)
    commands = list(getattr(client, "application_commands", []) or [])
    commands += list(getattr(client, "pending_application_commands", []) or [])
    cache = getattr(client, "_application_commands", {}) or {}
    print(
        f"[INTERACTION] received id={interaction_id} name={command_name} guild={guild_id} "
        f"command_id={data.get('id')} cache_size={len(cache)} "
        f"registered={[getattr(cmd, 'name', '?') for cmd in commands]}",
        flush=True
    )
    try:
        command = None
        command_id = str(data.get("id", ""))
        if command_id:
            command = cache.get(command_id) or cache.get(data.get("id"))
        if command is None and command_name:
            command = next((cmd for cmd in commands if getattr(cmd, "name", None) == command_name), None)
        if command is None:
            print(f"[DISPATCH] no local command matched name={command_name}; cache_keys={list(cache.keys())[:15]}", flush=True)
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Команда зарегистрирована на LOLKA, но локальный обработчик не найден. Ошибка записана.",
                    ephemeral=True
                )
            return
        interaction.command = command
        print(f"[DISPATCH] invoking name={command_name} class={type(command).__name__}", flush=True)
        ctx = await client.get_application_context(interaction)
        await asyncio.wait_for(client.invoke_application_command(ctx), timeout=20)
        print(f"[DISPATCH] completed id={interaction_id} name={command_name}", flush=True)
    except asyncio.TimeoutError:
        print(f"[DISPATCH TIMEOUT] id={interaction_id} name={command_name}", flush=True)
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("Команда зависла при обработке. Ошибка записана в журнал.", ephemeral=True)
            else:
                await interaction.followup.send("Команда зависла при обработке. Ошибка записана в журнал.", ephemeral=True)
        except Exception as reply_exc:
            print(f"[DISPATCH TIMEOUT REPLY ERROR] {type(reply_exc).__name__}: {reply_exc}", flush=True)
    except Exception as exc:
        import traceback
        print(f"[INTERACTION ERROR] id={interaction_id} {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        try:
            message = "LOLKASTATS поймал внутреннюю ошибку. Подробности записаны в журнал."
            if not interaction.response.is_done():
                await interaction.response.send_message(message, ephemeral=True)
            else:
                await interaction.followup.send(message, ephemeral=True)
        except Exception as reply_exc:
            print(f"[INTERACTION FALLBACK ERROR] {type(reply_exc).__name__}: {reply_exc}", flush=True)


@client.event
async def on_application_command_error(ctx, error):
    import traceback
    print(f"[COMMAND ERROR] {type(error).__name__}: {error}", flush=True)
    traceback.print_exception(type(error), error, error.__traceback__)
    try:
        message = "LOLKASTATS поймал внутреннюю ошибку. Попробуй ещё раз; подробности уже записаны в журнал."
        if getattr(ctx, "responded", False):
            await ctx.followup.send(message, ephemeral=True)
        else:
            await ctx.respond(message, ephemeral=True)
    except Exception as reply_exc:
        print(f"[COMMAND ERROR REPLY FAILED] {type(reply_exc).__name__}: {reply_exc}", flush=True)


@client.event
async def on_disconnect():
    print(f"[GATEWAY] Disconnected from LOLKA Gateway at {now_iso()}; ready={client.is_ready()}", flush=True)


@client.event
async def on_resumed():
    print(f"[GATEWAY] Session resumed at {now_iso()}; guilds={len(client.guilds)}", flush=True)


@client.event
async def on_error(event, *args, **kwargs):
    import traceback
    print(f"[EVENT ERROR] event={event} at {now_iso()}", flush=True)
    traceback.print_exc()


@client.event
async def on_guild_join(guild):
    track_guild(guild)
    db.commit()
    print(f"Added to server: {guild.name} ({guild.id})")


@client.event
async def on_guild_remove(guild):
    gid = str(guild.id)
    for table in ("tracked_guilds", "guild_daily_messages", "guild_members", "guild_daily_joins", "guild_daily_voice", "guild_daily_totals", "member_consents", "member_progress"):
        db.execute(f"DELETE FROM {table} WHERE guild_id=?", (gid,))
    db.commit()
    print(f"Removed server data: {guild.id}")


@client.event
async def on_message(message):
    if not message.guild or message.author.bot:
        return
    gid = str(message.guild.id)
    uid = str(message.author.id)
    command = (message.content or '').strip().lower()

    if command == '!lolkastats consent':
        db.execute(
            '''INSERT INTO member_consents(guild_id,user_id,username,consented_at)
               VALUES(?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
               username=excluded.username, consented_at=excluded.consented_at''',
            (gid, uid, getattr(message.author, 'display_name', message.author.name), now_iso())
        )
        ensure_member(message.guild, message.author)
        db.commit()
        await message.channel.send('LOLKASTATS: участие включено. Твой ник и число сообщений будут видны в рейтинге этого сервера. Для отказа и удаления персональной статистики напиши !lolkastats withdraw. Политика: https://famesotnikov-create.github.io/lolkastats/privacy.html')
        return

    if command == '!lolkastats withdraw':
        db.execute('DELETE FROM member_consents WHERE guild_id=? AND user_id=?', (gid, uid))
        db.execute('DELETE FROM guild_daily_messages WHERE guild_id=? AND user_id=?', (gid, uid))
        db.execute('DELETE FROM guild_members WHERE guild_id=? AND user_id=?', (gid, uid))
        db.execute('DELETE FROM member_progress WHERE guild_id=? AND user_id=?', (gid, uid))
        db.commit()
        await message.channel.send('LOLKASTATS: участие отключено, персональная статистика удалена.')
        return

    track_guild(message.guild)
    db.execute(
        '''INSERT INTO guild_daily_totals(guild_id,day,messages) VALUES(?,?,1)
           ON CONFLICT(guild_id,day) DO UPDATE SET messages=messages+1''',
        (gid, today())
    )
    opted_in = db.execute('SELECT 1 FROM member_consents WHERE guild_id=? AND user_id=?', (gid, uid)).fetchone()
    if opted_in:
        ensure_member(message.guild, message.author)
        db.execute(
            '''INSERT INTO guild_daily_messages(guild_id,day,user_id,username,count)
               VALUES(?,?,?,?,1) ON CONFLICT(guild_id,day,user_id) DO UPDATE SET
               count=count+1, username=excluded.username''',
            (gid, today(), uid, getattr(message.author, 'display_name', message.author.name))
        )
        db.execute('UPDATE guild_members SET messages=messages+1 WHERE guild_id=? AND user_id=?', (gid, uid))
        progress = db.execute('SELECT xp,last_xp_at FROM member_progress WHERE guild_id=? AND user_id=?',
                              (gid, uid)).fetchone()
        current_time = datetime.now(timezone.utc)
        can_award = True
        if progress and progress["last_xp_at"]:
            try:
                last_award = datetime.fromisoformat(progress["last_xp_at"])
                can_award = (current_time - last_award).total_seconds() >= 60
            except (TypeError, ValueError):
                can_award = True
        if not progress:
            db.execute('INSERT INTO member_progress(guild_id,user_id,xp,last_xp_at) VALUES(?,?,0,NULL)',
                       (gid, uid))
        if can_award:
            db.execute('UPDATE member_progress SET xp=xp+10,last_xp_at=? WHERE guild_id=? AND user_id=?',
                       (current_time.isoformat(), gid, uid))
    db.commit()

@client.event
async def on_member_join(member):
    gid = str(member.guild.id)
    track_guild(member.guild)
    db.execute(
        """INSERT INTO guild_daily_joins(guild_id,day,joins,leaves) VALUES(?,?,1,0)
           ON CONFLICT(guild_id,day) DO UPDATE SET joins=joins+1""",
        (gid, today())
    )
    db.commit()


@client.event
async def on_member_remove(member):
    gid = str(member.guild.id)
    db.execute(
        """INSERT INTO guild_daily_joins(guild_id,day,joins,leaves) VALUES(?,?,0,1)
           ON CONFLICT(guild_id,day) DO UPDATE SET leaves=leaves+1""",
        (gid, today())
    )
    db.execute('DELETE FROM member_consents WHERE guild_id=? AND user_id=?', (gid, str(member.id)))
    db.execute('DELETE FROM guild_members WHERE guild_id=? AND user_id=?', (gid, str(member.id)))
    db.execute('DELETE FROM guild_daily_messages WHERE guild_id=? AND user_id=?', (gid, str(member.id)))
    db.execute('DELETE FROM member_progress WHERE guild_id=? AND user_id=?', (gid, str(member.id)))
    db.commit()


@client.event
async def on_voice_state_update(member, before, after):
    if before.channel is None and after.channel is not None:
        db.execute(
            """INSERT INTO guild_daily_voice(guild_id,day,joins) VALUES(?,?,1)
               ON CONFLICT(guild_id,day) DO UPDATE SET joins=joins+1""",
            (str(member.guild.id), today())
        )
        db.commit()


def guild_snapshot(guild):
    gid = str(guild.id)
    since = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    messages = db.execute(
        """SELECT day,messages AS total FROM guild_daily_totals
           WHERE guild_id=? AND day>=? ORDER BY day""", (gid, since)
    ).fetchall()
    top = db.execute(
        """SELECT user_id,username,SUM(count) AS messages
           FROM guild_daily_messages WHERE guild_id=? AND day>=?
           GROUP BY user_id,username ORDER BY messages DESC LIMIT 10""", (gid, since)
    ).fetchall()
    joins = db.execute(
        """SELECT COALESCE(SUM(joins),0) AS joins,COALESCE(SUM(leaves),0) AS leaves
           FROM guild_daily_joins WHERE guild_id=? AND day>=?""", (gid, since)
    ).fetchone()
    daily_joins = db.execute(
        """SELECT day,joins,leaves FROM guild_daily_joins
           WHERE guild_id=? AND day>=? ORDER BY day""", (gid, since)
    ).fetchall()
    voice = db.execute(
        "SELECT COALESCE(SUM(joins),0) AS total FROM guild_daily_voice WHERE guild_id=? AND day>=?",
        (gid, since)
    ).fetchone()
    online = sum(1 for m in guild.members
                 if getattr(m, "status", None) != discord.Status.offline)
    return {
        "id": gid, "name": guild.name, "members": guild.member_count or 0,
        "online_approx": online,
        "messages_7d": sum(int(x["total"]) for x in messages),
        "joins_7d": int(joins["joins"]), "leaves_7d": int(joins["leaves"]),
        "voice_joins_7d": int(voice["total"]),
        "daily_messages": [{"day": x["day"], "count": int(x["total"])} for x in messages],
        "daily_joins": [{"day": x["day"], "joins": int(x["joins"]), "leaves": int(x["leaves"])}
                        for x in daily_joins],
        "top_members": [{"id": x["user_id"], "name": x["username"],
                         "messages": int(x["messages"])} for x in top]
    }


async def overview(request):
    snapshots = [guild_snapshot(g) for g in client.guilds]
    return web.json_response({
        "source": "live" if client.is_ready() else "connecting",
        "bot_connected": client.is_ready(),
        "storage_backend": STORAGE_BACKEND,
        "tracked_servers": len(snapshots),
        "known_members_total": sum(int(s["members"]) for s in snapshots),
        "messages_7d": sum(int(s["messages_7d"]) for s in snapshots),
        "servers": sorted(
            [{"id": s["id"], "name": s["name"], "members": s["members"],
              "online_approx": s["online_approx"], "messages_7d": s["messages_7d"]}
             for s in snapshots],
            key=lambda x: x["members"], reverse=True
        )
    })


async def servers(request):
    return web.json_response({
        "servers": [
            {"id": str(g.id), "name": g.name, "members": g.member_count or 0}
            for g in sorted(client.guilds, key=lambda x: x.name.lower())
        ]
    })


async def stats(request):
    guild_id = request.query.get("guild_id")
    if not guild_id:
        return web.json_response({"error": "Pass ?guild_id=SERVER_ID"}, status=400)
    guild = client.get_guild(int(guild_id)) if guild_id.isdigit() else None
    if not guild:
        return web.json_response({"error": "Server not found or bot is not installed there"}, status=404)
    return web.json_response(guild_snapshot(guild))


async def connect_start(request):
    client_id = os.getenv('LOLKA_CLIENT_ID', '1025073102816256')
    redirect_uri = os.getenv('LOLKA_REDIRECT_URI', 'https://lolkastats-bot.onrender.com/oauth/callback')
    state = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    db.execute('INSERT INTO oauth_states(state,expires_at) VALUES(?,?)', (state, expires))
    db.commit()
    params = {'client_id': client_id, 'response_type': 'code', 'redirect_uri': redirect_uri,
              'scope': 'bot', 'permissions': '68608', 'state': state}
    raise web.HTTPFound('https://lolka.app/oauth2/authorize?' + urlencode(params))


async def oauth_callback(request):
    state = request.query.get('state', '')
    code = request.query.get('code', '')
    error = request.query.get('error')
    row = db.execute('SELECT expires_at FROM oauth_states WHERE state=?', (state,)).fetchone() if state else None
    if not row or row['expires_at'] < now_iso():
        return web.Response(text='Ссылка авторизации недействительна или устарела. Начни подключение заново.', status=400)
    db.execute('DELETE FROM oauth_states WHERE state=?', (state,))
    db.commit()
    if error or not code:
        return web.Response(text='Авторизация отменена. Бот не был подключён.', status=400)
    client_id = os.getenv('LOLKA_CLIENT_ID', '1025073102816256')
    client_secret = os.getenv('LOLKA_CLIENT_SECRET')
    redirect_uri = os.getenv('LOLKA_REDIRECT_URI', 'https://lolkastats-bot.onrender.com/oauth/callback')
    if not client_secret:
        return web.Response(text='На сервере не настроен Client Secret. Обратись к владельцу LOLKASTATS.', status=503)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                'https://lolka.app/api/bot/v10/oauth2/token',
                data={'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri},
                auth=aiohttp.BasicAuth(client_id, client_secret),
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                result = await response.json(content_type=None)
                if response.status >= 400:
                    print('OAuth exchange failed with HTTP', response.status, result.get('error', 'unknown'))
                    return web.Response(text='LOЛКА не приняла авторизацию. Проверь Client ID, Client Secret и Redirect URI.', status=502)
    except Exception as exc:
        print('OAuth callback error:', type(exc).__name__)
        return web.Response(text='Не удалось завершить подключение. Попробуй позже.', status=502)
    guild = result.get('guild') or {}
    guild_id = request.query.get('guild_id') or guild.get('id', '')
    if not guild_id:
        return web.Response(text='Авторизация прошла, но сервер не вернулся в ответе LOLKA.', status=400)
    raise web.HTTPFound('https://famesotnikov-create.github.io/lolkastats/?connect=success&guild_id=' + str(guild_id))


# Rich LOLKASTATS banners for slash-command responses.
BRAND_COLOR = 0xD92332


def banner(title, description=None, *, color=BRAND_COLOR):
    card = discord.Embed(title=f"LOLKASTATS  /  {title}", description=description,
                         color=color, timestamp=datetime.now(timezone.utc))
    card.set_footer(text="LOLKASTATS Network  •  Live server analytics")
    return card


def metric(card, name, value, inline=True):
    card.add_field(name=name, value=f"**{value}**", inline=inline)


def progress_bar(value, maximum, width=12):
    if maximum <= 0:
        return "░" * width
    filled = max(0, min(width, round((value / maximum) * width)))
    return "█" * filled + "░" * (width - filled)


def _card_font(size, bold=False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def render_card_image(card):
    width = 1200
    margin = 70
    gap_x = 28
    tile_w = 516
    inner_w = tile_w - 50
    title_font = _card_font(43, True)
    desc_font = _card_font(23)
    label_font = _card_font(21, True)
    value_font = _card_font(23)
    small_font = _card_font(17)

    def pixel_width(text, font):
        box = font.getbbox(text or " ")
        return box[2] - box[0]

    def wrap_pixels(text, font, max_width):
        # Wrap by actual rendered glyph width, not character count.
        result = []
        for paragraph in str(text).splitlines() or [""]:
            words = paragraph.split()
            if not words:
                result.append("")
                continue
            line = ""
            for word in words:
                # Break unusually long tokens (IDs, URLs, unbroken strings).
                chunks = []
                chunk = ""
                for char in word:
                    candidate = chunk + char
                    if chunk and pixel_width(candidate, font) > max_width:
                        chunks.append(chunk)
                        chunk = char
                    else:
                        chunk = candidate
                if chunk:
                    chunks.append(chunk)
                for part in chunks:
                    candidate = part if not line else line + " " + part
                    if line and pixel_width(candidate, font) > max_width:
                        result.append(line)
                        line = part
                    else:
                        line = candidate
            if line:
                result.append(line)
        return result or [""]

    fields = list(getattr(card, "fields", []) or [])
    prepared = []
    for field in fields:
        label = str(field.name or "СТАТИСТИКА")
        label_lines = wrap_pixels(label, label_font, inner_w)
        raw = str(field.value or "—")
        raw = re.sub(r"\*\*|__|`", "", raw)
        raw = re.sub(r"🥇|🥈|🥉", "", raw)
        value_lines = wrap_pixels(raw, value_font, inner_w)
        prepared.append((label_lines, value_lines))

    rows = []
    for i in range(0, len(prepared), 2):
        pair = prepared[i:i + 2]
        heights = []
        for label_lines, value_lines in pair:
            label_h = max(1, len(label_lines)) * 27
            value_h = max(1, len(value_lines)) * 33
            heights.append(24 + label_h + 14 + value_h + 22)
        rows.append((pair, max(heights or [120])))

    title = str(getattr(card, "title", None) or "LOLKASTATS")
    title_lines = wrap_pixels(title, title_font, width - 2 * margin)
    description = str(getattr(card, "description", None) or "")
    desc_lines = wrap_pixels(description, desc_font, width - 2 * margin) if description else []
    header_h = 36 + len(title_lines) * 54 + (len(desc_lines) * 31 + 18 if desc_lines else 18)
    content_top = max(170, header_h + 28)
    footer_h = 24
    content_h = sum(row_h + 18 for _, row_h in rows)
    height = content_top + content_h + footer_h
    height = max(430, height)

    img = Image.new("RGB", (width, height), (8, 8, 12))
    draw = ImageDraw.Draw(img)

    # Black / graphite background with a restrained red accent.
    for y in range(height):
        t = y / max(1, height)
        red = int(22 - 13 * t)
        draw.line((0, y, width, y), fill=(red, 8, 14))
    draw.rectangle((0, 0, width, 13), fill=(224, 28, 48))
    draw.polygon([(900, 0), (1200, 0), (1200, 260)], fill=(38, 9, 17))

    y = 38
    for line in title_lines:
        draw.text((margin, y), line, font=title_font, fill=(255, 255, 255))
        y += 54
    y += 4
    for line in desc_lines:
        draw.text((margin + 2, y), line, font=desc_font, fill=(190, 190, 198))
        y += 31
    draw.line((margin, content_top - 16, width - margin, content_top - 16),
              fill=(110, 22, 35), width=2)

    top = content_top
    for pair, row_h in rows:
        for col, (label_lines, value_lines) in enumerate(pair):
            x = margin + col * (tile_w + gap_x)
            draw.rounded_rectangle(
                (x, top, x + tile_w, top + row_h),
                radius=18, fill=(18, 18, 25), outline=(104, 24, 38), width=2
            )
            draw.rounded_rectangle(
                (x, top, x + 7, top + row_h),
                radius=3, fill=(225, 28, 48)
            )
            label_y = top + 20
            for line in label_lines:
                draw.text((x + 25, label_y), line, font=label_font, fill=(244, 62, 78))
                label_y += 27
            value_y = label_y + 12
            for line in value_lines:
                draw.text((x + 25, value_y), line, font=value_font, fill=(238, 238, 242))
                value_y += 33
        top += row_h + 18

    output = BytesIO()
    img.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output

async def send_card(ctx, card, *, ephemeral=False):
    # Send only the PNG. Some LOLKA interactions are already acknowledged
    # by the framework before this callback runs, so never defer twice.
    interaction = getattr(ctx, "interaction", None)
    response = getattr(interaction, "response", None)
    deferred = bool(response and response.is_done())
    try:
        print(f"[CARD] rendering title={getattr(card, 'title', 'LOLKASTATS')} acknowledged={deferred}", flush=True)
        if not deferred:
            await ctx.defer(ephemeral=ephemeral)
            deferred = True
        image_bytes = render_card_image(card)
        image_file = discord.File(image_bytes, filename="lolkastats-card.png")
        await ctx.followup.send(file=image_file, ephemeral=ephemeral)
        print("[CARD] image follow-up sent", flush=True)
    except Exception as exc:
        import traceback
        print(f"[CARD ERROR] {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        try:
            fallback = "Не получилось отправить PNG-баннер. Ошибка записана в журнал."
            is_acknowledged = bool(response and response.is_done())
            if deferred or is_acknowledged:
                await ctx.followup.send(content=fallback, ephemeral=ephemeral)
            else:
                await ctx.respond(content=fallback, ephemeral=ephemeral)
            print("[CARD] error notice sent", flush=True)
        except Exception as reply_exc:
            print(f"[CARD FALLBACK ERROR] {type(reply_exc).__name__}: {reply_exc}", flush=True)
            traceback.print_exc()
            raise


@client.slash_command(name="stats", description="Общая статистика этого сервера")
async def slash_stats(ctx):
    print(f"[COMMAND] stats callback started guild={getattr(ctx.guild, 'id', None)}", flush=True)
    if not ctx.guild:
        return await send_card(ctx, banner("Статистика", "Команда работает внутри сервера."), ephemeral=True)
    data = guild_snapshot(ctx.guild)
    print(f"[COMMAND] stats snapshot ready messages={data['messages_7d']}", flush=True)
    card = banner(f"Обзор сервера · {data['name']}", "Сводка активности за последние 7 дней.")
    metric(card, "Участники", f"{data['members']:,}".replace(",", " "))
    metric(card, "Онлайн сейчас*", f"{data['online_approx']:,}".replace(",", " "))
    metric(card, "Сообщения · 7 дней", f"{data['messages_7d']:,}".replace(",", " "))
    metric(card, "Новые участники", data["joins_7d"])
    metric(card, "Покинули сервер", data["leaves_7d"])
    metric(card, "Входы в голосовые", data["voice_joins_7d"])
    card.add_field(name="Сбор данных", value="Общая статистика автоматически учитывает активность всех участников: только суммарные счётчики, без текста сообщений. Личные профили, XP и рейтинги по никам включаются отдельно через /consent.", inline=False)
    card.set_footer(text="*Онлайн — приблизительная оценка по доступным статусам · LOLKASTATS")
    await send_card(ctx, card)


@client.slash_command(name="activity", description="Активность сервера за последние 7 дней")
async def slash_activity(ctx):
    if not ctx.guild:
        return await send_card(ctx, banner("Активность", "Команда работает внутри сервера."), ephemeral=True)
    data = guild_snapshot(ctx.guild)
    counts = {item["day"]: item["count"] for item in data["daily_messages"]}
    days = [(datetime.now(timezone.utc).date() - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    maximum = max([counts.get(day, 0) for day in days] or [0])
    lines = [f"`{day[5:]}`  {progress_bar(counts.get(day, 0), maximum)}  **{counts.get(day, 0)}**" for day in days]
    card = banner(f"Активность · {data['name']}", "Динамика сообщений за последние 7 дней.")
    metric(card, "Всего сообщений", f"{data['messages_7d']:,}".replace(",", " "))
    metric(card, "Среднее за день", f"{data['messages_7d'] / 7:.1f}")
    card.add_field(name="По дням", value="\n".join(lines), inline=False)
    card.add_field(name="Важно", value="Счётчик автоматически учитывает сообщения всех участников сервера. Содержание сообщений не читается и не сохраняется.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="rank", description="Топ участников по сообщениям за 7 дней")
async def slash_rank(ctx):
    if not ctx.guild:
        return await send_card(ctx, banner("Рейтинг", "Команда работает внутри сервера."), ephemeral=True)
    data = guild_snapshot(ctx.guild)
    card = banner(f"Топ участников · {ctx.guild.name}", "Самые активные участники за 7 дней.")
    if not data["top_members"]:
        card.description = "Пока нет участников в рейтинге.\n\nЧтобы попасть в него, участнику нужно добровольно включить персональную статистику командой /consent."
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, item in enumerate(data["top_members"], 1):
            medal = medals[i - 1] if i <= 3 else f"`{i:02}`"
            lines.append(f"{medal} **{item['name']}**\n　`{item['messages']:,}` сообщений".replace(",", " "))
        card.add_field(name="Лидерборд", value="\n".join(lines), inline=False)
        card.add_field(name="Конфиденциальность", value="В рейтинге только участники, которые сами включили участие через /consent.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="profile", description="Статистика участника за 7 дней")
async def slash_profile(ctx, member: discord.Member = None):
    if not ctx.guild:
        return await send_card(ctx, banner("Профиль", "Команда работает внутри сервера."), ephemeral=True)
    target = member or ctx.author
    since = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    row = db.execute("""SELECT username,COALESCE(SUM(count),0) AS messages
                        FROM guild_daily_messages WHERE guild_id=? AND user_id=? AND day>=?
                        GROUP BY username""", (str(ctx.guild.id), str(target.id), since)).fetchone()
    consent = db.execute("SELECT 1 FROM member_consents WHERE guild_id=? AND user_id=?",
                         (str(ctx.guild.id), str(target.id))).fetchone()
    if not consent:
        return await send_card(ctx, banner("Профиль закрыт", "Этот участник не включил персональную статистику. Данные не показываются."), ephemeral=True)
    messages = int(row["messages"]) if row else 0
    card = banner(f"Профиль · {getattr(target, 'display_name', target.name)}", "Персональная активность за последние 7 дней.")
    card.set_thumbnail(url=target.display_avatar.url)
    metric(card, "Сообщения", f"{messages:,}".replace(",", " "))
    metric(card, "Среднее в день", f"{messages / 7:.1f}")
    progress_row = db.execute("SELECT xp FROM member_progress WHERE guild_id=? AND user_id=?", (str(ctx.guild.id), str(target.id))).fetchone()
    xp = int(progress_row["xp"]) if progress_row else 0
    level, into_level, needed = level_values(xp)
    metric(card, "Уровень", level)
    metric(card, "Опыт", f"{xp:,} XP".replace(",", " "))
    card.add_field(name="Прогресс уровня", value=f"{progress_bar(into_level, needed, 18)}  {into_level}/{needed} XP", inline=False)
    card.add_field(name="Статус участия", value="🟢 Добровольное участие включено", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="consent", description="Добровольно включить персональную статистику")
async def slash_consent(ctx):
    if not ctx.guild:
        return await send_card(ctx, banner("Участие", "Команда работает внутри сервера."), ephemeral=True)
    db.execute("""INSERT INTO member_consents(guild_id,user_id,username,consented_at)
                  VALUES(?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
                  username=excluded.username, consented_at=excluded.consented_at""",
               (str(ctx.guild.id), str(ctx.author.id), getattr(ctx.author, "display_name", ctx.author.name), now_iso()))
    ensure_member(ctx.guild, ctx.author)
    db.commit()
    card = banner("Личный профиль включён", "🟢 Включена дополнительная персональная статистика. Для общей статистики сервера эта команда не нужна.")
    card.add_field(name="Что будет учитываться", value="Твой ник, личное количество сообщений и XP — для профиля, уровня и рейтинга этого сервера.", inline=False)
    card.add_field(name="Контроль", value="В любой момент используй /withdraw, чтобы отключить участие и удалить свою персональную статистику.", inline=False)
    card.add_field(name="Политика конфиденциальности", value="https://famesotnikov-create.github.io/lolkastats/privacy.html", inline=False)
    await send_card(ctx, card, ephemeral=True)


@client.slash_command(name="withdraw", description="Отключить участие и удалить личную статистику")
async def slash_withdraw(ctx):
    if not ctx.guild:
        return await send_card(ctx, banner("Участие", "Команда работает внутри сервера."), ephemeral=True)
    db.execute("DELETE FROM member_consents WHERE guild_id=? AND user_id=?", (str(ctx.guild.id), str(ctx.author.id)))
    db.execute("DELETE FROM guild_daily_messages WHERE guild_id=? AND user_id=?", (str(ctx.guild.id), str(ctx.author.id)))
    db.execute("DELETE FROM guild_members WHERE guild_id=? AND user_id=?", (str(ctx.guild.id), str(ctx.author.id)))
    db.execute("DELETE FROM member_progress WHERE guild_id=? AND user_id=?", (str(ctx.guild.id), str(ctx.author.id)))
    db.commit()
    card = banner("Персональные данные удалены", "⚪ Участие отключено. Твои персональные записи и история сообщений в LOLKASTATS удалены.")
    card.add_field(name="Что дальше", value="Общая статистика сервера продолжит учитывать только суммарное число сообщений без привязки к твоему аккаунту.", inline=False)
    await send_card(ctx, card, ephemeral=True)


def level_values(xp):
    level = int((max(0, xp) / 100) ** 0.5) + 1
    current_floor = (level - 1) ** 2 * 100
    next_floor = level ** 2 * 100
    return level, max(0, xp - current_floor), max(1, next_floor - current_floor)


@client.slash_command(name="level", description="Уровень и опыт участника")
async def slash_level(ctx, member: discord.Member = None):
    if not ctx.guild:
        return await send_card(ctx, banner("Уровень", "Команда работает внутри сервера."), ephemeral=True)
    target = member or ctx.author
    consent = db.execute("SELECT 1 FROM member_consents WHERE guild_id=? AND user_id=?",
                         (str(ctx.guild.id), str(target.id))).fetchone()
    if not consent:
        return await send_card(ctx, banner("Уровень закрыт", "Участник должен включить /consent, чтобы получать опыт и отображаться в персональной статистике."), ephemeral=True)
    row = db.execute("SELECT xp FROM member_progress WHERE guild_id=? AND user_id=?",
                     (str(ctx.guild.id), str(target.id))).fetchone()
    xp = int(row["xp"]) if row else 0
    level, into_level, needed = level_values(xp)
    messages = db.execute("SELECT COALESCE(SUM(count),0) AS total FROM guild_daily_messages WHERE guild_id=? AND user_id=?",
                          (str(ctx.guild.id), str(target.id))).fetchone()
    card = banner(f"Уровень · {getattr(target, 'display_name', target.name)}", "Прогресс участника в LOLKASTATS.")
    card.set_thumbnail(url=target.display_avatar.url)
    metric(card, "Уровень", level)
    metric(card, "Опыт всего", f"{xp:,}".replace(",", " "))
    metric(card, "До следующего", f"{needed - into_level} XP")
    metric(card, "Сообщения за период сбора", int(messages["total"]))
    card.add_field(name="Прогресс уровня", value=f"{progress_bar(into_level, needed, 22)}  {into_level}/{needed} XP", inline=False)
    card.add_field(name="Начисление опыта", value="10 XP за сообщение, не чаще одного раза в минуту. XP начисляется после добровольного включения личного профиля через /consent.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="voice", description="Кто сейчас в голосовых каналах")
async def slash_voice(ctx):
    if not ctx.guild:
        return await send_card(ctx, banner("Голосовые каналы", "Команда работает внутри сервера."), ephemeral=True)
    channels = list(ctx.guild.voice_channels)
    total = sum(len(ch.members) for ch in channels)
    data = guild_snapshot(ctx.guild)
    card = banner(f"Голосовая активность · {ctx.guild.name}", "Состояние голосовых каналов прямо сейчас.")
    metric(card, "Сейчас в войсе", total)
    metric(card, "Голосовых каналов", len(channels))
    metric(card, "Входы за 7 дней", data["voice_joins_7d"])
    lines = []
    for channel in channels:
        names = [getattr(m, "display_name", m.name) for m in channel.members]
        lines.append(f"{channel.name}: {', '.join(names[:8]) if names else 'пусто'}")
    card.add_field(name="Каналы", value="\n".join(lines[:10]) or "Голосовых каналов нет.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="online", description="Текущий онлайн сервера")
async def slash_online(ctx):
    if not ctx.guild:
        return await send_card(ctx, banner("Онлайн", "Команда работает внутри сервера."), ephemeral=True)
    data = guild_snapshot(ctx.guild)
    percent = (data["online_approx"] / data["members"] * 100) if data["members"] else 0
    card = banner(f"Онлайн · {ctx.guild.name}", "Оценка присутствия участников на сервере.")
    metric(card, "Сейчас онлайн*", f'{data["online_approx"]:,}'.replace(",", " "))
    metric(card, "Всего участников", f'{data["members"]:,}'.replace(",", " "))
    metric(card, "Доля онлайна", f"{percent:.1f}%")
    card.add_field(name="Примечание", value="Онлайн приблизительный и зависит от доступности статусов LOLKA и включённых интентов.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="networktop", description="Топ участников среди подключённых серверов")
async def slash_networktop(ctx):
    since = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    rows = db.execute("""SELECT d.user_id,MAX(d.username) AS username,SUM(d.count) AS messages
                         FROM guild_daily_messages d
                         INNER JOIN member_consents c ON c.guild_id=d.guild_id AND c.user_id=d.user_id
                         WHERE d.day>=? GROUP BY d.user_id ORDER BY messages DESC LIMIT 10""",
                      (since,)).fetchall()
    card = banner("LOLKASTATS Network · Топ участников", "Рейтинг за 7 дней по всем серверам, где установлен бот.")
    if not rows:
        card.add_field(name="Пока пусто", value="Нет участников с добровольным согласием на подключённых серверах.", inline=False)
    else:
        lines = [f"{i:02}. {row['username']} — {int(row['messages']):,} сообщений".replace(",", " ")
                 for i, row in enumerate(rows, 1)]
        card.add_field(name="Рейтинг сети", value="\n".join(lines), inline=False)
    card.add_field(name="Охват", value=f"Сейчас бот видит только {len(client.guilds)} подключённых серверов, а не всю LOLKA.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="servertop", description="Топ серверов сети LOLKASTATS")
async def slash_servertop(ctx):
    snapshots = sorted([guild_snapshot(g) for g in client.guilds],
                       key=lambda item: item["messages_7d"], reverse=True)
    card = banner("LOLKASTATS Network · Топ серверов", "Сравнение подключённых серверов за последние 7 дней.")
    if not snapshots:
        card.add_field(name="Нет данных", value="Пока нет подключённых серверов.", inline=False)
    else:
        lines = [f"{i:02}. {item['name']} — {item['messages_7d']:,} сообщений · {item['members']:,} участников".replace(",", " ")
                 for i, item in enumerate(snapshots[:10], 1)]
        card.add_field(name="Рейтинг серверов", value="\n".join(lines), inline=False)
    card.add_field(name="Охват", value=f"В рейтинге только {len(snapshots)} серверов, где установлен LOLKASTATS.", inline=False)
    await send_card(ctx, card)


@client.slash_command(name="help", description="Список команд LOLKASTATS")
async def slash_help(ctx):
    card = banner("Команды", "Инструменты аналитики сообщества.")
    card.add_field(name="/stats", value="Общая сводка: участники, онлайн, сообщения, входы и выходы.", inline=False)
    card.add_field(name="/activity", value="График активности по дням за неделю.", inline=False)
    card.add_field(name="/rank", value="Топ участников, включивших личную статистику. Общие счётчики сервера учитывают всех.", inline=False)
    card.add_field(name="/profile", value="Личный профиль участника, если он добровольно включил персональную статистику.", inline=False)
    card.add_field(name="/consent", value="Необязательно: включить личный профиль, XP и персональный рейтинг. Общая статистика работает и без этой команды.", inline=False)
    card.add_field(name="/withdraw", value="Отключить участие и удалить персональную статистику.", inline=False)
    card.add_field(name="/level", value="Уровень, опыт и прогресс для участников с включённым личным профилем.", inline=False)
    card.add_field(name="/voice", value="Текущие голосовые каналы и участники.", inline=False)
    card.add_field(name="/online", value="Оценка текущего онлайна сервера.", inline=False)
    card.add_field(name="/networktop", value="Топ участников по подключённым серверам.", inline=False)
    card.add_field(name="/servertop", value="Рейтинг подключённых серверов.", inline=False)
    card.add_field(name="LOLKASTATS Network", value="Политика и информация: https://famesotnikov-create.github.io/lolkastats/", inline=False)
    await send_card(ctx, card, ephemeral=True)


async def health(request):
    user = getattr(client, "user", None)
    ready = client.is_ready()
    latency = getattr(client, "latency", None)
    return web.json_response({
        "ok": True,
        "status": "online" if ready else "disconnected",
        "bot_connected": ready,
        "bot_user": str(user) if user else None,
        "bot_user_id": str(user.id) if user and getattr(user, "id", None) else None,
        "gateway_latency_ms": round(latency * 1000, 1) if isinstance(latency, (int, float)) else None,
        "storage_backend": STORAGE_BACKEND,
        "tracked_servers": len(client.guilds),
        "checked_at": now_iso()
    })


@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


_api_runner = None

async def start_api():
    global _api_runner
    if _api_runner is not None:
        return
    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/health", health)
    app.router.add_post("/telegram/webhook", telegram_webhook)
    app.router.add_get("/connect", connect_start)
    app.router.add_get("/oauth/callback", oauth_callback)
    app.router.add_get("/api/overview", overview)
    app.router.add_get("/api/servers", servers)
    app.router.add_get("/api/stats", stats)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    _api_runner = runner
    print(f"LOLKASTATS API listening on port {PORT}", flush=True)


if __name__ == "__main__":
    token = os.getenv("LOLKA_BOT_TOKEN")
    if not token:
        raise RuntimeError("Set LOLKA_BOT_TOKEN in your hosting provider's secret environment variables.")
    client.run(token)
