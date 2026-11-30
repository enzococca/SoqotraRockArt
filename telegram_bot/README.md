# Soqotra Telegram bot

Lets authorized field users add rock art records from Telegram (`/new`: photo → location → site → motif → type). Images go to Dropbox (`original_images/`, `thumbnails/`), records to the shared Postgres used by the web app.

## Deploy (Railway service `telegram-bot`)

- Root directory: `/telegram_bot`, config: `/telegram_bot/railway.json` (Railpack, `python bot.py`).
- Watch path `/telegram_bot/**`: only changes in this folder redeploy the bot.
- Variables: `BOT_TOKEN`, `DATABASE_URL`, `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN`, `ADMIN_BOOTSTRAP_USER_ID`.
- Run a single instance: two pollers on the same token cause `getUpdates` Conflicts (a brief one during redeploy is expected).

## Commands

`/start`, `/help`, `/me`, `/new`, `/cancel`; admins: `/invite`, `/revoke`, `/users`.
