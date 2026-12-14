import os
import aiosqlite
from config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS gifts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT,
    user_id INTEGER,
    gift_name TEXT,
    model TEXT,
    background TEXT,
    pattern TEXT,
    event_type TEXT,
    price REAL,
    source TEXT,
    source_type TEXT,
    msg_id INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_event_time ON gifts(event_type, created_at);
CREATE INDEX IF NOT EXISTS idx_username ON gifts(username);
CREATE INDEX IF NOT EXISTS idx_source_type ON gifts(source_type);
"""

async def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = await aiosqlite.connect(DB_PATH)
    await db.executescript(SCHEMA)
    await db.commit()
    return db

async def save_gift(db, rec):
    await db.execute(
        """INSERT OR IGNORE INTO gifts
        (username,user_id,gift_name,model,background,pattern,
         event_type,price,source,source_type,msg_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (rec["username"], rec["user_id"], rec["gift_name"], rec["model"],
         rec["background"], rec["pattern"], rec["event_type"], rec["price"],
         rec["source"], rec["source_type"], rec["msg_id"]),
    )
    await db.commit()
