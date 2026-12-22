import pytest
from mailing_store import (
    ensure_schema, set_sender_settings, get_sender_settings, enqueue_campaign,
    list_deliveries, next_pending_delivery, finish_delivery, count_sender_accepted_24h,
    add_suppression, is_suppressed, mark_interrupted_deliveries_for_review, defer_delivery,
)


def test_queue_is_workspace_and_sender_scoped_and_requires_legal_footer(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    draft = {"id":"c1","name":"Campaña","subject":"Hola","body":"Hola {{nombre}} de {{empresa}}","recipients":["a@example.com"]}
    contacts = [{"correo":"a@example.com","contacto":"Ana","empresa":"Acme"}]
    with pytest.raises(ValueError, match="pie legal"):
        enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,contacts,db_path=db)
    set_sender_settings("consede","comercial2@consedesoluciones.com",50,15,False,"Razón social · domicilio · BAJA",True,db_path=db)
    assert get_sender_settings("consede","comercial2@consedesoluciones.com",db_path=db)["legal_approved"]
    assert enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,contacts,db_path=db) == 1
    assert list_deliveries("otro-workspace",db_path=db) == []
    item = next_pending_delivery("consede","comercial2@consedesoluciones.com",db_path=db)
    assert item["email"] == "a@example.com"
    assert "Ana" in item["body"] and "Acme" in item["body"] and "BAJA" in item["body"]
    finish_delivery("consede",item["delivery_id"],"ACEPTADO",202,db_path=db)
    assert count_sender_accepted_24h("consede","comercial2@consedesoluciones.com",db_path=db) == 1


def test_suppression_is_workspace_scoped(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    add_suppression("consede","stop@example.com","BAJA_SOLICITADA","manual",db_path=db)
    assert is_suppressed("consede","stop@example.com",db_path=db)
    assert not is_suppressed("other","stop@example.com",db_path=db)



def test_interrupted_inflight_delivery_moves_to_review_and_is_not_requeued(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede","comercial2@consedesoluciones.com",50,15,False,"legal",True,db_path=db)
    draft = {"id":"c2","subject":"S","body":"B","recipients":["a@example.com"]}
    enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,[{"correo":"a@example.com"}],db_path=db)
    item = next_pending_delivery("consede","comercial2@consedesoluciones.com",db_path=db)
    assert mark_interrupted_deliveries_for_review("consede","comercial2@consedesoluciones.com",db_path=db) == 1
    assert list_deliveries("consede",db_path=db)[0]["status"] == "REVISAR"
    assert next_pending_delivery("consede","comercial2@consedesoluciones.com",db_path=db) is None



def test_http_429_defer_returns_delivery_to_pending_with_retry_after(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede","comercial2@consedesoluciones.com",50,15,False,"legal",True,db_path=db)
    draft = {"id":"c3","subject":"S","body":"B","recipients":["a@example.com"]}
    enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,[{"correo":"a@example.com","contacto":"Ana","empresa":"Acme"}],db_path=db)
    item = next_pending_delivery("consede","comercial2@consedesoluciones.com",db_path=db)
    defer_delivery("consede",item["delivery_id"],"Retry-After: 120",db_path=db)
    row = list_deliveries("consede",db_path=db)[0]
    assert row["status"] == "PENDIENTE"
    assert row["error_detail"] == "Retry-After: 120"
