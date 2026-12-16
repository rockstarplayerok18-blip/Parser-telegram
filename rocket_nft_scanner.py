import os
import re
import json
import asyncio
import logging
import urllib.request
from typing import Optional

import aiosqlite
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import User
from telethon.errors import FloodWaitError

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
SESSION_B64 = os.getenv("SESSION_B64", "")

MAX_PRICE_TON = 30.0
MIN_DISCOUNT = 20
SCANNING = False
SCAN_MODE = "both"
DB_PATH = os.getenv("DB_PATH", "/app/data/scanner.db")

FRAGMENT_BASE = "https://fragment.com"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124 Safari/537.36"
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ROCKET")


async def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "CREATE TABLE IF NOT EXISTS owners ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER, username TEXT, first_name TEXT, "
            "has_gifts INTEGER DEFAULT 0, "
            "gifts_count INTEGER DEFAULT 0, "
            "is_ru INTEGER DEFAULT 0, "
            "source TEXT, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_owners_username "
            "ON owners (username)"
        )
        await db.commit()


async def save_owner(username, user_id=None, first_name="", has_gifts=0, gifts_count=0, is_ru=0, source="parser"):
    username = (username or "").strip().lstrip("@")
    if not username:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            row = await db.execute(
                "SELECT id FROM owners WHERE username=?", (username,)
            )
            ex = await row.fetchone()
            if ex:
                await db.execute(
                    "UPDATE owners SET user_id=COALESCE(?, user_id), "
                    "first_name=CASE WHEN ?<>'' THEN ? ELSE first_name END, "
                    "has_gifts=?, gifts_count=?, is_ru=?, source=? WHERE id=?",
                    (
                        user_id,
                        first_name,
                        first_name,
                        has_gifts,
                        gifts_count,
                        is_ru,
                        source,
                        ex[0],
                    ),
                )
            else:
                await db.execute(
                    "INSERT INTO owners (user_id, username, first_name, "
                    "has_gifts, gifts_count, is_ru, source) VALUES (?,?,?,?,?,?,?)",
                    (
                        user_id or 0,
                        username,
                        first_name,
                        has_gifts,
                        gifts_count,
                        is_ru,
                        source,
                    ),
                )
            await db.commit()
            return True
        except Exception as e:
            log.warning("save_owner: %s", e)
            return False


def _http_get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _extract_usernames_from_html(html: str):
    users = set()
    for m in re.finditer(r"@([A-Za-z][A-Za-z0-9_]{3,31})", html):
        users.add(m.group(1))
    for m in re.finditer(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,31})", html):
        u = m.group(1)
        if u.lower() not in ("nft", "fragment", "telegram"):
            users.add(u)
    return list(users)


def _is_ru_text(text: str) -> bool:
    if not text:
        return False
    cyr = len(re.findall(r"[А-Яа-яЁё]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    return cyr >= 2 and cyr >= lat


class ScannerUserbot:
    def __init__(self, bot_app):
        self.bot_app = bot_app
        self.client = None

    async def start(self):
        if not SESSION_B64:
            raise RuntimeError("SESSION_B64 не задан.")
        session = StringSession(SESSION_B64)
        self.client = TelegramClient(session, API_ID, API_HASH)
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("Сессия не авторизована.")
        me = await self.client.get_me()
        log.info("Userbot запущен как %s (id=%s)", me.username, me.id)

    async def get_user_info(self, username: str):
        try:
            entity = await self.client.get_entity("@" + username.lstrip("@"))
        except Exception:
            return None
        if not isinstance(entity, User):
            return None
        first_name = entity.first_name or ""
        last_name = entity.last_name or ""
        about = ""
        lang = getattr(entity, "lang_code", "") or ""
        has_gifts = 0
        gifts_count = 0
        try:
            full = await self.client(GetFullUserRequest(entity.id))
            about = full.full_user.about or ""
            # В новых версиях Telethon подарки могут лежать в full_user
            for attr in ("saved_gifts", "gifts_count", "gifts"):
                val = getattr(full.full_user, attr, None)
                if val:
                    if isinstance(val, (list, tuple)):
                        gifts_count = len(val)
                        has_gifts = 1 if gifts_count else 0
                    elif isinstance(val, int):
                        gifts_count = val
                        has_gifts = 1 if val else 0
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds)
        except Exception:
            pass
        is_ru = 1 if (
            _is_ru_text(first_name)
            or _is_ru_text(last_name)
            or _is_ru_text(about)
            or lang.lower().startswith("ru")
        ) else 0
        return {
            "id": entity.id,
            "username": entity.username or username,
            "first_name": first_name,
            "last_name": last_name,
            "about": about,
            "lang": lang,
            "has_gifts": has_gifts,
            "gifts_count": gifts_count,
            "is_ru": is_ru,
        }

    async def collect_candidates(self):
        """Собирает кандидатов с Fragment Gifts."""
        candidates = set()
        for url in (
            f"{FRAGMENT_BASE}/gifts?filter=listed",
            f"{FRAGMENT_BASE}/gifts?sort=price_asc&filter=listed",
        ):
            try:
                html = await asyncio.to_thread(_http_get, url)
            except Exception as e:
                log.warning("fragment fetch %s: %s", url, e)
                continue
            candidates.update(_extract_usernames_from_html(html))
            await asyncio.sleep(1.0)
        return candidates

    async def parse_and_verify(self, limit: int = 10):
        """Ищет реальные юзы с подарками. Возвращает список подтверждённых."""
        verified = []
        candidates = await self.collect_candidates()
        log.info("Кандидатов с Fragment: %d", len(candidates))
        for uname in list(candidates)[:200]:
            if len(verified) >= limit:
                break
            info = await self.get_user_info(uname)
            if not info:
                await asyncio.sleep(0.5)
                continue
            if info["has_gifts"]:
                await save_owner(
                    info["username"],
                    user_id=info["id"],
                    first_name=info["first_name"],
                    has_gifts=1,
                    gifts_count=info["gifts_count"],
                    is_ru=info["is_ru"],
                    source="parser",
                )
                verified.append(info)
            await asyncio.sleep(0.5)
        return verified


def authorized(update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def cmd_start(update, context):
    if not authorized(update):
        return
    await update.message.reply_text(
        "ROCKET NFT PARSER\n\n"
        "/parser — найти 10 юзов с подарками/NFT\n"
        "/owners — показать сохранённых (10 шт.)\n"
        "/pm <id|@username> <текст> — написать в ЛС\n"
        "/status — состояние"
    )


async def cmd_parser(update, context):
    if not authorized(update):
        return
    ubot = context.application.bot_data.get("userbot")
    if not ubot or not ubot.client:
        await update.message.reply_text("Userbot не запущен.")
        return
    await update.message.reply_text("Ищу юзов с подарками/NFT...")
    res = await ubot.parse_and_verify(limit=10)
    if not res:
        await update.message.reply_text(
            "Не нашёл подтверждённых юзов с подарками. Попробуй ещё раз позже."
        )
        return
    lines = ["Найдены юзы с подарками/NFT:"]
    for u in res:
        mark = " 🇷🇺" if u.get("is_ru") else ""
        lines.append(
            f"• @{u['username']} — подарков: {u.get('gifts_count', 0)}{mark}"
        )
    lines.append("\nНаписать: /pm @username текст")
    await update.message.reply_text("\n".join(lines))


async def cmd_owners(update, context):
    if not authorized(update):
        return
    offset = 0
    if context.args:
        try:
            offset = max(0, int(context.args[0]))
        except ValueError:
            offset = 0
    async with aiosqlite.connect(DB_PATH) as db:
        row = await db.execute(
            "SELECT username, gifts_count, is_ru FROM owners "
            "WHERE has_gifts=1 ORDER BY gifts_count DESC LIMIT 10 OFFSET ?",
            (offset,),
        )
        rows = await row.fetchall()
    if not rows:
        await update.message.reply_text("Пока никого.")
        return
    lines = [f"Юзы с подарками {offset + 1}–{offset + len(rows)}:"]
    for uname, cnt, is_ru in rows:
        mark = " 🇷🇺" if is_ru else ""
        lines.append(f"• @{uname} — подарков: {cnt}{mark}")
    lines.append(f"\nСледующие: /owners {offset + 10}")
    await update.message.reply_text("\n".join(lines))


async def cmd_pm(update, context):
    if not authorized(update):
        return
    if len(context.args) < 2:
        await update.message.reply_text("Формат: /pm <user_id|@username> <текст>")
        return
    target = context.args[0]
    text = " ".join(context.args[1:])
    ubot = context.application.bot_data.get("userbot")
    if not ubot or not ubot.client:
        await update.message.reply_text("Userbot не запущен.")
        return
    try:
        if target.startswith("@"):
            entity = await ubot.client.get_entity(target)
        else:
            entity = await ubot.client.get_entity(int(target))
    except Exception as e:
        await update.message.reply_text(f"Не нашёл пользователя: {e}")
        return
    try:
        await ubot.client.send_message(entity.id, text)
        await update.message.reply_text(f"Отправлено @{entity.username or entity.id}")
    except Exception as e:
        await update.message.reply_text(f"Ошибка отправки: {e}")


async def cmd_status(update, context):
    if not authorized(update):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        row = await db.execute("SELECT COUNT(*) FROM owners WHERE has_gifts=1")
        cnt = (await row.fetchone())[0]
    await update.message.reply_text(f"Юзов с подарками в базе: {cnt}")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан")
    if OWNER_ID == 0:
        raise RuntimeError("OWNER_ID не задан")
    if not API_ID or not API_HASH:
        raise RuntimeError("API_ID / API_HASH не заданы")
    await init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    ubot = ScannerUserbot(app)
    await ubot.start()
    app.bot_data["userbot"] = ubot
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("parser", cmd_parser))
    app.add_handler(CommandHandler("owners", cmd_owners))
    app.add_handler(CommandHandler("pm", cmd_pm))
    app.add_handler(CommandHandler("status", cmd_status))
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    log.info("ROCKET NFT PARSER запущен")
    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        if ubot.client:
            await ubot.client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
