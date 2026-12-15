
import os
import sqlite3
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))

MIN_DISCOUNT = 20
SCAN_MODE = "both"
SCANNING = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

db = sqlite3.connect("scanner.db", check_same_thread=False)

db.execute("""
CREATE TABLE IF NOT EXISTS found_nfts (
    nft_id TEXT PRIMARY KEY,
    name TEXT,
    price REAL,
    currency TEXT,
    market TEXT,
    link TEXT
)
""")
db.commit()


def authorized(update):
    return (
        update.effective_user
        and update.effective_user.id == OWNER_ID
    )


def save_nft(nft):
    try:
        db.execute(
            """
            INSERT INTO found_nfts
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                nft["id"],
                nft["name"],
                nft["price"],
                nft["currency"],
                nft["market"],
                nft["link"]
            )
        )
        db.commit()
        return True
    except sqlite3.IntegrityError:
        return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return

    await update.message.reply_text(
        "🚀 ROCKET NFT SCANNER\n\n"
        "/scan — начать мониторинг\n"
        "/stop — остановить\n"
        "/cheap — дешёвые NFT\n"
        "/rare — редкие NFT\n"
        "/both — все находки\n"
        "/status — состояние\n"
        "/discount 20 — порог скидки"
    )


async def scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global SCANNING

    if not authorized(update):
        return

    SCANNING = True

    await update.message.reply_text(
        "🔎 Мониторинг включён.\n"
        "Ожидаю данные от подключённых источников."
    )


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global SCANNING

    if not authorized(update):
        return

    SCANNING = False

    await update.message.reply_text(
        "⏹ Мониторинг остановлен."
    )


async def set_mode(update, mode):
    global SCAN_MODE, SCANNING

    if not authorized(update):
        return

    SCAN_MODE = mode
    SCANNING = True

    await update.message.reply_text(
        f"✅ Режим изменён: {mode}\n"
        "Мониторинг включён."
    )


async def cheap(update, context):
    await set_mode(update, "cheap")


async def rare(update, context):
    await set_mode(update, "rare")


async def both(update, context):
    await set_mode(update, "both")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return

    count = db.execute(
        "SELECT COUNT(*) FROM found_nfts"
    ).fetchone()[0]

    await update.message.reply_text(
        "🚀 ROCKET NFT SCANNER\n\n"
        f"Мониторинг: {'🟢 Включён' if SCANNING else '🔴 Выключен'}\n"
        f"Режим: {SCAN_MODE}\n"
        f"Порог скидки: {MIN_DISCOUNT}%\n"
        f"Найдено NFT: {count}"
    )


async def discount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global MIN_DISCOUNT

    if not authorized(update):
        return

    if not context.args:
        await update.message.reply_text(
            f"Текущий порог: {MIN_DISCOUNT}%"
        )
        return

    try:
        value = int(context.args[0])

        if not 1 <= value <= 90:
            raise ValueError

        MIN_DISCOUNT = value

        await update.message.reply_text(
            f"✅ Порог установлен: {value}%"
        )

    except ValueError:
        await update.message.reply_text(
            "Используй число от 1 до 90."
        )


async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not authorized(update):
        return

    await update.message.reply_text(
        "⚙️ НАСТРОЙКИ\n\n"
        f"Режим: {SCAN_MODE}\n"
        f"Скидка: {MIN_DISCOUNT}%\n"
        "База данных: SQLite\n"
        "Источники: требуют подключения API"
    )


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан")

    if OWNER_ID == 0:
        raise RuntimeError("OWNER_ID не задан")

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("scan", scan))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("cheap", cheap))
    app.add_handler(CommandHandler("rare", rare))
    app.add_handler(CommandHandler("both", both))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("discount", discount))
    app.add_handler(CommandHandler("settings", settings))

    logging.info("ROCKET NFT SCANNER started")

    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    try:
        import asyncio
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
