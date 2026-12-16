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
AUTO_VERIFY_LIMIT = int(os.getenv("AUTO_VERIFY_LIMIT", "100"))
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
            "is_ru INTEGER DEFAULT 0, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_owners_nft_user "
            "ON owners (nft_link, username)"
        )
        for ddl in (
            "ALTER TABLE owners ADD COLUMN verified INTEGER DEFAULT 0",
            "ALTER TABLE owners ADD COLUMN has_gifts INTEGER DEFAULT 0",
            "ALTER TABLE owners ADD COLUMN is_ru INTEGER DEFAULT 0",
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


def _is_ru_text(text: str) -> bool:
    if not text:
        return False
    cyr = len(re.findall(r"[А-Яа-яЁё]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    return cyr >= 2 and cyr >= lat


async def verify_usernames(ubot, limit: int):
    """Проверяет до limit юзов через userbot. Возвращает (checked, alive, gifts, ru)."""
    async with aiosqlite.connect(DB_PATH) as db:
        row = await db.execute(
            "SELECT id, username FROM owners "
            "WHERE verified=0 AND username<>'' ORDER BY id ASC LIMIT ?",
            (limit,),
        )
        rows = await row.fetchall()

    checked = alive = gifts = ru_cnt = 0
    for rid, uname in rows:
        checked += 1
        info = await ubot.verify_username(uname)
        if not info:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute(
                    "UPDATE owners SET verified=-1 WHERE id=?", (rid,)
                )
                await db.commit()
            await asyncio.sleep(0.8)
            continue

        alive += 1
        is_ru = 0
        if _is_ru_text(info.get("first_name") or "") or _is_ru_text(
            info.get("last_name") or ""
        ) or _is_ru_text(info.get("about") or ""):
            is_ru = 1
        elif (info.get("lang") or "").lower().startswith("ru"):
            is_ru = 1

        if info.get("has_gifts"):
            gifts += 1
        if is_ru:
            ru_cnt += 1

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE owners SET verified=1, has_gifts=?, user_id=?, "
                "first_name=?, is_ru=? WHERE id=?",
                (
                    info.get("has_gifts") or 0,
                    info.get("id") or 0,
                    (info.get("first_name") or "")[:64],
                    is_ru,
                    rid,
                ),
            )
            await db.commit()
        await asyncio.sleep(0.8)
    return checked, alive, gifts, ru_cnt


async def fragment_loop():
    while True:
        if SCANNING:
            try:
                n = await scan_fragment_once()
                log.info("Fragment: сохранено юзов за проход: %d", n)
                ubot = None
                # авто-проверка, если userbot доступен (передаётся через глобал)
                ubot = GLOBAL_UBOT.get("ubot")
                if ubot and ubot.client:
                    c, a, g, r = await verify_usernames(ubot, AUTO_VERIFY_LIMIT)
                    log.info(
                        "Авто-проверка: checked=%d alive=%d gifts=%d ru=%d",
                        c, a, g, r,
                    )
            except Exception as e:
                log.warning("fragment_loop: %s", e)
        await asyncio.sleep(SCAN_INTERVAL)


GLOBAL_UBOT = {}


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
        first_name = entity.first_name or ""
        last_name = entity.last_name or ""
        about = ""
        lang = getattr(entity, "lang_code", "") or ""
        try:
            full = await self.client(GetFullUserRequest(entity.id))
            about = full.full_user.about or ""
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
            "first_name": first_name,
            "last_name": last_name,
            "about": about,
            "lang": lang,
            "has_gifts": has_gifts,
        }


def authorized(update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def cmd_start(update, context):
    if not authorized(update):
        return
    await update.message.reply_text(
        "ROCKET NFT SCANNER (Fragment + TG + RU + подарки)\n\n"
        "/scan — вкл. мониторинг (сбор + автопроверка)\n"
        "/stop — выкл.\n"
        "/cheap /rare /both — режим\n"
        "/status — состояние\n"
        "/discount N — порог скидки\n"
        "/owners — только с подарками (и RU)\n"
        "/owners N — пропустить N юзов\n"
        "/ownersall — все проверенные\n"
        "/verify N — проверить N юзов вручную\n"
        "/pm <id|@username> <текст> — написать в ЛС\n"
        "/scanuser <@username|id> — просканировать профиль\n"
        "/fragment — разовый проход + автопроверка"
    )


async def cmd_scan(update, context):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = True
    await update.message.reply_text(
        "Мониторинг включён (Fragment + авто-проверка TG)."
    )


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
        row3 = await db.execute("SELECT COUNT(*) FROM owners WHERE verified=1")
        ver_cnt = (await row3.fetchone())[0]
        row4 = await db.execute(
            "SELECT COUNT(*) FROM owners WHERE verified=1 AND has_gifts>0"
        )
        gift_cnt = (await row4.fetchone())[0]
        row5 = await db.execute(
            "SELECT COUNT(*) FROM owners WHERE verified=1 AND has_gifts>0 AND is_ru=1"
        )
        ru_gift = (await row5.fetchone())[0]
    await update.message.reply_text(
        f"ROCKET NFT SCANNER\n\n"
        f"Мониторинг: {'Вкл' if SCANNING else 'Выкл'}\n"
        f"Режим: {SCAN_MODE}\n"
        f"Порог скидки: {MIN_DISCOUNT}%\n"
        f"Макс. цена NFT: {MAX_PRICE_TON} TON\n"
        f"NFT в базе: {nft_cnt}\n"
        f"Юзов в базе: {own_cnt}\n"
        f"Проверено в TG: {ver_cnt}\n"
        f"С подарками: {gift_cnt}\n"
        f"RU + подарки: {ru_gift}"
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


async def _send_owners(update, mode: str, offset: int):
    async with aiosqlite.connect(DB_PATH) as db:
        if mode == "gifts":
            query = (
                "SELECT username, nft_name, price_ton, nft_link, has_gifts, is_ru "
                "FROM owners WHERE verified=1 AND has_gifts>0 "
                "ORDER BY is_ru DESC, has_gifts DESC, price_ton ASC "
                "LIMIT ? OFFSET ?"
            )
        elif mode == "gifts_ru":
            query = (
                "SELECT username, nft_name, price_ton, nft_link, has_gifts, is_ru "
                "FROM owners WHERE verified=1 AND has_gifts>0 AND is_ru=1 "
                "ORDER BY has_gifts DESC, price_ton ASC LIMIT ? OFFSET ?"
            )
        else:
            query = (
                "SELECT username, nft_name, price_ton, nft_link, has_gifts, is_ru "
                "FROM owners WHERE verified=1 ORDER BY has_gifts DESC, price_ton ASC "
                "LIMIT ? OFFSET ?"
            )
        row = await db.execute(query, (OWNERS_PER_PAGE, offset))
        rows = await row.fetchall()
    if not rows:
        await update.message.reply_text("Владельцев пока нет.")
        return
    lines = [f"Юзы {offset + 1}–{offset + len(rows)}:"]
    for uname, nft, price, link, has_gifts, is_ru in rows:
        who = f"@{uname}" if uname else "?"
        marks = f" 🎁{has_gifts}" if has_gifts else ""
        if is_ru:
            marks += " 🇷🇺"
        lines.append(
            f"• {who}{marks} — {nft} — {price} TON\n  {link}\n  /pm {who} <текст>"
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
    await _send_owners(update, "gifts", offset)


async def cmd_owners_ru(update, context):
    if not authorized(update):
        return
    offset = 0
    if context.args:
        try:
            offset = max(0, int(context.args[0]))
        except ValueError:
            offset = 0
    await _send_owners(update, "gifts_ru", offset)


async def cmd_ownersall(update, context):
    if not authorized(update):
        return
    offset = 0
    if context.args:
        try:
            offset = max(0, int(context.args[0]))
        except ValueError:
            offset = 0
    await _send_owners(update, "all", offset)


async def cmd_verify(update, context):
    if not authorized(update):
        return
    ubot = context.application.bot_data.get("userbot")
    if not ubot or not ubot.client:
        await update.message.reply_text("Userbot не запущен.")
        return
    limit = AUTO_VERIFY_LIMIT
    if context.args:
        try:
            limit = max(1, min(300, int(context.args[0])))
        except ValueError:
            pass
    await update.message.reply_text(f"Проверяю до {limit} юзов через Telegram...")
    c, a, g, r = await verify_usernames(ubot, limit)
    await update.message.reply_text(
        f"Проверено: {c}\nЕсть в TG: {a}\nС подарками: {g}\nRU: {r}\n\n"
        f"Смотри /owners (только с подарками)"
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
    ubot = context.application.bot_data.get("userbot")
    await update.message.reply_text(
        "Запускаю проход по Fragment и авто-проверку в Telegram..."
    )
    n = await scan_fragment_once()
    c = a = g = r = 0
    if ubot and ubot.client:
        c, a, g, r = await verify_usernames(ubot, AUTO_VERIFY_LIMIT)
    await update.message.reply_text(
        f"Fragment: юзов {n}\n"
        f"Проверено в TG: {c}\n"
        f"Есть в TG: {a}\n"
        f"С подарками: {g}\n"
        f"RU: {r}\n\n"
        f"Смотри /owners"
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
    GLOBAL_UBOT["ubot"] = ubot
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
    app.add_handler(CommandHandler("ownersru", cmd_owners_ru))
    app.add_handler(CommandHandler("ownersall", cmd_ownersall))
    app.add_handler(CommandHandler("verify", cmd_verify))
    app.add_handler(CommandHandler("pm", cmd_pm))
    app.add_handler(CommandHandler("scanuser", cmd_scanuser))
    app.add_handler(CommandHandler("fragment", cmd_fragment))
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    asyncio.create_task(fragment_loop())
    log.info("ROCKET NFT SCANNER (Fragment + TG + RU + подарки) запущен")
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
