# OFF STAGE BOT

Отдельный сервис-бот для LOLKA. Он не публикует приветствия и не рассылает сообщения участникам.

## Возможности

- Подключение к LOLKA Gateway через официальный пакет `pylolka`.
- Автоматическое переподключение средствами библиотеки.
- Slash-команда `/invite`, которая выдаёт приглашение в OFF STAGE HQ по запросу пользователя.
- HTTP endpoints `/` и `/healthz` для проверки состояния сервиса.

## Переменные окружения

- `LOLKA_BOT_TOKEN` — секретный токен бота из портала разработчика LOLKA.
- `OFFSTAGE_INVITE_URL` — действующая ссылка-приглашение в OFF STAGE HQ.
- `PORT` — порт HTTP-сервера (Render задаёт автоматически).

Не добавляй токен в GitHub, код, логи или сообщения.

## Render

- Runtime: Python
- Root Directory: `offstage_bot`
- Build Command: `pip install -r requirements.txt`
- Start Command: `python main.py`
- Health Check Path: `/healthz`

На бесплатном Render Web Service процесс может засыпать при отсутствии входящего HTTP-трафика. Для постоянного присутствия 24/7 нужен постоянно работающий Background Worker или платный always-on инстанс. Никаких платных ресурсов без отдельного согласия не создавать.
