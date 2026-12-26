import asyncio
import os
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path

import lolka as discord
from aiohttp import web

DB_PATH = os.getenv("DATABASE_PATH", "data/lolkastats.sqlite3")
GUILD_ID = os.getenv("GUILD_ID", "")
PORT = int(os.getenv("PORT", "8080"))
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS daily_messages (
  day TEXT NOT NULL, user_id TEXT NOT NULL, username TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, user_id)
);
CREATE TABLE IF NOT EXISTS members (
  user_id TEXT PRIMARY KEY, username TEXT NOT NULL, joined_at TEXT,
  last_seen TEXT, messages INTEGER NOT NULL DEFAULT 0, is_bot INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS daily_joins (
  day TEXT PRIMARY KEY, joins INTEGER NOT NULL DEFAULT 0, leaves INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS daily_voice (
  day TEXT PRIMARY KEY, joins INTEGER NOT NULL DEFAULT 0
);
""")
db.commit()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True
intents.voice_states = True
client = discord.Client(intents=intents)

def today():
    return datetime.now(timezone.utc).date().isoformat()

def allowed_guild(guild):
    return not GUILD_ID or str(guild.id) == GUILD_ID

def ensure_member(user, joined_at=None):
    db.execute(
        """INSERT INTO members(user_id, username, joined_at, last_seen, is_bot)
           VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
           username=excluded.username,
           joined_at=COALESCE(members.joined_at, excluded.joined_at),
           last_seen=excluded.last_seen""",
        (str(user.id), getattr(user, "display_name", user.name),
         joined_at.isoformat() if joined_at else None,
         datetime.now(timezone.utc).isoformat(), int(getattr(user, "bot", False)))
    )

@client.event
async def on_ready():
    print(f"LOLKASTATS connected as {client.user}")
    for guild in client.guilds:
        if allowed_guild(guild):
            for member in guild.members:
                ensure_member(member, getattr(member, "joined_at", None))
    db.commit()

@client.event
async def on_message(message):
    if not message.guild or not allowed_guild(message.guild) or message.author.bot:
        return
    day = today()
    user_id = str(message.author.id)
    username = getattr(message.author, "display_name", message.author.name)
    ensure_member(message.author)
    db.execute(
        """INSERT INTO daily_messages(day,user_id,username,count) VALUES(?,?,?,1)
           ON CONFLICT(day,user_id) DO UPDATE SET
           count=count+1, username=excluded.username""",
        (day, user_id, username)
    )
    db.execute("UPDATE members SET messages=messages+1 WHERE user_id=?", (user_id,))
    db.commit()

@client.event
async def on_member_join(member):
    if not allowed_guild(member.guild):
        return
    ensure_member(member, getattr(member, "joined_at", None))
    db.execute(
        "INSERT INTO daily_joins(day,joins,leaves) VALUES(?,1,0) ON CONFLICT(day) DO UPDATE SET joins=joins+1",
        (today(),)
    )
    db.commit()

@client.event
async def on_member_remove(member):
    if not allowed_guild(member.guild):
        return
    db.execute(
        "INSERT INTO daily_joins(day,joins,leaves) VALUES(?,0,1) ON CONFLICT(day) DO UPDATE SET leaves=leaves+1",
        (today(),)
    )
    db.commit()

@client.event
async def on_voice_state_update(member, before, after):
    if not member.guild or not allowed_guild(member.guild):
        return
    if before.channel is None and after.channel is not None:
        db.execute(
            "INSERT INTO daily_voice(day,joins) VALUES(?,1) ON CONFLICT(day) DO UPDATE SET joins=joins+1",
            (today(),)
        )
        db.commit()

async def stats(request):
    if not GUILD_ID:
        return web.json_response({"error": "GUILD_ID is not configured"}, status=503)
    guild = client.get_guild(int(GUILD_ID))
    if not guild:
        return web.json_response({"error": "Configured server is not available to the bot"}, status=503)

    since = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    messages = db.execute(
        "SELECT day, SUM(count) AS total FROM daily_messages WHERE day>=? GROUP BY day ORDER BY day",
        (since,)
    ).fetchall()
    top = db.execute(
        """SELECT user_id, username, SUM(count) AS messages
           FROM daily_messages WHERE day>=? GROUP BY user_id,username
           ORDER BY messages DESC LIMIT 10""", (since,)
    ).fetchall()
    joins = db.execute(
        "SELECT COALESCE(SUM(joins),0) AS joins, COALESCE(SUM(leaves),0) AS leaves FROM daily_joins WHERE day>=?",
        (since,)
    ).fetchone()
    voice = db.execute("SELECT COALESCE(SUM(joins),0) AS total FROM daily_voice WHERE day>=?", (since,)).fetchone()
    return web.json_response({
        "source": "live",
        "server": {"id": str(guild.id), "name": guild.name, "members": guild.member_count,
                   "online_approx": sum(1 for m in guild.members if getattr(m, "status", None) != discord.Status.offline)},
        "messages_7d": sum(int(x["total"]) for x in messages),
        "joins_7d": int(joins["joins"]), "leaves_7d": int(joins["leaves"]),
        "voice_joins_7d": int(voice["total"]),
        "daily_messages": [{"day": x["day"], "count": int(x["total"])} for x in messages],
        "top_members": [{"id": x["user_id"], "name": x["username"], "messages": int(x["messages"])} for x in top],
        "collected_since": db.execute("SELECT MIN(day) FROM daily_messages").fetchone()[0]
    })

async def health(request):
    return web.json_response({"ok": True, "bot_connected": client.is_ready()})

async def start_api():
    app = web.Application()
    app.router.add_get("/api/stats", stats)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"LOLKASTATS API listening on port {PORT}")

class StatsClient(discord.Client):
    async def setup_hook(self):
        asyncio.create_task(start_api())

if __name__ == "__main__":
    token = os.getenv("LOLKA_BOT_TOKEN")
    if not token:
        raise RuntimeError("Set LOLKA_BOT_TOKEN in your hosting provider's secret environment variables.")
    if not GUILD_ID:
        raise RuntimeError("Set GUILD_ID to the numeric ID of your LOLKA server.")
    client = StatsClient(intents=intents)
    client.run(token)
