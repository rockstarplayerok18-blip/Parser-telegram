import os

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ.get("SESSION", "tracker")

# Каналы через запятую: mrkt=chan1,chan2;tounel=chan3;other=chan4
SOURCES_RAW = os.environ.get("SOURCES", "mrkt=;tounel=;other=")

def _parse_sources(raw: str):
    out = {}
    for part in raw.split(";"):
        if not part.strip():
            continue
        name, _, chans = part.partition("=")
        out[name.strip()] = [c.strip() for c in chans.split(",") if c.strip()]
    return out

SOURCES = _parse_sources(SOURCES_RAW)

CHEAP_THRESHOLD = float(os.environ.get("CHEAP_THRESHOLD", "5.0"))
RECENT_MINUTES = int(os.environ.get("RECENT_MINUTES", "60"))
BACKFILL_LIMIT = int(os.environ.get("BACKFILL_LIMIT", "200"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "5"))
