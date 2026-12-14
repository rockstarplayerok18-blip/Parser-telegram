import re

RE_USER = re.compile(r"@([A-Za-z0-9_]{4,32})")
RE_GIFT = re.compile(r"(?:Подарок от|Gift from)\s+(.+)")
RE_MODEL = re.compile(r"Модель[:\s]+(.+)")
RE_BG = re.compile(r"Фон[:\s]+(.+)")
RE_PATTERN = re.compile(r"Узор[:\s]+(.+)")
RE_PRICE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:TON|TONS|⭐|Stars)", re.I)

UPGRADE_WORDS = ("улучш", "upgrade", "апгрейд", "ап")

def parse_message(text: str, source: str, source_type: str,
                  msg_id: int, sender_username=None,
                  cheap_threshold: float = 5.0):
    username = (RE_USER.search(text) or [None, None])[1] or sender_username
    gift = (RE_GIFT.search(text) or [None, None])[1]
    model = (RE_MODEL.search(text) or [None, None])[1]
    bg = (RE_BG.search(text) or [None, None])[1]
    pattern = (RE_PATTERN.search(text) or [None, None])[1]
    price_m = RE_PRICE.search(text)
    price = float(price_m.group(1).replace(",", ".")) if price_m else None

    low = text.lower()
    if any(w in low for w in UPGRADE_WORDS):
        event_type = "upgrade"
    elif price is not None and price <= cheap_threshold:
        event_type = "cheap"
    else:
        event_type = "gift"

    return {
        "username": username,
        "user_id": None,
        "gift_name": gift,
        "model": model,
        "background": bg,
        "pattern": pattern,
        "event_type": event_type,
        "price": price,
        "source": source,
        "source_type": source_type,
        "msg_id": msg_id,
    }
