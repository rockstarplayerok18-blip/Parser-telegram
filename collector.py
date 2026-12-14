import asyncio
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError, SessionPasswordNeededError

from config import (
    API_ID, API_HASH, SESSION, SOURCES,
    BACKFILL_LIMIT, MAX_CONCURRENT, CHEAP_THRESHOLD,
)
from db import save_gift
from parser import parse_message

class Collector:
    def __init__(self, db):
        self.db = db
        self.client = TelegramClient(SESSION, API_ID, API_HASH)
        self.sem = asyncio.Semaphore(MAX_CONCURRENT)

    async def login_if_needed(self):
        await self.client.connect()
        if await self.client.is_user_authorized():
            print("[*] Уже авторизован, сессия загружена.")
            return

        # Вход по номеру
        phone = input("Введите номер телефона (например, +79991234567): ").strip()
        await self.client.send_code_request(phone)
        try:
            code = input("Введите код из Telegram: ").strip()
            await self.client.sign_in(phone, code)
        except SessionPasswordNeededError:
            # Если включена 2FA
            password = input("Введите пароль 2FA: ").strip()
            await self.client.sign_in(password=password)
        print("[*] Авторизация успешна, сессия сохранена.")

    async def process(self, event, source_type):
        async with self.sem:
            try:
                text = event.message.message or ""
                sender = await event.get_sender()
                sender_username = getattr(sender, "username", None)
                source = event.chat.username if event.chat else str(event.chat_id)
                rec = parse_message(
                    text, source, source_type, event.id,
                    sender_username, CHEAP_THRESHOLD,
                )
                if rec["username"] or rec["gift_name"]:
                    await save_gift(self.db, rec)
                    print(f"[+] {source_type} | {rec['event_type']} | @{rec['username']} | {rec['gift_name']}")
            except FloodWaitError as e:
                print(f"[!] FloodWait {e.seconds}s")
                await asyncio.sleep(e.seconds)
            except Exception as e:
                print("[!] handler error:", e)

    async def backfill(self, channel, source_type):
        try:
            async for msg in self.client.iter_messages(channel, limit=BACKFILL_LIMIT):
                sender_username = None
                if msg.sender:
                    sender_username = getattr(msg.sender, "username", None)
                rec = parse_message(
                    msg.message or "", channel, source_type, msg.id,
                    sender_username, CHEAP_THRESHOLD,
                )
                if rec["username"] or rec["gift_name"]:
                    await save_gift(self.db, rec)
        except FloodWaitError as e:
            print(f"[!] backfill FloodWait {e.seconds}s")
            await asyncio.sleep(e.seconds)
        except Exception as e:
            print(f"[!] backfill error {channel}: {e}")

    async def run(self):
        await self.login_if_needed()

        for stype, chans in SOURCES.items():
            for ch in chans:
                async def handler(event, _st=stype):
                    await self.process(event, _st)
                self.client.add_event_handler(handler, events.NewMessage(chats=ch))

        for stype, chans in SOURCES.items():
            for ch in chans:
                print(f"[*] backfill {stype}:{ch}")
                await self.backfill(ch, stype)

        print("[*] live listening...")
        await self.client.run_until_disconnected()
