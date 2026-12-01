import asyncio
import logging
from aiogram import Bot, Dispatcher
from telethon import TelegramClient, events
from telethon.tl.types import MessageActionStarGiftUnique

# --- НАСТРОЙКИ ---
BOT_TOKEN = 'ВАШ_ТОКЕН_БОТА_ОТ_BOTFATHER'
API_ID = 1234567  # Ваш api_id с my.telegram.org
API_HASH = 'ваш_api_hash_с_my.telegram.org'
ADMIN_ID = 123456789  # Ваш личный Telegram ID, куда бот будет присылать юзы

# --- ИНИЦИАЛИЗАЦИЯ ---
logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Создаем клиент Юзербота (сессия сохранится в файл gift_session.session)
tg_client = TelegramClient('gift_session', API_ID, API_HASH)

# --- ЛОГИКА ЮЗЕРБОТА (Слушаем улучшения) ---
@tg_client.on(events.Raw)
async def handle_gift_upgrade(update):
    # Проверяем, что это сообщение с действием подарка
    if not hasattr(update, 'message') or not update.message:
        return
    
    action = update.message.action
    if not isinstance(action, MessageActionStarGiftUnique):
        return
    
    # Нас интересуют только улучшения (upgrade)
    if not getattr(action, 'upgrade', False):
        return

    upgrader_id = None
    if action.from_id and hasattr(action.from_id, 'user_id'):
        upgrader_id = action.from_id.user_id
    
    if not upgrader_id:
        return

    try:
        # Получаем юзернейм
        user = await tg_client.get_entity(upgrader_id)
        username = user.username or f"{user.first_name or ''} {user.last_name or ''}".strip()
        
        # Формируем сообщение
        gift_title = action.gift.title if hasattr(action.gift, 'title') else "Неизвестный подарок"
        text = (
            f"🔥 **Новое улучшение!**\n\n"
            f"🎁 Подарок: {gift_title}\n"
            f"👤 Пользователь: @{username}\n"
            f"🆔 ID: `{upgrader_id}`"
        )
        
        # Отправляем вам в личку через Бота
        await bot.send_message(ADMIN_ID, text, parse_mode="Markdown")
        
    except Exception as e:
        logging.error(f"Ошибка при получении данных: {e}")

# --- ЛОГИКА ВАШЕГО БОТА (aiogram) ---
@dp.message()
async def echo(message):
    await message.answer("Я работаю! Жду улучшений...")

# --- ЗАПУСК ВСЕГО ВМЕСТЕ ---
async def main():
    # 1. Запускаем Юзербота (при первом запуске попросит номер и код в консоли)
    await tg_client.start()
    logging.info("Юзербот успешно запущен и слушает улучшения.")
    
    # 2. Запускаем Бота
    logging.info("Бот запущен.")
    
    # Запускаем оба процесса параллельно
    await asyncio.gather(
        dp.start_polling(bot),
        tg_client.run_until_disconnected()
    )

if __name__ == '__main__':
    asyncio.run(main())
