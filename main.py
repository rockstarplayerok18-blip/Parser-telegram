import os
import re
import asyncio
import logging
import sqlite3

import requests
from bs4 import BeautifulSoup

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand

# --- НАСТРОЙКИ ---
API_TOKEN = os.getenv("API_TOKEN")

if not API_TOKEN:
    raise SystemExit(
        "❌ API_TOKEN не задан! Добавь переменную API_TOKEN в Railway → Variables."
    )

CHANNELS_LIST = os.getenv(
    "CHANNELS_LIST",
    "nft_gifts,gift_exchange,nft_trading,star_gram,gift_bot"
).split(",")
CHANNELS_LIST = [ch.strip().lstrip("@") for ch in CHANNELS_LIST if ch.strip()]

UPGRADE_KEYWORDS = ["улучшил", "улучшение", "апгрейд", "upgrade", "upgraded", "повысил"]
GIFT_KEYWORDS = ["подарок", "подарки", "gift", "gifts", "nft", "unique", "collectible"]

USERNAME_RE = re.compile(r"@[A-Za-z0-9_]{4,32}")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0 Safari/537.36"
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- БАЗА ДАННЫХ ---
DB_FILE = "seen_messages.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS seen (
            msg_id TEXT PRIMARY KEY
        )
    """)
    conn.commit()
    conn.close()

def is_seen(msg_id: str) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM seen WHERE msg_id = ?", (msg_id,))
    result = cursor.fetchone()
    conn.close()
    return result is not None

def mark_seen(msg_id: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO seen (msg_id) VALUES (?)", (msg_id,))
    conn.commit()
    conn.close()

# --- ИНИЦИАЛИЗАЦИЯ БОТА ---
bot = Bot(token=API_TOKEN)
dp = Dispatcher()

# --- КОМАНДЫ ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Я бот для отслеживания улучшений подарков и NFT в Telegram.\n\n"
        "Команды:\n"
        "/start — запуск\n"
        "/help — помощь\n"
        "/channels — список каналов\n"
        "/parser — получить до 10 юзернеймов, недавно улучшивших подарки"
    )

@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(
        "Команды:\n"
        "/start — запуск\n"
        "/help — помощь\n"
        "/channels — список каналов\n"
        "/parser — получить до 10 юзернеймов, недавно улучшивших подарки"
    )

@dp.message(Command("channels"))
async def cmd_channels(message: types.Message):
    if not CHANNELS_LIST:
        await message.answer("Список каналов пуст.")
        return
    text = "📡 Отслеживаемые каналы:\n" + "\n".join(f"• @{ch}" for ch in CHANNELS_LIST)
    await message.answer(text)

# --- ПАРСИНГ ---
def fetch_channel_page(channel: str) -> str | None:
    url = f"https://t.me/s/{channel}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        return resp.text
    except requests.RequestException as e:
        logger.warning("Не удалось получить %s: %s", url, e)
        return None

def parse_messages(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    messages = []
    for block in soup.select("div.tgme_widget_message"):
        text_el = block.select_one("div.tgme_widget_message_text")
        if not text_el:
            continue
        data_post = block.get("data-post", "")
        text = text_el.get_text(" ", strip=True)
        messages.append({"id": data_post, "text": text})
    return messages

def is_relevant(text: str) -> bool:
    lower = text.lower()
    has_upgrade = any(k in lower for k in UPGRADE_KEYWORDS)
    has_gift = any(k in lower for k in GIFT_KEYWORDS)
    return has_upgrade and has_gift

def extract_usernames(text: str) -> list[str]:
    return USERNAME_RE.findall(text)

# --- СБОР 10 ЮЗЕРНЕЙМОВ ---
async def get_recent_usernames(limit: int = 10) -> list[str]:
    """Собирает до `limit` уникальных юзернеймов из свежих постов с апгрейдами."""
    usernames = set()
    
    for channel in CHANNELS_LIST:
        if len(usernames) >= limit:
            break
            
        html = await asyncio.to_thread(fetch_channel_page, channel)
        if not html:
            continue
            
        messages = parse_messages(html)
        # Идем по сообщениям (от новых к старым)
        for msg in reversed(messages):
            if len(usernames) >= limit:
                break
                
            if not is_relevant(msg["text"]):
                continue
                
            found = extract_usernames(msg["text"])
            for u in found:
                usernames.add(u)
                if len(usernames) >= limit:
                    break
                    
    return list(usernames)

@dp.message(Command("parser"))
async def cmd_parser(message: types.Message):
    # Отправляем сообщение о начале поиска, чтобы пользователь не думал, что бот завис
    status_msg = await message.answer("⏳ Ищу юзернеймы недавних улучшений, подожди немного...")
    
    try:
        found_users = await get_recent_usernames(limit=10)
        
        if not found_users:
            await status_msg.edit_text(
                "😔 Не удалось найти ни одного юзернейма в свежих постах.\n"
                "Возможно, в каналах давно не было апгрейдов или люди не пишут теги."
            )
            return
            
        text = "👤 **Недавно улучшили подарки:**\n\n"
        for i, user in enumerate(found_users, 1):
            text += f"{i}. {user}\n"
            
        text += f"\n_Найдено: {len(found_users)} из 10 возможных._"
        
        await status_msg.edit_text(text, parse_mode="Markdown")
        
    except Exception as e:
        logger.error("Ошибка в команде /parser: %s", e)
        await status_msg.edit_text("❌ Произошла ошибка при поиске. Попробуй позже.")

# --- МОНИТОРИНГ ---
async def monitor_channels():
    notify_chat_id = os.getenv("NOTIFY_CHAT_ID")
    if not notify_chat_id:
        logger.warning("⚠️ NOTIFY_CHAT_ID не задан — уведомления отправляться не будут.")
    else:
        try:
            notify_chat_id = int(notify_chat_id)
        except ValueError:
            logger.error("❌ NOTIFY_CHAT_ID должен быть числом. Уведомления отключены.")
            notify_chat_id = None

    init_db()
    logger.info("Запущен мониторинг каналов...")

    while True:
        for channel in CHANNELS_LIST:
            html = await asyncio.to_thread(fetch_channel_page, channel)
            if not html:
                continue

            messages = parse_messages(html)
            for msg in messages:
                msg_id = msg["id"]
                if not msg_id or is_seen(msg_id):
                    continue

                if not is_relevant(msg["text"]):
                    continue

                mark_seen(msg_id)
                logger.info("Найдено: %s", msg_id)

                usernames = extract_usernames(msg["text"])
                usernames_str = ""
                if usernames:
                    unique_users = list(set(usernames))
                    usernames_str = "\n\n👤 **Кто улучшил:** " + ", ".join(unique_users)
                else:
                    usernames_str = "\n\n👤 *Пользователь не указан явно (нет тега)*"

                if notify_chat_id:
                    try:
                        await bot.send_message(
                            notify_chat_id,
                            f"🔔 Новое улучшение в @{channel}\n\n{msg['text'][:3000]}{usernames_str}",
                            parse_mode="Markdown"
                        )
                    except Exception as e:
                        logger.error("Ошибка отправки: %s", e)

        await asyncio.sleep(120)

# --- ЗАПУСК ---
async def set_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="Запуск"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="channels", description="Список каналов"),
        BotCommand(command="parser", description="10 юзернеймов с улучшениями"),
    ])

async def main():
    await set_commands()
    logger.info("Бот запущен. Каналы: %s", ", ".join(CHANNELS_LIST))
    asyncio.create_task(monitor_channels())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
