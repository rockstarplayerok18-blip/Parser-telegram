import asyncio
from config import RECENT_MINUTES, CHEAP_THRESHOLD, BOT_TOKEN
from db import init_db
from collector import Collector
from detector import recent_upgrades, cheap_gifts, by_source
from bot import setup_bot, bot

async def report(db):
    print("\n=== RECENT UPGRADES ===")
    for r in await recent_upgrades(db, RECENT_MINUTES):
        print(r)
    print("\n=== CHEAP ===")
    for r in await cheap_gifts(db, CHEAP_THRESHOLD):
        print(r)
    for st in ("mrkt", "tounel", "other"):
        print(f"\n=== {st.upper()} ===")
        for r in await by_source(db, st, 20):
            print(r)

async def main():
    db = await init_db()
    collector = Collector(db)
    await collector.connect_if_possible()

    dp = setup_bot(collector)
    asyncio.create_task(dp.start_polling(bot))

    await asyncio.sleep(15)
    await report(db)

    # держим процесс живым
    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
