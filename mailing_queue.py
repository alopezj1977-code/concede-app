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
    """Replace only the variables used by the template; unused fields are optional."""
    body = str(text)
    if "{{nombre}}" in body:
        value = str(name or "").strip()
        if not value:
            return None
        body = body.replace("{{nombre}}", value)
    if "{{empresa}}" in body:
        value = str(company or "").strip()
        if not value:
            return None
        body = body.replace("{{empresa}}", value)
    return body
