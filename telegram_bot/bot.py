"""
Soqotra Rock Art Telegram bot — field-capture for new records.

Flow (English):
    /start → welcome + auth check
    /new   → photo → location → site → motif → type → confirm → save

Admin-only:
    /invite <user_id> [--admin]   – authorize a new user
    /revoke <user_id>             – remove access
    /users                        – list authorized users

Persistence: same Postgres + Dropbox as the web app.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from io import BytesIO

import dropbox
import psycopg2
from PIL import Image as PILImage
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
BOT_TOKEN = os.environ['BOT_TOKEN']
DATABASE_URL = os.environ['DATABASE_URL']
DROPBOX_APP_KEY = os.environ['DROPBOX_APP_KEY']
DROPBOX_APP_SECRET = os.environ['DROPBOX_APP_SECRET']
DROPBOX_REFRESH_TOKEN = os.environ['DROPBOX_REFRESH_TOKEN']
ADMIN_BOOTSTRAP_USER_ID = int(os.environ.get('ADMIN_BOOTSTRAP_USER_ID', '0') or '0')

DROPBOX_ORIGINAL_FOLDER = '/Soqotra/ROCKART DATABASE/original_images'
DROPBOX_THUMBNAIL_FOLDER = '/Soqotra/ROCKART DATABASE/thumbnails'
THUMB_SIZE = (200, 200)

# Postgres URL fix (Render-style)
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)

logging.basicConfig(
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    level=logging.INFO,
)
log = logging.getLogger('soqotra-bot')
# httpx logs every request URL at INFO, and Telegram URLs embed the bot token
logging.getLogger('httpx').setLevel(logging.WARNING)

# Conversation states
ASK_PHOTO, ASK_LOCATION, ASK_SITE, ASK_MOTIF, ASK_TYPE, CONFIRM = range(6)


# ---------------------------------------------------------------------------
# DB helpers (psycopg2, no ORM — minimal footprint)
# ---------------------------------------------------------------------------
def db():
    return psycopg2.connect(DATABASE_URL)


def init_schema_and_admin():
    """Create telegram_users table if missing and seed the bootstrap admin."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS telegram_users (
                id SERIAL PRIMARY KEY,
                telegram_user_id BIGINT UNIQUE NOT NULL,
                username VARCHAR(64),
                first_name VARCHAR(64),
                is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                invited_by BIGINT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen_at TIMESTAMP
            )
        """)
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_tg_users_uid ON telegram_users (telegram_user_id)"
        )
        if ADMIN_BOOTSTRAP_USER_ID:
            cur.execute(
                """INSERT INTO telegram_users (telegram_user_id, is_admin, is_active)
                   VALUES (%s, TRUE, TRUE)
                   ON CONFLICT (telegram_user_id)
                   DO UPDATE SET is_admin = TRUE, is_active = TRUE""",
                (ADMIN_BOOTSTRAP_USER_ID,),
            )
        conn.commit()
    log.info('telegram_users schema ready, bootstrap admin id=%s', ADMIN_BOOTSTRAP_USER_ID)


def get_tg_user(uid: int):
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT telegram_user_id, is_admin, is_active FROM telegram_users WHERE telegram_user_id = %s",
            (uid,),
        )
        return cur.fetchone()


def is_authorized(uid: int) -> bool:
    row = get_tg_user(uid)
    return bool(row and row[2])  # is_active


def is_admin(uid: int) -> bool:
    row = get_tg_user(uid)
    return bool(row and row[1] and row[2])


def touch_user(update: Update):
    u = update.effective_user
    if not u:
        return
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE telegram_users
               SET username = %s, first_name = %s, last_seen_at = CURRENT_TIMESTAMP
               WHERE telegram_user_id = %s""",
            (u.username, u.first_name, u.id),
        )
        conn.commit()


def list_types() -> list[str]:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT type_name FROM type_descriptions ORDER BY type_name")
        return [r[0] for r in cur.fetchall()]


def insert_record(site, motif, type_, lat, lng, image_path, thumbnail_path, original_filename) -> int:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO rockart (site, motif, type, latitude, longitude, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
               RETURNING id""",
            (site, motif, type_ or None, lat, lng),
        )
        record_id = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO images (record_id, image_path, thumbnail_path, original_filename, uploaded_at)
               VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)""",
            (record_id, image_path, thumbnail_path, original_filename),
        )
        conn.commit()
        return record_id


# ---------------------------------------------------------------------------
# Dropbox upload
# ---------------------------------------------------------------------------
def get_dbx():
    return dropbox.Dropbox(
        oauth2_refresh_token=DROPBOX_REFRESH_TOKEN,
        app_key=DROPBOX_APP_KEY,
        app_secret=DROPBOX_APP_SECRET,
    )


def upload_image_pair(image_bytes: bytes, base_filename: str) -> tuple[str, str]:
    """Upload original + thumbnail to Dropbox. Returns (rel_original, rel_thumb)."""
    with PILImage.open(BytesIO(image_bytes)) as img:
        if img.mode in ('RGBA', 'LA', 'P'):
            bg = PILImage.new('RGB', img.size, (255, 255, 255))
            if img.mode == 'P':
                img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[-1] if img.mode == 'RGBA' else None)
            img = bg
        elif img.mode != 'RGB':
            img = img.convert('RGB')
        thumb = img.copy()
        thumb.thumbnail(THUMB_SIZE, PILImage.Resampling.LANCZOS)
        out = BytesIO()
        thumb.save(out, 'JPEG', quality=85)
        thumb_bytes = out.getvalue()

    thumb_filename = f'thumb_{base_filename.rsplit(".", 1)[0]}.jpg'
    dbx = get_dbx()
    mode = dropbox.files.WriteMode('overwrite')
    dbx.files_upload(image_bytes, f'{DROPBOX_ORIGINAL_FOLDER}/{base_filename}', mode=mode)
    dbx.files_upload(thumb_bytes, f'{DROPBOX_THUMBNAIL_FOLDER}/{thumb_filename}', mode=mode)
    return f'original_images/{base_filename}', f'thumbnails/{thumb_filename}'


# ---------------------------------------------------------------------------
# Auth decorator
# ---------------------------------------------------------------------------
def require_auth(handler):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else 0
        if not is_authorized(uid):
            await update.effective_message.reply_text(
                f"⛔ You are not authorized.\n"
                f"Ask the admin to /invite {uid}"
            )
            return ConversationHandler.END
        touch_user(update)
        return await handler(update, context)
    return wrapper


def require_admin(handler):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id if update.effective_user else 0
        if not is_admin(uid):
            await update.effective_message.reply_text("⛔ Admin only.")
            return
        return await handler(update, context)
    return wrapper


# ---------------------------------------------------------------------------
# Public commands
# ---------------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_authorized(uid):
        touch_user(update)
        await update.message.reply_text(
            f"👋 Welcome back, {update.effective_user.first_name}!\n\n"
            "Use /new to record a new rock-art find.\n"
            "Use /help to see all commands."
        )
    else:
        await update.message.reply_text(
            f"👋 Hi {update.effective_user.first_name}!\n\n"
            "This bot is invitation-only.\n"
            f"Your Telegram ID is *{uid}*.\n"
            "Send it to the admin to request access.",
            parse_mode='Markdown',
        )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "*Soqotra Rock Art bot*\n\n"
        "/new – record a new rock-art find\n"
        "/cancel – abort current flow\n"
        "/me – show your user info\n"
        "/help – this message\n"
    )
    if is_admin(update.effective_user.id):
        text += (
            "\n*Admin*\n"
            "/invite `<user_id>` `[--admin]` – authorize a user\n"
            "/revoke `<user_id>` – remove access\n"
            "/users – list authorized users\n"
        )
    await update.message.reply_text(text, parse_mode='Markdown')


async def me_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    row = get_tg_user(u.id)
    status = (
        f"✅ Authorized {'(admin)' if row and row[1] else ''}"
        if row and row[2] else "⛔ Not authorized"
    )
    await update.message.reply_text(
        f"*Your info*\n"
        f"ID: `{u.id}`\n"
        f"Username: @{u.username or '—'}\n"
        f"First name: {u.first_name or '—'}\n"
        f"Status: {status}",
        parse_mode='Markdown',
    )


# ---------------------------------------------------------------------------
# Admin commands
# ---------------------------------------------------------------------------
@require_admin
async def invite_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await update.message.reply_text("Usage: /invite <user_id> [--admin]")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id must be numeric.")
        return
    make_admin = '--admin' in args
    inviter = update.effective_user.id
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO telegram_users (telegram_user_id, is_admin, is_active, invited_by)
               VALUES (%s, %s, TRUE, %s)
               ON CONFLICT (telegram_user_id)
               DO UPDATE SET is_active = TRUE, is_admin = EXCLUDED.is_admin OR telegram_users.is_admin""",
            (target, make_admin, inviter),
        )
        conn.commit()
    await update.message.reply_text(
        f"✅ Authorized user `{target}`{' as admin' if make_admin else ''}.",
        parse_mode='Markdown',
    )


@require_admin
async def revoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await update.message.reply_text("Usage: /revoke <user_id>")
        return
    try:
        target = int(args[0])
    except ValueError:
        await update.message.reply_text("user_id must be numeric.")
        return
    if target == update.effective_user.id:
        await update.message.reply_text("You can't revoke yourself.")
        return
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE telegram_users SET is_active = FALSE, is_admin = FALSE WHERE telegram_user_id = %s",
            (target,),
        )
        affected = cur.rowcount
        conn.commit()
    if affected:
        await update.message.reply_text(f"🔒 Revoked access for `{target}`.", parse_mode='Markdown')
    else:
        await update.message.reply_text(f"User `{target}` not found.", parse_mode='Markdown')


@require_admin
async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT telegram_user_id, username, first_name, is_admin, is_active
               FROM telegram_users
               ORDER BY is_active DESC, is_admin DESC, telegram_user_id"""
        )
        rows = cur.fetchall()
    if not rows:
        await update.message.reply_text("No users yet.")
        return
    lines = ["*Authorized users*"]
    for uid, username, first_name, admin, active in rows:
        flag = "👑" if admin else ("✅" if active else "⛔")
        name = f"@{username}" if username else (first_name or "—")
        lines.append(f"{flag} `{uid}` — {name}")
    await update.message.reply_text('\n'.join(lines), parse_mode='Markdown')


# ---------------------------------------------------------------------------
# /new conversation
# ---------------------------------------------------------------------------
@require_auth
async def new_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "📸 *New rock-art find*\n\n"
        "Step 1/5: send me a *photo* of the rock art.",
        parse_mode='Markdown',
    )
    return ASK_PHOTO


async def got_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.photo:
        await update.message.reply_text("Please send a photo (not a document).")
        return ASK_PHOTO
    largest = update.message.photo[-1]
    context.user_data['photo_file_id'] = largest.file_id
    kb = ReplyKeyboardMarkup(
        [[KeyboardButton('📍 Send my location', request_location=True)]],
        one_time_keyboard=True, resize_keyboard=True,
    )
    await update.message.reply_text(
        "Step 2/5: now share the *GPS location* (paperclip → Location, "
        "or use the button below).",
        parse_mode='Markdown',
        reply_markup=kb,
    )
    return ASK_LOCATION


async def got_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.location:
        await update.message.reply_text("Please share a location.")
        return ASK_LOCATION
    loc = update.message.location
    context.user_data['lat'] = loc.latitude
    context.user_data['lng'] = loc.longitude
    await update.message.reply_text(
        f"✅ Location {loc.latitude:.6f}, {loc.longitude:.6f}\n\n"
        "Step 3/5: type the *site code* (e.g. SHP042).",
        parse_mode='Markdown',
        reply_markup=ReplyKeyboardRemove(),
    )
    return ASK_SITE


async def got_site(update: Update, context: ContextTypes.DEFAULT_TYPE):
    site = (update.message.text or '').strip()
    if not site:
        await update.message.reply_text("Site cannot be empty.")
        return ASK_SITE
    context.user_data['site'] = site
    await update.message.reply_text(
        "Step 4/5: type the *motif* identifier (e.g. M127).",
        parse_mode='Markdown',
    )
    return ASK_MOTIF


async def got_motif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    motif = (update.message.text or '').strip()
    if not motif:
        await update.message.reply_text("Motif cannot be empty.")
        return ASK_MOTIF
    context.user_data['motif'] = motif

    types = list_types()
    if types:
        # Build inline keyboard 2 columns
        rows = []
        row = []
        for t in types[:30]:  # cap
            row.append(InlineKeyboardButton(t, callback_data=f'type:{t}'))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([InlineKeyboardButton('— skip —', callback_data='type:')])
        await update.message.reply_text(
            "Step 5/5: pick a *type* (or skip).",
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup(rows),
        )
    else:
        context.user_data['type'] = ''
        return await preview_and_save(update, context)
    return ASK_TYPE


async def got_type(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chosen = q.data.split(':', 1)[1]
    context.user_data['type'] = chosen
    await q.edit_message_text(f"Type: {chosen or '(none)'}")
    return await preview_and_save(update, context)


async def preview_and_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    d = context.user_data
    chat = update.effective_chat
    msg = await context.bot.send_message(
        chat_id=chat.id,
        text=(
            f"💾 *Saving…*\n\n"
            f"Site: `{d['site']}`\n"
            f"Motif: `{d['motif']}`\n"
            f"Type: `{d.get('type') or '(none)'}`\n"
            f"Lat: `{d['lat']:.6f}`\n"
            f"Lng: `{d['lng']:.6f}`"
        ),
        parse_mode='Markdown',
    )

    try:
        # Download photo
        tg_file = await context.bot.get_file(d['photo_file_id'])
        bio = BytesIO()
        await tg_file.download_to_memory(out=bio)
        image_bytes = bio.getvalue()

        # Build filename: <site>_<motif>_telegram_<timestamp>.jpg
        ts = datetime.utcnow().strftime('%Y%m%dT%H%M%S')
        base_filename = f"{d['site']}_{d['motif']}_tg_{ts}.jpg"

        rel_orig, rel_thumb = await asyncio.to_thread(
            upload_image_pair, image_bytes, base_filename
        )

        record_id = await asyncio.to_thread(
            insert_record,
            d['site'], d['motif'], d.get('type'),
            d['lat'], d['lng'],
            rel_orig, rel_thumb, base_filename,
        )

        await msg.edit_text(
            f"✅ *Saved!*\n\n"
            f"Record id: `{record_id}`\n"
            f"Site: `{d['site']}`\n"
            f"Motif: `{d['motif']}`\n"
            f"Open: https://soqotra-rockart.up.railway.app/record/{record_id}\n\n"
            f"Send /new to add another.",
            parse_mode='Markdown',
            disable_web_page_preview=True,
        )
    except Exception as e:
        log.exception('save failed')
        await msg.edit_text(f"❌ Save failed: {e}\n\nTry /new again.")
    finally:
        context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Cancelled.",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ConversationHandler.END


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log handler errors; a polling Conflict during a redeploy overlap is expected."""
    from telegram.error import Conflict
    if isinstance(context.error, Conflict):
        log.warning('getUpdates conflict (another instance still polling, e.g. during redeploy)')
        return
    log.error('Unhandled error', exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text('Errore interno, riprova tra poco.')
        except Exception:
            pass


def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler('new', new_start)],
        states={
            ASK_PHOTO: [MessageHandler(filters.PHOTO, got_photo)],
            ASK_LOCATION: [MessageHandler(filters.LOCATION, got_location)],
            ASK_SITE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_site)],
            ASK_MOTIF: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_motif)],
            ASK_TYPE: [CallbackQueryHandler(got_type, pattern=r'^type:')],
        },
        fallbacks=[CommandHandler('cancel', cancel)],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler('start', start))
    app.add_handler(CommandHandler('help', help_cmd))
    app.add_handler(CommandHandler('me', me_cmd))
    app.add_handler(CommandHandler('invite', invite_cmd))
    app.add_handler(CommandHandler('revoke', revoke_cmd))
    app.add_handler(CommandHandler('users', users_cmd))
    app.add_handler(conv)
    app.add_error_handler(on_error)
    return app


def main():
    init_schema_and_admin()
    app = build_app()
    log.info('Starting bot polling…')
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
