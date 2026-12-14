from datetime import datetime, timedelta

async def recent_upgrades(db, minutes=60):
    since = (datetime.utcnow() - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    cur = await db.execute(
        """SELECT username, gift_name, model, background, pattern, source_type, created_at
           FROM gifts
           WHERE event_type='upgrade' AND created_at >= ?
           ORDER BY created_at DESC""",
        (since,),
    )
    return await cur.fetchall()

async def cheap_gifts(db, max_price=5.0, limit=100):
    cur = await db.execute(
        """SELECT username, gift_name, price, source_type, created_at
           FROM gifts
           WHERE event_type='cheap' AND (price IS NULL OR price <= ?)
           ORDER BY created_at DESC LIMIT ?""",
        (max_price, limit),
    )
    return await cur.fetchall()

async def by_source(db, source_type, limit=50):
    cur = await db.execute(
        """SELECT username, gift_name, event_type, price, created_at
           FROM gifts WHERE source_type=? ORDER BY created_at DESC LIMIT ?""",
        (source_type, limit),
    )
    return await cur.fetchall()
