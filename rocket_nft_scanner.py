import os
import asyncio
import logging
from typing import Optional

import aiosqlite
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)
from telethon import TelegramClient, events
from telethon.tl.functions.users import GetFullUserRequest
from telethon.tl.types import User
from telethon.errors import FloodWaitError

# ---------- КОНФИГ ----------
BOT_TOKEN   = os.getenv("BOT_TOKEN")
OWNER_ID    = int(os.getenv("OWNER_ID", "0"))
API_ID      = int(os.getenv("API_ID", "0"))
API_HASH    = os.getenv("API_HASH", "")
SESSION     = os.getenv("SESSION_NAME", "rocket_scanner")

MAX_PRICE_TON = 30.0          # ищем NFT дешевле этой цены
SCANNING      = False
SCAN_MODE     = "both"        # cheap / rare / both
MIN_DISCOUNT  = 20            # % скидки (для фильтра, если понадобится)
DB_PATH       = "scanner.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("ROCKET")


# ---------- БАЗА ----------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS found_nfts (
            nft_id     TEXT PRIMARY KEY,
            name       TEXT,
            price      REAL,
            currency   TEXT,
            market     TEXT,
            link       TEXT
        )""")
        await db.execute("""
        CREATE TABLE IF NOT EXISTS owners (
            user_id     INTEGER PRIMARY KEY,
            username    TEXT,
            first_name  TEXT,
            nft_name    TEXT,
            price_ton   REAL,
            nft_link    TEXT,
            contacted   INTEGER DEFAULT 0,
            ts          DATETIME DEFAULT CURRENT_TIMESTAMP
        )""")
        await db.commit()


async def save_nft(nft: dict) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT INTO found_nfts VALUES (?,?,?,?,?,?)",
                (nft["id"], nft["name"], nft["price"],
                 nft["currency"], nft["market"], nft["link"]),
            )
            await db.commit()
            return True
        except aiosqlite.IntegrityError:
            return False


async def save_owner(user: User, nft_name: str, price: float, link: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO owners (user_id, username, first_name, nft_name, price_ton, nft_link)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                nft_name=excluded.nft_name,
                price_ton=excluded.price_ton,
                nft_link=excluded.nft_link
        """, (
            user.id,
            user.username or "",
            (user.first_name or "").replace("\n", " "),
            nft_name, price, link,
        ))
        await db.commit()


# ---------- TELETHON USERBOT ----------
class ScannerUserbot:
    """Смотрит Telegram-профили через MTProto (api_id/api_hash).
    Ищет в профиле пользователя NFT ценой < MAX_PRICE_TON и сохраняет владельца."""

    def __init__(self, bot_app: Application):
        self.bot_app = bot_app
        self.client: Optional[TelegramClient] = None

    async def start(self):
        self.client = TelegramClient(SESSION, API_ID, API_HASH)
        await self.client.start()
        me = await self.client.get_me()
        log.info("Userbot запущен как %s (id=%s)", me.username, me.id)

        # Ловим сообщения, в которых есть ссылки на NFT (t.me/nft/..., fragment, getgems)
        @self.client.on(events.NewMessage(incoming=True))
        async def on_msg(event):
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

    async def scan_user(self, user: User, chat=None) -> list:
        """Смотрим профиль: bio + username + (опционально) аватар/описание.
        Возвращаем список найденных дешёвых NFT."""
        found = []
        try:
            full = await self.client(GetFullUserRequest(user.id))
            about = (full.full_user.about or "")
        except FloodWaitError as e:
            log.warning("FloodWait %s сек", e.seconds)
            await asyncio.sleep(e.seconds)
            return found
        except Exception as e:
            log.debug("full user error %s: %s", user.id, e)
            about = ""

        blob = f"{user.username or ''} {user.first_name or ''} {about}".lower()

        # Простая эвристика: ищем упоминания NFT + цену в TON
        # (в проде распарси по ссылке t.me/nft/... -> Fragment API)
        nfts = self._extract_nfts(blob)
        for nft in nfts:
            if nft["price"] <= MAX_PRICE_TON:
                found.append(nft)
                await save_nft(nft)
                await save_owner(user, nft["name"], nft["price"], nft["link"])

        # Уведомим владельца бота
        if found and chat is not None:
            lines = [f"👤 @{user.username or user.id} — {len(found)} дешёвых NFT:"]
            for n in found:
                lines.append(f"• {n['name']} — {n['price']} TON — {n['link']}")
            await chat.send_message("\n".join(lines))

        return found

    @staticmethod
    def _extract_nfts(blob: str) -> list:
        """Заглушка-парсер. Замени на реальный разбор ссылок t.me/nft/<slug>
        и запрос к Fragment/GetGems API за ценой (но БЕЗ маркет-скринеров —
        только прямые запросы к публичным страницам NFT)."""
        import re
        res = []
        for m in re.finditer(r"t\.me/nft/([\w\-]+)", blob):
            slug = m.group(1)
            res.append({
                "id": slug,
                "name": slug,
                "price": 10.0,               # ← подставь реальную цену
                "currency": "TON",
                "market": "telegram",
                "link": f"https://t.me/nft/{slug}",
            })
        return res

    async def send_pm(self, user_id: int, text: str) -> bool:
        """Написать пользователю в ЛС от userbot-аккаунта."""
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


# ---------- ХЕЛПЕРЫ БОТА ----------
def authorized(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


# ---------- ХЕНДЛЕРЫ БОТА ----------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    await update.message.reply_text(
        "🚀 ROCKET NFT SCANNER (TG MTProto)\n\n"
        "/scan — вкл. мониторинг\n"
        "/stop — выкл.\n"
        "/cheap /rare /both — режим\n"
        "/status — состояние\n"
        "/discount N — порог скидки\n"
        "/owners — список владельцев дешёвых NFT\n"
        "/pm <user_id|@username> <текст> — написать в ЛС\n"
        "/scanuser <@username|id> — просканировать один профиль"
    )


async def cmd_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = True
    await update.message.reply_text("🔎 Мониторинг включён (сканирую TG-профили).")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global SCANNING
    if not authorized(update):
        return
    SCANNING = False
    await update.message.reply_text("⏹ Мониторинг остановлен.")


async def _set_mode(update, mode):
    global SCAN_MODE, SCANNING
    if not authorized(update):
        return
    SCAN_MODE = mode
    SCANNING = True
    await update.message.reply_text(f"✅ Режим: {mode}. Мониторинг вкл.")


async def cmd_cheap(u, c): await _set_mode(u, "cheap")
async def cmd_rare(u, c):  await _set_mode(u, "rare")
async def cmd_both(u, c):  await _set_mode(u, "both")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        nft_cnt = (await (await db.execute("SELECT COUNT(*) FROM found_nfts")).fetchone())[0]
        own_cnt = (await (await db.execute("SELECT COUNT(*) FROM owners")).fetchone())[0]
    await update.message.reply_text(
        "🚀 ROCKET NFT SCANNER\n\n"
        f"Мониторинг: {'🟢 Вкл' if SCANNING else '🔴 Выкл'}\n"
        f"Режим: {SCAN_MODE}\n"
        f"Порог скидки: {MIN_DISCOUNT}%\n"
        f"Макс. цена NFT: {MAX_PRICE_TON} TON\n"
        f"NFT в базе: {nft_cnt}\n"
        f"Владельцев найдено: {own_cnt}"
    )


async def cmd_discount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global MIN_DISCOUNT
    if not authorized(update):
        return
    if not context.args:
        return await update.message.reply_text(f"Текущий порог: {MIN_DISCOUNT}%")
    try:
        v = int(context.args[0])
        if not 1 <= v <= 90:
            raise ValueError
        MIN_DISCOUNT = v
        await update.message.reply_text(f"✅ Порог: {v}%")
    except ValueError:
        await update.message.reply_text("Число от 1 до 90.")


async def cmd_owners(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await (await db.execute(
            "SELECT user_id, username, nft_name, price_ton, nft_link "
            "FROM owners ORDER BY price_ton ASC LIMIT 50"
        )).fetchall()
    if not rows:
        return await update.message.reply_text("Владельцев пока нет.")
    lines = ["💎 Владельцы дешёвых NFT (до 30 TON):"]
    for uid, uname, nft, price, link in rows:
        who = f"@{uname}" if uname else str(uid)
        lines.append(f"• {who} — {nft} — {price} TON\n  {link}\n  /pm {uid} <текст>")
    await update.message.reply_text("\n".join(lines))


async def cmd_pm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if len(context.args) < 2:
        return await update.message.reply_text("Формат: /pm <user_id|@username> <текст>")
    target, text = context.args[0], " ".join(context.args[1:])

    ubot: ScannerUserbot = context.application.bot_data.get("userbot")
    if not ubot or not ubot.client:
        return await update.message.reply_text("Userbot не запущен.")

    try:
        if target.startswith("@"):
            entity = await ubot.client.get_entity(target)
        else:
            entity = await ubot.client.get_entity(int(target))
    except Exception as e:
        return await update.message.reply_text(f"Не нашёл пользователя: {e}")

    ok = await ubot.send_pm(entity.id, text)
    if ok:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE owners SET contacted=1 WHERE user_id=?", (entity.id,))
            await db.commit()
        await update.message.reply_text(f"✅ Отправлено @{entity.username or entity.id}")
    else:
        await update.message.reply_text("❌ Не удалось отправить (флуд/приватность).")


async def cmd_scanuser(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return
    if not context.args:
        return await update.message.reply_text("Формат: /scanuser @username|id")
    target = context.args[0]
    ubot: ScannerUserbot = context.application.bot_data.get("userbot")
    if not ubot or not ubot.client:
        return await update.message.reply_text("Userbot не запущен.")

    try:
        entity = (await ubot.client.get_entity(target)) if target.startswith("@") \
                 else (await ubot.client.get_entity(int(target)))
    except Exception as e:
        return await update.message.reply_text(f"Ошибка: {e}")

    if not isinstance(entity, User):
        return await update.message.reply_text("Это не пользователь.")

    found = await ubot.scan_user(entity, chat=update.message)
    if not found:
        await update.message.reply_text("Дешёвых NFT в профиле не найдено.")
    else:
        await update.message.reply_text(f"✅ Найдено: {len(found)}")


# ---------- ЗАПУСК ----------
async def main():
    if not BOT_TOKEN:  raise RuntimeError("BOT_TOKEN не задан")
    if OWNER_ID == 0:  raise RuntimeError("OWNER_ID не задан")
    if not API_ID or not API_HASH:
        raise RuntimeError("API_ID / API_HASH не заданы")

    await init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    # Userbot
    ubot = ScannerUserbot(app)
    await ubot.start()
    app.bot_data["userbot"] = ubot

    # Хендлеры
    app.add_handler(CommandHandler("start",    cmd_start))
    app.add_handler(CommandHandler("scan",     cmd_scan))
    app.add_handler(CommandHandler("stop",     cmd_stop))
    app.add_handler(CommandHandler("cheap",    cmd_cheap))
    app.add_handler(CommandHandler("rare",     cmd_rare))
    app.add_handler(CommandHandler("both",     cmd_both))
    app.add_handler(CommandHandler("status",   cmd_status))
    app.add_handler(CommandHandler("discount", cmd_discount))
    app.add_handler(CommandHandler("owners",   cmd_owners))
    app.add_handler(CommandHandler("pm",       cmd_pm))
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
