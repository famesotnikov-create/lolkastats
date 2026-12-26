# LOLKASTATS bot collector

This service connects to LOLKA through the official `lolka.py` library and collects **new activity from the moment it starts**. It does not store message text.

## Environment variables

- `LOLKA_BOT_TOKEN` — bot token. Add it only as a secret in the hosting provider; never commit it.
- `GUILD_ID` — numeric ID of the server to track.
- `PORT` — HTTP port (provided automatically by most hosts).
- `DATABASE_PATH` — SQLite file path; default `data/lolkastats.sqlite3`. Use a persistent disk on the host.

## Run

```bash
pip install -r requirements.txt
python bot/main.py
```

Endpoints:
- `/health` — bot/API health
- `/api/stats` — live server snapshot, last-7-day message totals, joins/leaves, voice joins and top chatters

## Required LOLKA setup

Enable the bot's **Message Content Intent**, **Server Members Intent**, and **Presence Intent** in the developer portal. The bot needs access to the server and read access to the channels you want counted. The collector also subscribes to voice-state events.

The dashboard is still a static GitHub Pages site at this stage. The API collector is a separate service; its URL must be configured in the frontend before live figures appear.
