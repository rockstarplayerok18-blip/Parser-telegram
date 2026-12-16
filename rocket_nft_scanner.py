import os
import asyncio
import logging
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
SCANNING = False
SCAN_MODE = "both"
MIN_DISCOUNT = 20
DB_PATH = os.getenv("DB_PATH", "/app/data/scanner.db")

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
            "user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, "
            "nft_name TEXT, price_ton REAL, nft_link TEXT, "
            "contacted INTEGER DEFAULT 0, ts DATETIME DEFAULT CURRENT_TIMESTAMP)"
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


async def save_owner(user, nft_name, price, link):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO owners (user_id, username, first_name, nft_name, "
            "price_ton, nft_link) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "nft_name=excluded.nft_name, price_ton=excluded.price_ton, "
            "nft_link=excluded.nft_link",
            (
                user.id,
                user.username or "",
                (user.first_name or "").replace("\n", " "),
                nft_name,
                price,
                link,
            ),
        )
        await db.commit()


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
            raise RuntimeError(
                "Сессия не авторизована. Сгенерируй StringSession заново."
            )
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
                await save_owner(user, nft["name"], nft["price"], nft["link"])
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
        import re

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
        "ROCKET NFT SCANNER (TG MTProto)\n\n"
        "/scan — вкл. мониторинг\n"
        "/stop — выкл.\n"
        "/cheap /rare /both — режим\n"
        "/status — состояние\n"
        "/discount N — порог скидки\n"
        "/owners — список владельцев\n"
        "/pm <id|@username> <текст> — написать в ЛС\n"
        "/scanuser <@username|id> — просканировать профиль"
    )


async def cmd_scan(update, context):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = True
    await update.message.reply_text("Мониторинг включён (сканирую TG-профили).")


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
            "SELECT user_id, username, nft_name, price_ton, nft_link "
            "FROM owners ORDER BY price_ton ASC LIMIT 50"
        )
        rows = await row.fetchall()
    if not rows:
        await update.message.reply_text("Владельцев пока нет.")
        return
    lines = ["Владельцы дешёвых NFT (до 30 TON):"]
    for uid, uname, nft, price, link in rows:
        who = f"@{uname}" if uname else str(uid)
        lines.append(
            f"• {who} — {nft} — {price} TON\n  {link}\n  /pm {uid} <текст>"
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
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    log.info("ROCKET NFT SCANNER (bot+userbot) запущен")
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
