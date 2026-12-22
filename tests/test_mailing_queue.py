from datetime import datetime
from zoneinfo import ZoneInfo

from mailing_queue import within_send_window, remaining_daily_quota, personalize


def test_remaining_daily_quota_never_negative():
    assert remaining_daily_quota(50, 12) == 38
    assert remaining_daily_quota(50, 55) == 0


def test_personalize_replaces_contact_fields():
    assert personalize("Hola {{nombre}} de {{empresa}}", "Ana", "Acme") == "Hola Ana de Acme"
    assert personalize("Hola", "", "Acme") == "Hola"
    assert personalize("Hola {{nombre}}", "", "Acme") is None
    assert personalize("Hola {{nombre}}", "Equipo", "") == "Hola Equipo"


def test_send_window_is_weekdays_mexico_city():
    zone = ZoneInfo("America/Mexico_City")
    assert within_send_window(datetime(2026, 12, 22, 10, 0, tzinfo=zone))
    assert not within_send_window(datetime(2026, 12, 26, 10, 0, tzinfo=zone))
    assert not within_send_window(datetime(2026, 12, 22, 19, 0, tzinfo=zone))
