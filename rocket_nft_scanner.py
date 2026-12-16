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
TONAPI_KEY = os.getenv("TONAPI_KEY", "")

MAX_PRICE_TON = 30.0
DB_PATH = os.getenv("DB_PATH", "/app/data/scanner.db")
TONAPI = "https://tonapi.io/v2"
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
            "user_id INTEGER, username TEXT UNIQUE, first_name TEXT, "
            "price_ton REAL DEFAULT 0, "
            "is_ru INTEGER DEFAULT 0, shown INTEGER DEFAULT 0, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS resolved_addrs ("
            "address TEXT PRIMARY KEY, username TEXT, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS seen_collections ("
            "address TEXT PRIMARY KEY, ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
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


async def save_resolved(address, username):
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT OR REPLACE INTO resolved_addrs (address, username) "
                "VALUES (?,?)",
                (address, username or ""),
            )
            await db.commit()
        except Exception:
            pass


async def get_resolved(address):
    async with aiosqlite.connect(DB_PATH) as db:
        row = await db.execute(
            "SELECT username FROM resolved_addrs WHERE address=?", (address,)
        )
        r = await row.fetchone()
        return r[0] if r else None


def _http_get(url: str, headers_extra=None, timeout: int = 15) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/json,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers_extra:
        headers.update(headers_extra)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _http_get_json(url: str, headers_extra=None, timeout: int = 15):
    raw = _http_get(url, headers_extra=headers_extra, timeout=timeout)
    try:
        return json.loads(raw)
    except Exception:
        return None


def _tonapi_headers():
    h = {"Accept": "application/json"}
    if TONAPI_KEY:
        h["Authorization"] = f"Bearer {TONAPI_KEY}"
    return h


def _is_ru_text(text: str) -> bool:
    if not text:
        return False
    cyr = len(re.findall(r"[А-Яа-яЁё]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    return cyr >= 2 and cyr >= lat


def _extract_username_from_html(html: str):
    for m in re.finditer(r"@([A-Za-z][A-Za-z0-9_]{3,31})", html):
        return m.group(1)
    for m in re.finditer(r"t\.me/([A-Za-z][A-Za-z0-9_]{3,31})", html):
        u = m.group(1)
        if u.lower() not in ("nft", "fragment", "telegram"):
            return u
    return None


async def fetch_all_collections():
    cols = []
    try:
        data = await asyncio.to_thread(
            _http_get_json,
            f"{TONAPI}/nfts/collections?limit=100",
            _tonapi_headers(),
            20,
        )
    except Exception as e:
        log.warning("TonAPI collections: %s", e)
        return cols
    if isinstance(data, dict):
        arr = data.get("nft_collections") or data.get("collections") or []
    elif isinstance(data, list):
        arr = data
    else:
        arr = []
    for c in arr:
        if isinstance(c, dict):
            addr = c.get("address")
            if addr:
                cols.append(addr)
    return cols


async def fetch_collection_items(col_addr, limit: int = 100):
    try:
        data = await asyncio.to_thread(
            _http_get_json,
            f"{TONAPI}/nfts/collections/{col_addr}/items?limit={limit}&offset=0",
            _tonapi_headers(),
            20,
        )
    except Exception as e:
        log.warning("TonAPI items %s: %s", col_addr, e)
        return []
    if isinstance(data, dict):
        return data.get("nft_items") or data.get("items") or []
    if isinstance(data, list):
        return data
    return []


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

    async def resolve_address_to_username(self, address: str):
        if not address:
            return None
        cached = await get_resolved(address)
        if cached is not None:
            return cached or None

        try:
            data = await asyncio.to_thread(
                _http_get_json,
                f"{TONAPI}/accounts/{urllib.parse.quote(address)}",
                _tonapi_headers(),
                15,
            )
            if isinstance(data, dict):
                name = data.get("name") or ""
                if isinstance(name, str) and name.startswith("@"):
                    u = name[1:]
                    await save_resolved(address, u)
                    return u
                for k in ("telegram", "username", "tg_username"):
                    v = data.get(k)
                    if isinstance(v, str) and v:
                        u = v.lstrip("@")
                        await save_resolved(address, u)
                        return u
        except Exception:
            pass

        try:
            q = urllib.parse.quote(address)
            html = await asyncio.to_thread(
                _http_get, f"{FRAGMENT_BASE}/search?query={q}"
            )
            u = _extract_username_from_html(html)
            if u:
                await save_resolved(address, u)
                return u
        except Exception:
            pass

        await save_resolved(address, "")
        return None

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

        async with aiosqlite.connect(DB_PATH) as db:
            row = await db.execute("SELECT username FROM owners WHERE shown=1")
            shown = {r[0] for r in await row.fetchall()}

        cols = await fetch_all_collections()
        log.info("Collections: %d", len(cols))

        for col in cols:
            if len(result) >= limit:
                break
            items = await fetch_collection_items(col, limit=100)
            if items:
                log.info("Collection %s -> %d items", col, len(items))
            for it in items:
                if len(result) >= limit:
                    break
                if not isinstance(it, dict):
                    continue

                owner_obj = it.get("owner") or {}
                if isinstance(owner_obj, dict):
                    addr = owner_obj.get("address")
                    name = owner_obj.get("name")
                else:
                    addr = it.get("owner_address")
                    name = it.get("owner_name")

                if not addr and not name:
                    continue

                uname = None
                if isinstance(name, str) and name:
                    uname = name.lstrip("@")
                if not uname:
                    uname = await self.resolve_address_to_username(addr)
                if not uname or uname in shown:
                    continue

                info = await self.get_user_info(uname)
                if not info:
                    await asyncio.sleep(0.4)
                    continue

                price_ton = 0.0
                sale = it.get("sale") or {}
                if isinstance(sale, dict):
                    p = sale.get("price") or {}
                    if isinstance(p, dict):
                        try:
                            price_ton = float(p.get("value", 0)) / 1_000_000_000.0
                        except Exception:
                            price_ton = 0.0
                if price_ton > MAX_PRICE_TON:
                    continue

                await save_owner(
                    info["username"],
                    user_id=info["id"],
                    first_name=info["first_name"],
                    price=price_ton,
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
                        "price": price_ton,
                        "is_ru": info["is_ru"],
                    }
                )
                await asyncio.sleep(0.4)
            await asyncio.sleep(1.2)

        log.info("Found users: %d", len(result))
        return result


def authorized(update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def cmd_start(update, context):
    if not authorized(update):
        return
    await update.message.reply_text(
        "ROCKET NFT PARSER (TonAPI финал)\n\n"
        "/parser — 10 новых юзов с NFT\n"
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
    await update.message.reply_text("Ищу 10 новых юзов с NFT через TonAPI...")
    res = await ubot.parse_and_verify(limit=10)
    if not res:
        await update.message.reply_text(
            "Не удалось найти новых. Попробуй /reset или позже."
        )
        return
    lines = [f"Найдено новых: {len(res)}"]
    for i, u in enumerate(res, 1):
        mark = " 🇷🇺" if u.get("is_ru") else ""
        price = f" — {u['price']:.1f} TON" if u.get("price") else ""
        lines.append(f"{i}. @{u['username']}{price}{mark}")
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
        price_s = f" — {price:.1f} TON" if price else ""
        lines.append(f"• @{uname}{price_s}{mark}")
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
    log.info("ROCKET NFT PARSER (TonAPI финал) запущен")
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
