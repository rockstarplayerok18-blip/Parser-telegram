from telethon import TelegramClient
import os

API_ID = int(os.getenv("API_ID"))
API_HASH = os.getenv("API_HASH")

client = TelegramClient("rocket_scanner", API_ID, API_HASH)
client.start()   # попросит номер, код, 2FA
print("Сессия создана: rocket_scanner.session")
