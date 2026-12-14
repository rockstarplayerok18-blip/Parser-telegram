import asyncio
from config import RECENT_MINUTES, CHEAP_THRESHOLD
from db import init_db
from collector import Collector
from detector import recent_upgrades, cheap_gifts, by_source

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
    asyncio.create_task(collector.run())
    await asyncio.sleep(15)
    await report(db)

if __name__ == "__main__":
    asyncio.run(main())
