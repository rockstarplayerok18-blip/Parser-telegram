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
            "user_id INTEGER, username TEXT, first_name TEXT, "
            "nft_name TEXT, price_ton REAL, nft_link TEXT, "
            "contacted INTEGER DEFAULT 0, "
            "ts DATETIME DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (nft_link, username))"
        )
        await db.commit()


async def save_nft(nft):
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT INTO found_nfts VALUES (?,?,?,?,?,?)",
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
        except aiosqlite.IntegrityError:
            return False


async def save_owner(username, nft_name, price, link, user_id=None):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO owners (user_id, username, first_name, nft_name, "
            "price_ton, nft_link) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(nft_link, username) DO UPDATE SET "
            "price_ton=excluded.price_ton",
            (
                user_id or 0,
                username or "",
                "",
                nft_name,
                price,
                link,
            ),
        )
        await db.commit()


def _http_get(url: str, timeout: int = 25) -> str:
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


def _extract_json_blocks(html: str):
    blocks = []
    for m in re.finditer(
        r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    ):
        blocks.append(m.group(1))
    m = re.search(
        r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        html,
        re.S | re.I,
    )
    if m:
        blocks.append(m.group(1))
    for m in re.finditer(
        r'window\.__[A-Z_]+__\s*=\s*(\{.*?\});',
        html,
        re.S,
    ):
        blocks.append(m.group(1))
    return blocks


def _walk_json_for_items(obj, out):
    if isinstance(obj, dict):
        has_price = any(
            k in obj and obj[k] not in (None, "", 0, "0")
            for k in ("price", "salePrice", "amount", "buyPrice")
        )
        has_name = any(
            k in obj and obj[k]
            for k in ("name", "title", "slug", "number", "username")
        )
        if has_price and has_name:
            out.append(obj)
        for v in obj.values():
            _walk_json_for_items(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_json_for_items(v, out)


def _parse_fragment_html(html: str):
    items = []
    raw_candidates = []
    for block in _extract_json_blocks(html):
        try:
            data = json.loads(block)
        except Exception:
            continue
        _walk_json_for_items(data, raw_candidates)

    for it in raw_candidates:
        price = None
        for k in ("price", "salePrice", "amount", "buyPrice"):
            if it.get(k) is not None:
                try:
                    price = float(it[k])
                    break
                except Exception:
                    pass
        if price is None:
            continue

        name = (
            it.get("name")
            or it.get("title")
            or it.get("slug")
            or it.get("username")
            or it.get("number")
        )
        if not name:
            continue
        name = str(name)

        link = it.get("url") or it.get("link")
        if not link:
            slug = it.get("slug") or name
            low = (str(it.get("type") or "") + " " + name).lower()
            if "username" in low or (name.isalnum() and not name.isdigit()):
                link = f"{FRAGMENT_BASE}/username/{slug}"
            elif name.isdigit():
                link = f"{FRAGMENT_BASE}/number/{slug}"
            else:
                link = f"{FRAGMENT_BASE}/gift/{slug}"

        owner = None
        for k in ("owner", "ownerUsername", "username", "seller", "sellerUsername"):
            v = it.get(k)
            if isinstance(v, str) and v:
                owner = v.lstrip("@")
                break
        if not owner and isinstance(it.get("owner"), dict):
            o = it["owner"]
            owner = o.get("username") or o.get("name")
        uid = it.get("ownerId") or it.get("owner_id")
        if isinstance(uid, dict):
            uid = uid.get("id")

        items.append(
            {
                "id": str(it.get("id") or name),
                "name": name,
                "price": price,
                "currency": "TON",
                "market": "fragment",
                "link": link,
                "owner": owner,
                "owner_id": int(uid) if uid and str(uid).isdigit() else None,
            }
        )

    seen = set()
    uniq = []
    for it in items:
        key = (it["link"], it["name"], it["price"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    return uniq


async def scan_fragment_once():
    total = 0
    for url in FRAGMENT_SOURCES:
        try:
            html = await asyncio.to_thread(_http_get, url)
        except Exception as e:
            log.warning("Fragment fetch %s: %s", url, e)
            continue
        items = _parse_fragment_html(html)
        log.info("Fragment %s -> %d лотов", url, len(items))
        for it in items:
            if it["price"] > MAX_PRICE_TON:
                continue
            await save_nft(it)
            if it["owner"]:
                await save_owner(
                    it["owner"],
                    it["name"],
                    it["price"],
                    it["link"],
                    it["owner_id"],
                )
                total += 1
        await asyncio.sleep(1.5)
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


def authorized(update):
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def cmd_start(update, context):
    if not authorized(update):
        return
    await update.message.reply_text(
        "ROCKET NFT SCANNER (Fragment)\n\n"
        "/scan — вкл. мониторинг Fragment\n"
        "/stop — выкл.\n"
        "/cheap /rare /both — режим\n"
        "/status — состояние\n"
        "/discount N — порог скидки\n"
        "/owners — владельцы NFT ≤ 30 TON\n"
        "/pm <id|@username> <текст> — написать в ЛС\n"
        "/scanuser <@username|id> — просканировать профиль\n"
        "/fragment — разовый проход по Fragment"
    )


async def cmd_scan(update, context):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = True
    await update.message.reply_text(
        "Мониторинг включён (Fragment, цены ≤ 30 TON)."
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
    await update.message.reply_text(
        f"ROCKET NFT SCANNER\n\n"
        f"Мониторинг: {'Вкл' if SCANNING else 'Выкл'}\n"
        f"Режим: {SCAN_MODE}\n"
        f"Порог скидки: {MIN_DISCOUNT}%\n"
        f"Макс. цена NFT: {MAX_PRICE_TON} TON\n"
        f"NFT в базе: {nft_cnt}\n"
        f"Владельцев найдено: {own_cnt}"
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


async def cmd_owners(update, context):
    if not authorized(update):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        row = await db.execute(
            "SELECT username, nft_name, price_ton, nft_link "
            "FROM owners WHERE price_ton <= ? ORDER BY price_ton ASC LIMIT 50",
            (MAX_PRICE_TON,),
        )
        rows = await row.fetchall()
    if not rows:
        await update.message.reply_text("Владельцев пока нет.")
        return
    lines = [f"Владельцы NFT ≤ {MAX_PRICE_TON} TON:"]
    for uname, nft, price, link in rows:
        who = f"@{uname}" if uname else "?"
        lines.append(
            f"• {who} — {nft} — {price} TON\n  {link}\n  /pm {who} <текст>"
        )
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
    app.add_handler(CommandHandler("pm", cmd_pm))
    app.add_handler(CommandHandler("scanuser", cmd_scanuser))
    app.add_handler(CommandHandler("fragment", cmd_fragment))
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    asyncio.create_task(fragment_loop())
    log.info("ROCKET NFT SCANNER (Fragment) запущен")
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
