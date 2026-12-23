import sqlite3
import pytest
from mailing_store import (
    ensure_schema, set_sender_settings, get_sender_settings, enqueue_campaign,
    list_deliveries, next_pending_delivery, finish_delivery, count_sender_accepted_24h,
    add_suppression, is_suppressed, mark_interrupted_deliveries_for_review, defer_delivery, set_internal_test_allowlist, get_internal_test_allowlist,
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
    draft = {"id":"c2","subject":"S","body":"Hola {{nombre}} {{empresa}}","recipients":["a@example.com"]}
    enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,[{"correo":"a@example.com","contacto":"Ana","empresa":"Acme"}],db_path=db)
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



def test_internal_test_mode_only_queues_allowlisted_addresses_and_uses_test_footer(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede","comercial2@consedesoluciones.com",50,15,False,"",False,db_path=db)
    set_internal_test_allowlist("consede","comercial2@consedesoluciones.com",["cesar@internal.example"],db_path=db)
    assert get_internal_test_allowlist("consede","comercial2@consedesoluciones.com",db_path=db) == ["cesar@internal.example"]
    draft = {"id":"internal-1","subject":"S","body":"Hola {{nombre}} {{empresa}}","recipients":["cesar@internal.example"],"alternates":{}}
    inserted = enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,[{"correo":"cesar@internal.example","contacto":"César","empresa":"CONCEDE"}],internal_test=True,db_path=db)
    assert inserted == 1
    item = next_pending_delivery("consede","comercial2@consedesoluciones.com",db_path=db)
    assert "[PRUEBA INTERNA CONCEDE" in item["body"]
    with pytest.raises(ValueError, match="fuera de la lista"):
        enqueue_campaign("consede","comercial2@consedesoluciones.com",{**draft,"id":"external-1","recipients":["externo@example.com"]},[],internal_test=True,db_path=db)


def test_missing_personalization_is_marked_not_eligible(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede","comercial2@consedesoluciones.com",50,15,False,"Legal",True,db_path=db)
    draft = {"id":"missing-1","subject":"S","body":"Hola {{nombre}} {{empresa}}","recipients":["a@example.com"],"alternates":{}}
    enqueue_campaign("consede","comercial2@consedesoluciones.com",draft,[{"correo":"a@example.com"}],db_path=db)
    row = list_deliveries("consede",db_path=db)[0]
    assert row["status"] == "OMITIDO_NO_APTO"
    assert next_pending_delivery("consede","comercial2@consedesoluciones.com",db_path=db) is None


def test_template_without_variables_does_not_require_contact_name(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede", "comercial2@consedesoluciones.com", 50, 15, False, "Legal", True, db_path=db)
    draft = {"id": "no-vars", "subject": "S", "body": "Mensaje general", "recipients": ["a@example.com"]}
    enqueue_campaign(
        "consede", "comercial2@consedesoluciones.com", draft,
        [{"correo": "a@example.com", "empresa": "Acme", "contacto": ""}],
        db_path=db,
    )
    row = list_deliveries("consede", campaign_id="no-vars", db_path=db)[0]
    assert row["status"] == "PENDIENTE"
    with sqlite3.connect(db) as con:
        body = con.execute(
            "SELECT body FROM mailing_deliveries WHERE campaign_id=?", ("no-vars",)
        ).fetchone()[0]
    assert body.startswith("Mensaje general")


def test_template_name_variable_without_name_or_alternate_is_omitted(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede", "comercial2@consedesoluciones.com", 50, 15, False, "Legal", True, db_path=db)
    draft = {"id": "name-required", "subject": "S", "body": "Hola {{nombre}}", "recipients": ["a@example.com"]}
    enqueue_campaign(
        "consede", "comercial2@consedesoluciones.com", draft,
        [{"correo": "a@example.com", "empresa": "Acme", "contacto": ""}],
        db_path=db,
    )
    row = list_deliveries("consede", campaign_id="name-required", db_path=db)[0]
    assert row["status"] == "OMITIDO_NO_APTO"


def test_template_name_variable_uses_persisted_alternate(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    set_sender_settings("consede", "comercial2@consedesoluciones.com", 50, 15, False, "Legal", True, db_path=db)
    draft = {
        "id": "name-alternate", "subject": "S", "body": "Hola {{nombre}}",
        "recipients": ["a@example.com"], "alternates": {"nombre": "equipo de compras", "empresa": ""},
    }
    from mailing_store import save_draft, get_latest_draft
    save_draft("consede", draft, db_path=db)
    loaded = get_latest_draft("consede", db_path=db)
    assert loaded["alternates"]["nombre"] == "equipo de compras"
    enqueue_campaign(
        "consede", "comercial2@consedesoluciones.com", loaded,
        [{"correo": "a@example.com", "empresa": "Acme", "contacto": ""}],
        db_path=db,
    )
    row = list_deliveries("consede", campaign_id="name-alternate", db_path=db)[0]
    assert row["status"] == "PENDIENTE"
    with sqlite3.connect(db) as con:
        body = con.execute(
            "SELECT body FROM mailing_deliveries WHERE campaign_id=?", ("name-alternate",)
        ).fetchone()[0]
    assert "Hola equipo de compras" in body
