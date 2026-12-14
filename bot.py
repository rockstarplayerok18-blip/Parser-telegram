import asyncio
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

from config import BOT_TOKEN, ADMIN_IDS
from collector import Collector

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# сюда положим collector при старте
collector: Collector | None = None

# временное состояние
login_phone: str | None = None

def is_admin(uid: int) -> bool:
    return not ADMIN_IDS or uid in ADMIN_IDS

@dp.message(Command("login"))
async def cmd_login(message: Message):
    global login_phone
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Формат: /login +79991234567")
        return
    phone = parts[1].strip()
    login_phone = phone
    try:
        res = await collector.login_send_code(phone)
        if res == "already":
            await message.answer("✅ Уже авторизован, парсер работает.")
        else:
            await message.answer("📩 Код отправлен в Telegram. Введи: /code 12345")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

@dp.message(Command("code"))
async def cmd_code(message: Message):
    if not is_admin(message.from_user.id):
        return
    if not login_phone:
        await message.answer("Сначала /login +номер")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Формат: /code 12345")
        return
    code = parts[1].strip()
    try:
        res = await collector.login_code(login_phone, code)
        if res == "ok":
            await message.answer("✅ Вход выполнен, парсер запущен.")
        elif res == "need_password":
            await message.answer("🔐 Включена 2FA. Введи: /password твой_пароль")
        elif res == "bad_code":
            await message.answer("❌ Неверный код. Попробуй ещё раз: /code 12345")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

@dp.message(Command("password"))
async def cmd_password(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Формат: /password твой_пароль")
        return
    password = parts[1].strip()
    try:
        res = await collector.login_password(password)
        if res == "ok":
            await message.answer("✅ 2FA пройдена, парсер запущен.")
        elif res == "bad_password":
            await message.answer("❌ Неверный пароль. Попробуй ещё раз: /password ...")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

@dp.message(Command("status"))
async def cmd_status(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(f"Авторизован: {collector.logged_in}")

def setup_bot(c: Collector):
    global collector
    collector = c
    return dp
