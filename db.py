import os
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

SESSION_STRING = os.getenv("SESSION_STRING", "")
if SESSION_STRING:
    SESSION = StringSession(SESSION_STRING)
else:
    SESSION = os.getenv("SESSION", "/app/tracker")

DB_PATH = os.getenv("DB_PATH", "/app/gifts.db")

SOURCES_RAW = os.getenv("SOURCES", "mrkt=;tounel=;other=")

def _parse_sources(raw: str):
    out = {}
    for part in raw.split(";"):
        if not part.strip():
            continue
        name, _, chans = part.partition("=")
        out[name.strip()] = [c.strip() for c in chans.split(",") if c.strip()]
    return out

SOURCES = _parse_sources(SOURCES_RAW)

CHEAP_THRESHOLD = float(os.getenv("CHEAP_THRESHOLD", "5.0"))
RECENT_MINUTES = int(os.getenv("RECENT_MINUTES", "60"))
BACKFILL_LIMIT = int(os.getenv("BACKFILL_LIMIT", "200"))
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "5"))
