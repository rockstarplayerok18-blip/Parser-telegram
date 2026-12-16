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
FRAGMENT_SOURCES = [
    f"{FRAGMENT_BASE}/gifts?sort=price_asc&filter=listed",
    f"{FRAGMENT_BASE}/usernames?sort=price_asc&filter=listed",
    f"{FRAGMENT_BASE}/numbers?sort=price_asc&filter=listed",
]
SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL", "300"))
OWNERS_PER_PAGE = 10
VERIFY_LIMIT = int(os.getenv("VERIFY_LIMIT", "50"))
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
            "CREATE TABLE IF NOT EXISTS found_nfts ("
            "nft_id TEXT PRIMARY KEY, name TEXT, price REAL, "
            "currency TEXT, market TEXT, link TEXT)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS owners ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER, username TEXT, first_name TEXT, "
            "nft_name TEXT, price_ton REAL, nft_link TEXT, "
            "contacted INTEGER DEFAULT 0, "
            "verified INTEGER DEFAULT 0, "
            "has_gifts INTEGER DEFAULT 0, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_owners_nft_user "
            "ON owners (nft_link, username)"
        )
        # миграция старых таблиц (добавим колонки, если нет)
        for col, ddl in (
            ("verified", "ALTER TABLE owners ADD COLUMN verified INTEGER DEFAULT 0"),
            ("has_gifts", "ALTER TABLE owners ADD COLUMN has_gifts INTEGER DEFAULT 0"),
        ):
            try:
                await db.execute(ddl)
            except Exception:
                pass
        await db.commit()


async def save_nft(nft):
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT OR IGNORE INTO found_nfts VALUES (?,?,?,?,?,?)",
                (
                    nft["id"],
                    nft["name"],
                    nft["price"],
                    nft["currency"],
                    nft["market"],
                    nft["link"],
                ),
            )
            await db.commit()
            return True
        except Exception as e:
            log.warning("save_nft error: %s", e)
            return False


async def save_owner(username, nft_name, price, link, user_id=None):
    username = (username or "").strip()
    link = (link or "").strip()
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            row = await db.execute(
                "SELECT id FROM owners WHERE nft_link=? AND username=?",
                (link, username),
            )
            existing = await row.fetchone()
            if existing:
                await db.execute(
                    "UPDATE owners SET price_ton=?, nft_name=? WHERE id=?",
                    (price, nft_name, existing[0]),
                )
            else:
                await db.execute(
                    "INSERT INTO owners (user_id, username, first_name, nft_name, "
                    "price_ton, nft_link) VALUES (?,?,?,?,?,?)",
                    (user_id or 0, username, "", nft_name, price, link),
                )
            await db.commit()
        except Exception as e:
            log.warning("save_owner error: %s", e)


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


def _extract_prices(html: str):
    prices = []
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*TON", html, re.I):
        try:
            prices.append(float(m.group(1).replace(",", ".")))
        except ValueError:
            pass
    return prices


async def scan_fragment_once():
    total = 0
    for url in FRAGMENT_SOURCES:
        try:
            html = await asyncio.to_thread(_http_get, url)
        except Exception as e:
            log.warning("Fragment fetch %s: %s", url, e)
            continue

        prices = _extract_prices(html)
        usernames = _extract_usernames_from_html(html)
        log.info(
            "Fragment %s -> цен:%d юзов:%d",
            url,
            len(prices),
            len(usernames),
        )

        min_price = min(prices) if prices else 0.0
        if min_price and min_price > MAX_PRICE_TON:
            await asyncio.sleep(1.0)
            continue

        for uname in usernames:
            link = f"{FRAGMENT_BASE}/username/{uname}"
            await save_owner(uname, uname, min_price or 0.0, link)
            total += 1

        await asyncio.sleep(1.0)

    return total


async def fragment_loop():
    while True:
        if SCANNING:
            try:
                n = await scan_fragment_once()
                log.info("Fragment: сохранено юзов за проход: %d", n)
            except Exception as e:
                log.warning("fragment_loop: %s", e)
        await asyncio.sleep(SCAN_INTERVAL)


class ScannerUserbot:
    def __init__(self, bot_app):
        self.bot_app = bot_app
        self.client = None

    async def start(self):
        if not SESSION_B64:
            raise RuntimeError(
                "SESSION_B64 не задан. Сгенерируй StringSession и положи в переменную."
            )
        session = StringSession(SESSION_B64)
        self.client = TelegramClient(session, API_ID, API_HASH)
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("Сессия не авторизована. Сгенерируй StringSession заново.")
        me = await self.client.get_me()
        log.info("Userbot запущен как %s (id=%s)", me.username, me.id)

        @self.client.on(events.NewMessage(incoming=True))
        async def on_msg(event):
            global SCANNING
            if not SCANNING:
                return
            text = (event.raw_text or "").lower()
            if any(k in text for k in ("nft", "fragment", "getgems", "ton")):
                try:
                    sender = await event.get_sender()
                    if isinstance(sender, User):
                        await self.scan_user(sender)
                except Exception as e:
                    log.warning("scan_msg error: %s", e)

    async def scan_user(self, user, chat=None):
        found = []
        try:
            full = await self.client(GetFullUserRequest(user.id))
            about = full.full_user.about or ""
        except FloodWaitError as e:
            log.warning("FloodWait %s сек", e.seconds)
            await asyncio.sleep(e.seconds)
            return found
        except Exception as e:
            log.debug("full user error %s: %s", user.id, e)
            about = ""
        blob = f"{user.username or ''} {user.first_name or ''} {about}".lower()
        nfts = self._extract_nfts(blob)
        for nft in nfts:
            if nft["price"] <= MAX_PRICE_TON:
                found.append(nft)
                await save_nft(nft)
                await save_owner(
                    user.username or "",
                    nft["name"],
                    nft["price"],
                    nft["link"],
                    user.id,
                )
        if found and chat is not None:
            lines = [
                f"Пользователь @{user.username or user.id} — {len(found)} дешёвых NFT:"
            ]
            for n in found:
                lines.append(f"• {n['name']} — {n['price']} TON — {n['link']}")
            await chat.reply_text("\n".join(lines))
        return found

    @staticmethod
    def _extract_nfts(blob):
        res = []
        for m in re.finditer(r"t\.me/nft/([\w\-]+)", blob):
            slug = m.group(1)
            res.append(
                {
                    "id": slug,
                    "name": slug,
                    "price": 10.0,
                    "currency": "TON",
                    "market": "telegram",
                    "link": f"https://t.me/nft/{slug}",
                }
            )
        return res

    async def send_pm(self, user_id, text):
        try:
            await self.client.send_message(user_id, text)
            return True
        except FloodWaitError as e:
            log.warning("FloodWait при ЛС: %s", e.seconds)
            await asyncio.sleep(e.seconds)
            return False
        except Exception as e:
            log.warning("send_pm %s: %s", user_id, e)
            return False

    async def verify_username(self, username: str):
        """Проверяет, существует ли @username в Telegram и есть ли у него подарки."""
        if not username:
            return None
        try:
            entity = await self.client.get_entity("@" + username.lstrip("@"))
        except Exception as e:
            log.debug("verify %s: %s", username, e)
            return None
        if not isinstance(entity, User):
            return None

        has_gifts = 0
        try:
            full = await self.client(GetFullUserRequest(entity.id))
            # В разных версиях Telethon поле может называться по-разному
            for attr in ("saved_gifts", "gifts_count", "gifts"):
                val = getattr(full.full_user, attr, None)
                if val:
                    if isinstance(val, (list, tuple)):
                        has_gifts = len(val)
                    elif isinstance(val, int):
                        has_gifts = val
                    if has_gifts:
                        break
        except FloodWaitError as e:
            await asyncio.sleep(e.seconds)
        except Exception as e:
            log.debug("verify full %s: %s", username, e)

        return {
            "id": entity.id,
            "username": entity.username or username,
            "first_name": entity.first_name or "",
            "has_gifts": has_gifts,
        }


def authorized(update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def cmd_start(update, context):
    if not authorized(update):
        return
    await update.message.reply_text(
        "ROCKET NFT SCANNER (Fragment юзы + проверка TG)\n\n"
        "/scan — вкл. мониторинг\n"
        "/stop — выкл.\n"
        "/cheap /rare /both — режим\n"
        "/status — состояние\n"
        "/discount N — порог скидки\n"
        "/owners — проверенные юзы (есть в TG)\n"
        "/owners N — пропустить N юзов\n"
        "/ownersall — все юзы (без проверки)\n"
        "/verify — проверить N юзов через userbot\n"
        "/pm <id|@username> <текст> — написать в ЛС\n"
        "/scanuser <@username|id> — просканировать профиль\n"
        "/fragment — разовый проход по Fragment"
    )


async def cmd_scan(update, context):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = True
    await update.message.reply_text("Мониторинг включён (Fragment).")


async def cmd_stop(update, context):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = False
    await update.message.reply_text("Мониторинг остановлен.")


async def _set_mode(update, mode):
    global SCAN_MODE, SCANNING
    if not authorized(update):
        return
    SCAN_MODE = mode
    SCANNING = True
    await update.message.reply_text(f"Режим: {mode}. Мониторинг вкл.")


async def cmd_cheap(u, c):
    await _set_mode(u, "cheap")


async def cmd_rare(u, c):
    await _set_mode(u, "rare")


async def cmd_both(u, c):
    await _set_mode(u, "both")


async def cmd_status(update, context):
    if not authorized(update):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        row1 = await db.execute("SELECT COUNT(*) FROM found_nfts")
        nft_cnt = (await row1.fetchone())[0]
        row2 = await db.execute("SELECT COUNT(*) FROM owners")
        own_cnt = (await row2.fetchone())[0]
        row3 = await db.execute(
            "SELECT COUNT(*) FROM owners WHERE verified=1"
        )
        ver_cnt = (await row3.fetchone())[0]
    await update.message.reply_text(
        f"ROCKET NFT SCANNER\n\n"
        f"Мониторинг: {'Вкл' if SCANNING else 'Выкл'}\n"
        f"Режим: {SCAN_MODE}\n"
        f"Порог скидки: {MIN_DISCOUNT}%\n"
        f"Макс. цена NFT: {MAX_PRICE_TON} TON\n"
        f"NFT в базе: {nft_cnt}\n"
        f"Юзов в базе: {own_cnt}\n"
        f"Проверено в TG: {ver_cnt}"
    )


async def cmd_discount(update, context):
    global MIN_DISCOUNT
    if not authorized(update):
        return
    if not context.args:
        await update.message.reply_text(f"Текущий порог: {MIN_DISCOUNT}%")
        return
    try:
        v = int(context.args[0])
        if not 1 <= v <= 90:
            raise ValueError
        MIN_DISCOUNT = v
        await update.message.reply_text(f"Порог: {v}%")
    except ValueError:
        await update.message.reply_text("Число от 1 до 90.")


async def _send_owners(update, only_verified: bool, offset: int):
    async with aiosqlite.connect(DB_PATH) as db:
        if only_verified:
            query = (
                "SELECT username, nft_name, price_ton, nft_link, has_gifts "
                "FROM owners WHERE verified=1 ORDER BY has_gifts DESC, price_ton ASC "
                "LIMIT ? OFFSET ?"
            )
        else:
            query = (
                "SELECT username, nft_name, price_ton, nft_link, has_gifts "
                "FROM owners ORDER BY price_ton ASC LIMIT ? OFFSET ?"
            )
        row = await db.execute(query, (OWNERS_PER_PAGE, offset))
        rows = await row.fetchall()
    if not rows:
        await update.message.reply_text("Владельцев пока нет.")
        return
    lines = [f"Юзы {offset + 1}–{offset + len(rows)}:"]
    for uname, nft, price, link, has_gifts in rows:
        who = f"@{uname}" if uname else "?"
        gift_mark = f" 🎁{has_gifts}" if has_gifts else ""
        lines.append(
            f"• {who}{gift_mark} — {nft} — {price} TON\n  {link}\n  /pm {who} <текст>"
        )
    lines.append(f"\nСледующие: /owners {offset + OWNERS_PER_PAGE}")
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
    await _send_owners(update, True, offset)


async def cmd_ownersall(update, context):
    if not authorized(update):
        return
    offset = 0
    if context.args:
        try:
            offset = max(0, int(context.args[0]))
        except ValueError:
            offset = 0
    await _send_owners(update, False, offset)


async def cmd_verify(update, context):
    if not authorized(update):
        return
    ubot = context.application.bot_data.get("userbot")
    if not ubot or not ubot.client:
        await update.message.reply_text("Userbot не запущен.")
        return
    limit = VERIFY_LIMIT
    if context.args:
        try:
            limit = max(1, min(200, int(context.args[0])))
        except ValueError:
            pass
    await update.message.reply_text(f"Проверяю до {limit} юзов через Telegram...")
    async with aiosqlite.connect(DB_PATH) as db:
        row = await db.execute(
            "SELECT id, username FROM owners WHERE verified=0 AND username<>'' "
            "ORDER BY id ASC LIMIT ?",
            (limit,),
        )
        rows = await row.fetchall()

    checked = 0
    alive = 0
    with_gifts = 0
    for rid, uname in rows:
        info = await ubot.verify_username(uname)
        checked += 1
        if info:
            alive += 1
            if info["has_gifts"]:
                with_gifts += 1
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE owners SET verified=1, has_gifts=?, user_id=?, "
                    "first_name=? WHERE id=?",
                    (info["has_gifts"], info["id"], info["first_name"], rid),
                )
                await db.commit()
        else:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE owners SET verified=-1 WHERE id=?", (rid,)
                )
                await db.commit()
        await asyncio.sleep(0.7)

    await update.message.reply_text(
        f"Проверено: {checked}\nЕсть в TG: {alive}\nС подарками: {with_gifts}\n\n"
        f"Смотри /owners"
    )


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
    ok = await ubot.send_pm(entity.id, text)
    if ok:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE owners SET contacted=1 WHERE user_id=?", (entity.id,)
            )
            await db.commit()
        await update.message.reply_text(f"Отправлено @{entity.username or entity.id}")
    else:
        await update.message.reply_text("Не удалось отправить.")


async def cmd_scanuser(update, context):
    if not authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Формат: /scanuser @username|id")
        return
    target = context.args[0]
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
        await update.message.reply_text(f"Ошибка: {e}")
        return
    if not isinstance(entity, User):
        await update.message.reply_text("Это не пользователь.")
        return
    found = await ubot.scan_user(entity, chat=update.message)
    if not found:
        await update.message.reply_text("Дешёвых NFT в профиле не найдено.")
    else:
        await update.message.reply_text(f"Найдено: {len(found)}")


async def cmd_fragment(update, context):
    if not authorized(update):
        return
    await update.message.reply_text("Запускаю разовый проход по Fragment...")
    n = await scan_fragment_once()
    await update.message.reply_text(f"Готово. Юзов сохранено: {n}")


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
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("cheap", cmd_cheap))
    app.add_handler(CommandHandler("rare", cmd_rare))
    app.add_handler(CommandHandler("both", cmd_both))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("discount", cmd_discount))
    app.add_handler(CommandHandler("owners", cmd_owners))
    app.add_handler(CommandHandler("ownersall", cmd_ownersall))
    app.add_handler(CommandHandler("verify", cmd_verify))
    app.add_handler(CommandHandler("pm", cmd_pm))
    app.add_handler(CommandHandler("scanuser", cmd_scanuser))
    app.add_handler(CommandHandler("fragment", cmd_fragment))
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    asyncio.create_task(fragment_loop())
    log.info("ROCKET NFT SCANNER (Fragment юзы + проверка TG) запущен")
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
