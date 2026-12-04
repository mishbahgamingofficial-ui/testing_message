
import asyncio
import logging
import os
import random
import sqlite3
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.errors import (
    FloodWaitError,
    PeerFloodError,
    UserPrivacyRestrictedError,
)
from telethon.sessions import StringSession

# ---------------------------------------------------------------------------
# Configuration (.env ya hosting environment variables se load hoga)
# ---------------------------------------------------------------------------
load_dotenv()

API_ID = int(os.environ.get("API_ID", "0"))
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
USER_SESSION_STRING = os.environ.get("USER_SESSION_STRING", "").strip()

BOT_WELCOME_TEXT = os.environ.get(
    "BOT_WELCOME_TEXT",
    "Welcome! Bot start karne ke liye shukriya.",
)
DEFAULT_OWNER_DM_TEXT = os.environ.get("OWNER_WELCOME_TEXT", "Hello")

# Optional: Force-join group/channel ka @username ya numeric ID (-100...)
# Agar tumhari personal ID usme admin hai toh forward-privacy users ko bhi resolve karne mein help milti hai
FORCE_CHAT = os.environ.get("FORCE_CHAT", "").strip()

# Delay range (seconds) — anti-spam safety ke liye
MIN_DELAY = float(os.environ.get("DM_MIN_DELAY", "3"))
MAX_DELAY = float(os.environ.get("DM_MAX_DELAY", "7"))

# Hosting (Render/Railway/Koyeb) ke liye optional health-check port
PORT = int(os.environ.get("PORT", "0"))
DB_PATH = Path(os.environ.get("DB_PATH", "bot_data.db"))

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("auto_dm_bot")

# ---------------------------------------------------------------------------
# SQLite Storage (restart ke baad bhi duplicate DM na jaye)
# ---------------------------------------------------------------------------
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                dm_sent INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.commit()


def record_user(user_id: int, username: str, first_name: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, first_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name
            """,
            (user_id, username or "", first_name or ""),
        )
        conn.commit()


def is_dm_already_sent(user_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT dm_sent FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return bool(row and row[0] == 1)


def mark_dm_sent(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET dm_sent = 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()


def get_owner_dm_text() -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'owner_dm_text'"
        ).fetchone()
    return row[0] if row else DEFAULT_OWNER_DM_TEXT


def set_owner_dm_text(text: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value) VALUES ('owner_dm_text', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (text,),
        )
        conn.commit()


def get_stats() -> tuple[int, int]:
    with sqlite3.connect(DB_PATH) as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        sent = conn.execute(
            "SELECT COUNT(*) FROM users WHERE dm_sent = 1"
        ).fetchone()[0]
    return total, sent


# ---------------------------------------------------------------------------
# Telethon Clients
# ---------------------------------------------------------------------------
bot_client = TelegramClient("bot_session", API_ID, API_HASH)
user_client = (
    TelegramClient(StringSession(USER_SESSION_STRING), API_ID, API_HASH)
    if USER_SESSION_STRING
    else None
)

# Runtime state
OWNER_ID: int = 0
BOT_USERNAME: str = ""
IN_PROGRESS_USERS: set[int] = set()
DM_LOCK = asyncio.Lock()


async def resolve_without_username(user_id: int, event) -> bool:
    """
    Bina username wale user ka access_hash user_client ke cache mein lane ki koshish:
    1) Forward Trick: Bot /start message ko owner ke DM mein forward karta hai,
       user_client bot chat se latest messages read karke access_hash cache kar leta hai.
    2) Optional FORCE_CHAT fallback: Agar FORCE_CHAT set hai aur owner usme admin/member hai.
    """
    if user_client is None or not OWNER_ID or not BOT_USERNAME:
        return False

    # Step 1: Forward Trick
    try:
        await bot_client.forward_messages(OWNER_ID, event.message)
        await asyncio.sleep(1.5)
        recent = await user_client.get_messages(BOT_USERNAME, limit=5)
        found = False
        for msg in recent:
            fwd = getattr(msg, "fwd_from", None)
            fwd_uid = getattr(getattr(fwd, "from_id", None), "user_id", None)
            if fwd_uid == user_id:
                found = True
                try:
                    await msg.delete()
                except Exception:
                    pass
                break
        if found:
            return True
    except Exception as exc:
        log.warning("Forward trick fail hua (%s): %s", user_id, exc)

    # Step 2: Optional common group/channel fallback
    if FORCE_CHAT:
        try:
            chat_ref = int(FORCE_CHAT) if FORCE_CHAT.lstrip("-").isdigit() else FORCE_CHAT
            async for participant in user_client.iter_participants(chat_ref, limit=200):
                if participant.id == user_id:
                    return True
        except Exception as exc:
            log.warning("FORCE_CHAT lookup fail hua (%s): %s", user_id, exc)

    return False


async def send_hello_from_owner(user, event) -> None:
    """Personal ID (user_client) se user ko welcome DM bhejta hai."""
    if user_client is None or not user:
        return
    if user.id == OWNER_ID or getattr(user, "bot", False):
        return
    if is_dm_already_sent(user.id) or user.id in IN_PROGRESS_USERS:
        return

    IN_PROGRESS_USERS.add(user.id)
    try:
        # Random anti-spam delay
        await asyncio.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

        dm_text = get_owner_dm_text()
        username = getattr(user, "username", None)

        # Ek time par ek hi DM bhejna safe rehta hai (flood avoid karne ke liye)
        async with DM_LOCK:
            if username:
                target = username
            else:
                await resolve_without_username(user.id, event)
                target = user.id

            await user_client.send_message(target, dm_text)
            mark_dm_sent(user.id)
            log.info("Owner DM sent -> %s (%s)", user.id, username or "no_username")

    except FloodWaitError as exc:
        log.warning("FloodWait (%ss) for user %s — waiting...", exc.seconds, user.id)
        await asyncio.sleep(exc.seconds + 2)
        try:
            target = getattr(user, "username", None) or user.id
            await user_client.send_message(target, get_owner_dm_text())
            mark_dm_sent(user.id)
            log.info("Owner DM sent after FloodWait -> %s", user.id)
        except Exception as retry_exc:
            log.error("Retry failed for %s: %s", user.id, retry_exc)

    except PeerFloodError:
        log.error(
            "PeerFloodError! Telegram ne personal account ko temporarily limit kar diya hai."
        )
    except (UserPrivacyRestrictedError, ValueError) as exc:
        log.warning(
            "Owner DM skipped for %s (privacy ya no access_hash): %s", user.id, exc
        )
    except Exception as exc:
        log.error("Unexpected error while DMing %s: %s", user.id, exc)
    finally:
        IN_PROGRESS_USERS.discard(user.id)


# ---------------------------------------------------------------------------
# Bot Event Handlers
# ---------------------------------------------------------------------------
@bot_client.on(events.NewMessage(pattern=r"(?i)^/start(?:\s+.*)?$"))
async def handle_start(event):
    if not event.is_private:
        return

    user = await event.get_sender()
    if not user:
        return

    record_user(
        user.id,
        getattr(user, "username", "") or "",
        getattr(user, "first_name", "") or "",
    )

    await event.respond(BOT_WELCOME_TEXT)

    # Background task taaki bot ka reply turant jaye aur slow na ho
    if user.id != OWNER_ID:
        asyncio.create_task(send_hello_from_owner(user, event))


@bot_client.on(events.NewMessage(pattern=r"(?i)^/stats$"))
async def handle_stats(event):
    if event.sender_id != OWNER_ID:
        return
    total, sent = get_stats()
    current_msg = get_owner_dm_text()
    await event.respond(
        f"Total Users: {total}\n"
        f"Owner DM Sent: {sent}\n"
        f"Current DM Text: {current_msg}"
    )


@bot_client.on(events.NewMessage(pattern=r"(?i)^/setmsg\s+(.+)$"))
async def handle_setmsg(event):
    if event.sender_id != OWNER_ID:
        return
    new_text = event.pattern_match.group(1).strip()
    if not new_text:
        await event.respond("Usage: `/setmsg Hello bhai!`")
        return
    set_owner_dm_text(new_text)
    await event.respond(f"Owner DM message update ho gaya:\n\n{new_text}")


# ---------------------------------------------------------------------------
# Optional Health-Check Server (Render / Koyeb / Railway ke liye)
# ---------------------------------------------------------------------------
async def start_health_server() -> None:
    if PORT <= 0:
        return
    app = web.Application()
    app.router.add_get("/", lambda _req: web.Response(text="Bot is running!"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Health server listening on port %s", PORT)


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------
async def main() -> None:
    global OWNER_ID, BOT_USERNAME, user_client

    if not API_ID or not API_HASH or not BOT_TOKEN:
        raise SystemExit(
            "Error: API_ID, API_HASH, aur BOT_TOKEN set karna zaroori hai (.env check karo)."
        )

    init_db()
    await start_health_server()

    await bot_client.start(bot_token=BOT_TOKEN)
    bot_me = await bot_client.get_me()
    BOT_USERNAME = getattr(bot_me, "username", "") or ""
    log.info("Bot connected: @%s (%s)", BOT_USERNAME, bot_me.id)

    if user_client is not None:
        await user_client.connect()
        if not await user_client.is_user_authorized():
            log.error(
                "USER_SESSION_STRING invalid ya expire ho gaya hai! gen_session.py se naya banao."
            )
            user_client = None
        else:
            owner_me = await user_client.get_me()
            OWNER_ID = owner_me.id
            log.info(
                "Personal ID connected: %s (%s)",
                owner_me.first_name,
                OWNER_ID,
            )
    else:
        log.warning("USER_SESSION_STRING set nahi hai — sirf bot chalega, personal DM off rahega.")

    log.info("Bot ready hai! /start events ka wait kar raha hai...")
    await bot_client.run_until_disconnected()


if __name__ == "__main__":
    bot_client.loop.run_until_complete(main())