import asyncio
import logging
import os
import sqlite3
from pathlib import Path

import lolka
import uvicorn
from fastapi import FastAPI

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("offstage-bot")

TOKEN = os.getenv("LOLKA_BOT_TOKEN", "").strip()
INVITE_URL = os.getenv("OFFSTAGE_INVITE_URL", "https://lolka.gg/deadlock").strip()
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = Path(os.getenv("OUTREACH_DB_PATH", "data/outreach.sqlite3"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
ADMIN_IDS = {
    value.strip()
    for value in os.getenv("OUTREACH_ADMIN_IDS", "").split(",")
    if value.strip()
}

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute(
    """
    CREATE TABLE IF NOT EXISTS dm_opt_ins (
        user_id TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        opted_in_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_invite_at TEXT
    )
    """
)
db.commit()

if not TOKEN:
    log.warning("LOLKA_BOT_TOKEN is not set; starting health endpoint without Gateway connection")

app = FastAPI(title="OFF STAGE BOT", docs_url=None, redoc_url=None)
bot = lolka.Bot()


@app.get("/")
async def root():
    return {
        "service": "OFF STAGE BOT",
        "status": "online" if bot.is_ready() else "starting",
        "bot_connected": bot.is_ready(),
        "dm_opt_ins": db.execute("SELECT COUNT(*) FROM dm_opt_ins").fetchone()[0],
    }


@app.get("/healthz")
async def healthz():
    ready = bot.is_ready()
    return {"ok": ready, "bot_connected": ready}


@bot.event
async def on_ready():
    log.info("Connected to LOLKA as %s (%s)", bot.user, bot.user.id)


@bot.slash_command(
    name="invite",
    description="Получить приглашение в сообщество OFF STAGE HQ",
)
async def invite(ctx: lolka.ApplicationContext):
    await ctx.respond(
        f"Приглашение в OFF STAGE HQ: {INVITE_URL}",
        ephemeral=True,
    )


@bot.slash_command(
    name="subscribe",
    description="Разрешить OFF STAGE BOT присылать приглашения в личные сообщения",
)
async def subscribe(ctx: lolka.ApplicationContext):
    user = ctx.author
    db.execute(
        """
        INSERT INTO dm_opt_ins(user_id, username)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET username=excluded.username
        """,
        (str(user.id), str(getattr(user, "display_name", user.name))),
    )
    db.commit()

    try:
        await user.send(
            "Ты включил личные приглашения OFF STAGE HQ. "
            f"Ссылка на Deadlock-сообщество: {INVITE_URL}\n\n"
            "Чтобы больше не получать такие сообщения, используй /unsubscribe на сервере."
        )
    except Exception as exc:
        log.info("Initial opt-in DM failed for user %s: %s", user.id, type(exc).__name__)
        await ctx.respond(
            "Подписка сохранена, но LOLKA не разрешила открыть с тобой личку. "
            "Проверь настройки личных сообщений и попробуй /subscribe ещё раз.",
            ephemeral=True,
        )
        return

    await ctx.respond(
        "Готово. Ты подписан на личные приглашения, первое сообщение отправлено. "
        "Отключить можно командой /unsubscribe.",
        ephemeral=True,
    )


@bot.slash_command(
    name="unsubscribe",
    description="Отключить личные приглашения OFF STAGE BOT",
)
async def unsubscribe(ctx: lolka.ApplicationContext):
    db.execute("DELETE FROM dm_opt_ins WHERE user_id = ?", (str(ctx.author.id),))
    db.commit()
    await ctx.respond(
        "Готово. Ты больше не получишь личные приглашения от OFF STAGE BOT.",
        ephemeral=True,
    )


@bot.slash_command(
    name="send_invites",
    description="Отправить приглашение только пользователям, добровольно подписавшимся",
)
async def send_invites(ctx: lolka.ApplicationContext):
    if str(ctx.author.id) not in ADMIN_IDS:
        await ctx.respond("Команда доступна только владельцу бота.", ephemeral=True)
        return

    rows = db.execute(
        "SELECT user_id, username FROM dm_opt_ins ORDER BY opted_in_at"
    ).fetchall()
    await ctx.respond(
        f"Начинаю отправку только {len(rows)} подписавшимся пользователям. "
        "Отписавшиеся и остальные участники сервера не затрагиваются.",
        ephemeral=True,
    )

    sent = 0
    failed = 0
    for user_id, username in rows:
        try:
            user = await bot.fetch_user(int(user_id))
            await user.send(
                "Приглашение в OFF STAGE HQ / Deadlock:\n"
                f"{INVITE_URL}\n\n"
                "Чтобы отключить такие сообщения, используй /unsubscribe на сервере."
            )
            db.execute(
                "UPDATE dm_opt_ins SET last_invite_at=CURRENT_TIMESTAMP WHERE user_id=?",
                (user_id,),
            )
            db.commit()
            sent += 1
        except Exception as exc:
            log.warning("Invite DM failed for %s (%s): %s", username, user_id, type(exc).__name__)
            failed += 1
        await asyncio.sleep(2)

    log.info("Opt-in invite run finished: sent=%s failed=%s", sent, failed)


async def main():
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=PORT,
            log_level="info",
        )
    )
    bot_task = asyncio.create_task(bot.start(TOKEN)) if TOKEN else None
    web_task = asyncio.create_task(server.serve())
    tasks = {web_task}
    if bot_task:
        tasks.add(bot_task)

    try:
        done, pending = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_EXCEPTION,
        )
        for task in done:
            if task.cancelled():
                continue
            exception = task.exception()
            if exception:
                raise exception
    finally:
        server.should_exit = True
        if bot_task and not bot.is_closed():
            await bot.close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
