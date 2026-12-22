"""Pure rules for the CONCEDE Mailing gradual delivery queue."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

MEXICO = ZoneInfo("America/Mexico_City")


def within_send_window(now=None):
    now = now or datetime.now(MEXICO)
    local = now.astimezone(MEXICO)
    return local.weekday() < 5 and time(9, 0) <= local.time() <= time(18, 0)


def remaining_daily_quota(cap, accepted_24h):
    return max(0, int(cap) - int(accepted_24h))


def personalize(text, name="", company=""):
    if not name or not company:
        return None
    return str(text).replace("{{nombre}}", str(name)).replace("{{empresa}}", str(company))
