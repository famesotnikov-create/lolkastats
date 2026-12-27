import asyncio
import logging
import os

import lolka
import uvicorn
from fastapi import FastAPI

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("offstage-bot")

TOKEN = os.getenv("LOLKA_BOT_TOKEN", "").strip()
INVITE_URL = os.getenv("OFFSTAGE_INVITE_URL", "").strip()
PORT = int(os.getenv("PORT", "10000"))

if not TOKEN:
    log.warning("LOLKA_BOT_TOKEN is not set; starting health endpoint without Gateway connection")

app = FastAPI(title="OFF STAGE BOT", docs_url=None, redoc_url=None)
bot = lolka.Bot()


@app.get("/")
async def root():
    return {"service": "OFF STAGE BOT", "status": "online" if bot.is_ready() else "starting"}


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
    if not INVITE_URL:
        await ctx.respond(
            "Приглашение OFF STAGE HQ пока не настроено. Попробуй позже.",
            ephemeral=True,
        )
        return

    await ctx.respond(
        f"Приглашение в OFF STAGE HQ: {INVITE_URL}",
        ephemeral=True,
    )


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
