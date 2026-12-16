import os
import re
import json
import asyncio
import logging
import urllib.request
import urllib.parse
from typing import Optional

import aiosqlite
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telethon import TelegramClient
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
DB_PATH = os.getenv("DB_PATH", "/app/data/scanner.db")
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
            "user_id INTEGER, username TEXT UNIQUE, first_name TEXT, "
            "price_ton REAL DEFAULT 0, "
            "is_ru INTEGER DEFAULT 0, shown INTEGER DEFAULT 0, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        for ddl in (
            "ALTER TABLE owners ADD COLUMN is_ru INTEGER DEFAULT 0",
            "ALTER TABLE owners ADD COLUMN shown INTEGER DEFAULT 0",
            "ALTER TABLE owners ADD COLUMN price_ton REAL DEFAULT 0",
        ):
            try:
                await db.execute(ddl)
            except Exception:
                pass
        await db.commit()


async def save_owner(username, user_id=None, first_name="", price=0, is_ru=0):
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
                    "price_ton=CASE WHEN ?>0 THEN ? ELSE price_ton END, "
                    "is_ru=MAX(is_ru, ?) WHERE id=?",
                    (
                        user_id,
                        first_name,
                        first_name,
                        price,
                        price,
                        is_ru,
                        ex[0],
                    ),
                )
            else:
                await db.execute(
                    "INSERT INTO owners (user_id, username, first_name, "
                    "price_ton, is_ru) VALUES (?,?,?,?,?)",
                    (user_id or 0, username, first_name, price, is_ru),
                )
            await db.commit()
            return True
        except Exception as e:
            log.warning("save_owner: %s", e)
            return False


def _is_ru_text(text: str) -> bool:
    if not text:
        return False
    cyr = len(re.findall(r"[А-Яа-яЁё]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    return cyr >= 2 and cyr >= lat


def _http_post(url: str, payload: dict, headers_extra=None, timeout: int = 25):
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://getgems.io",
        "Referer": "https://getgems.io/",
    }
    if headers_extra:
        headers.update(headers_extra)
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


async def fetch_cheap_nfts(limit: int = 100):
    """Берём дешёвые NFT (<= 30 TON) с GetGems GraphQL."""
    query = """
    query CheapNfts($maxPrice: BigInt!) {
      alphaSearch(limit: 50, cursor: null, query: "", filter: { price: { lte: $maxPrice } }) {
        items {
          ... on NftItem {
            id
            name
            address
            sale { price { value } }
            owner { address name }
          }
        }
      }
    }
    """
    max_nanoton = int(MAX_PRICE_TON * 1_000_000_000)
    try:
        data = await asyncio.to_thread(
            _http_post,
            "https://api.getgems.io/graphql",
            {"query": query, "variables": {"maxPrice": str(max_nanoton)}},
        )
    except Exception as e:
        log.warning("GetGems error: %s", e)
        return []

    arr = (
        (data.get("data") or {})
        .get("alphaSearch", {})
        .get("items", [])
    )
    log.info("GetGems cheap nfts: %d", len(arr))

    out = []
    for it in arr:
        sale = it.get("sale") or {}
        price_obj = sale.get("price") or {}
        try:
            price_ton = float(price_obj.get("value", 0)) / 1_000_000_000.0
        except Exception:
            price_ton = 0.0
        if price_ton <= 0 or price_ton > MAX_PRICE_TON:
            continue
        owner = it.get("owner") or {}
        addr = owner.get("address") if isinstance(owner, dict) else None
        name = owner.get("name") if isinstance(owner, dict) else None
        if not addr and not name:
            continue
        out.append(
            {
                "address": addr,
                "name": name,
                "price": price_ton,
                "nft": it.get("name"),
            }
        )
    return out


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
        try:
            full = await self.client(GetFullUserRequest(entity.id))
            about = full.full_user.about or ""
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
            "is_ru": is_ru,
        }

    async def parse_and_verify(self, limit: int = 10):
        result = []
        items = await fetch_cheap_nfts(limit=100)
        log.info("Cheap items: %d", len(items))

        async with aiosqlite.connect(DB_PATH) as db:
            row = await db.execute("SELECT username FROM owners WHERE shown=1")
            shown = {r[0] for r in await row.fetchall()}

        for it in items:
            if len(result) >= limit:
                break
            uname = it.get("name")
            if isinstance(uname, str) and uname:
                uname = uname.lstrip("@")
            else:
                continue
            if uname in shown:
                continue
            info = await self.get_user_info(uname)
            if not info:
                await asyncio.sleep(0.4)
                continue
            await save_owner(
                info["username"],
                user_id=info["id"],
                first_name=info["first_name"],
                price=it["price"],
                is_ru=info["is_ru"],
            )
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE owners SET shown=1 WHERE username=?",
                    (info["username"],),
                )
                await db.commit()
            result.append(
                {
                    "username": info["username"],
                    "price": it["price"],
                    "is_ru": info["is_ru"],
                }
            )
            await asyncio.sleep(0.4)

        return result


def authorized(update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def cmd_start(update, context):
    if not authorized(update):
        return
    await update.message.reply_text(
        "ROCKET NFT PARSER (дешёвые NFT)\n\n"
        "/parser — 10 новых юзов с NFT ≤ 30 TON\n"
        "/owners — сохранённые (по 10)\n"
        "/reset — сбросить «показанные»\n"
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
    await update.message.reply_text("Ищу 10 новых юзов с дешёвыми NFT...")
    res = await ubot.parse_and_verify(limit=10)
    if not res:
        await update.message.reply_text(
            "Не удалось найти новых. Попробуй /reset или позже."
        )
        return
    lines = [f"Найдено новых: {len(res)}"]
    for i, u in enumerate(res, 1):
        mark = " 🇷🇺" if u.get("is_ru") else ""
        lines.append(f"{i}. @{u['username']} — {u['price']:.1f} TON{mark}")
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
            "SELECT username, price_ton, is_ru FROM owners "
            "ORDER BY id DESC LIMIT 10 OFFSET ?",
            (offset,),
        )
        rows = await row.fetchall()
    if not rows:
        await update.message.reply_text("Пока никого.")
        return
    lines = [f"Юзы {offset + 1}–{offset + len(rows)}:"]
    for uname, price, is_ru in rows:
        mark = " 🇷🇺" if is_ru else ""
        lines.append(f"• @{uname} — {price:.1f} TON{mark}")
    lines.append(f"\nСледующие: /owners {offset + 10}")
    await update.message.reply_text("\n".join(lines))


async def cmd_reset(update, context):
    if not authorized(update):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE owners SET shown=0")
        await db.commit()
    await update.message.reply_text("Сброшено.")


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
        row = await db.execute("SELECT COUNT(*) FROM owners")
        cnt = (await row.fetchone())[0]
        row2 = await db.execute("SELECT COUNT(*) FROM owners WHERE shown=1")
        shown = (await row2.fetchone())[0]
    await update.message.reply_text(
        f"Юзов в базе: {cnt}\nПоказано уже: {shown}"
    )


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
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("pm", cmd_pm))
    app.add_handler(CommandHandler("status", cmd_status))
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    log.info("ROCKET NFT PARSER (дешёвые NFT) запущен")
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
