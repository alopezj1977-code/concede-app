"""Workspace-scoped Mailing persistence on Neon PostgreSQL or local SQLite.

This module owns only its mailing_* tables and does not initialize or mutate
Radar tables or the CONCEDE V3 scoring schema.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path


MAILING_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS mailing_contacts (
        contact_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        company TEXT NOT NULL,
        email TEXT NOT NULL,
        contact_name TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        authorized INTEGER NOT NULL DEFAULT 0,
        email_valid INTEGER NOT NULL DEFAULT 0,
        campaign_eligible INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(workspace_id, email)
    )""",
    """CREATE INDEX IF NOT EXISTS ix_mailing_contacts_workspace
       ON mailing_contacts(workspace_id, campaign_eligible)""",
    """CREATE TABLE IF NOT EXISTS mailing_campaigns (
        campaign_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        campaign_name TEXT NOT NULL,
        subject TEXT NOT NULL,
        body TEXT NOT NULL,
        recipients_json TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        accepted_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS mailing_campaign_alternates (
        campaign_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        nombre TEXT NOT NULL DEFAULT '',
        empresa TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(campaign_id, workspace_id)
    )""",
    """CREATE INDEX IF NOT EXISTS ix_mailing_campaigns_workspace
       ON mailing_campaigns(workspace_id, status, updated_at)""",
    """CREATE TABLE IF NOT EXISTS mailing_enrichment (
        enrichment_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        denue_id TEXT NOT NULL,
        company TEXT NOT NULL DEFAULT '',
        email TEXT NOT NULL DEFAULT '',
        website TEXT NOT NULL DEFAULT '',
        phone TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL,
        source_type TEXT NOT NULL,
        email_status TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        UNIQUE(workspace_id, denue_id)
    )""",
    """CREATE INDEX IF NOT EXISTS ix_mailing_enrichment_workspace
       ON mailing_enrichment(workspace_id, email_status)""",
    """CREATE TABLE IF NOT EXISTS mailing_public_emails (
        public_email_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        denue_id TEXT NOT NULL,
        company TEXT NOT NULL DEFAULT '',
        email TEXT NOT NULL,
        source_url TEXT NOT NULL,
        source_type TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        UNIQUE(workspace_id, denue_id, email)
    )""",
    """CREATE INDEX IF NOT EXISTS ix_mailing_public_emails_workspace
       ON mailing_public_emails(workspace_id, company)""",
    """CREATE TABLE IF NOT EXISTS mailing_deliveries (
        delivery_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
        sender_mailbox TEXT NOT NULL, campaign_id TEXT NOT NULL,
        email TEXT NOT NULL, company TEXT NOT NULL DEFAULT '',
        contact_name TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL,
        body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDIENTE',
        attempts INTEGER NOT NULL DEFAULT 0, graph_status INTEGER,
        error_code TEXT NOT NULL DEFAULT '', error_detail TEXT NOT NULL DEFAULT '',
        sent_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(workspace_id, campaign_id, email)
    )""",
    """CREATE INDEX IF NOT EXISTS ix_mailing_deliveries_sender
       ON mailing_deliveries(workspace_id, sender_mailbox, status, created_at)""",
    """CREATE TABLE IF NOT EXISTS mailing_suppressions (
        suppression_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL,
        email TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, UNIQUE(workspace_id, email)
    )""",
    """CREATE TABLE IF NOT EXISTS mailing_sender_settings (
        workspace_id TEXT NOT NULL, sender_mailbox TEXT NOT NULL,
        daily_cap INTEGER NOT NULL DEFAULT 50,
        min_interval_seconds INTEGER NOT NULL DEFAULT 15,
        paused INTEGER NOT NULL DEFAULT 0, last_sent_at TEXT,\n        legal_footer TEXT NOT NULL DEFAULT '', legal_approved INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(workspace_id, sender_mailbox)
    )""",
    """CREATE TABLE IF NOT EXISTS mailing_internal_test_allowlist (
        workspace_id TEXT NOT NULL, sender_mailbox TEXT NOT NULL, email TEXT NOT NULL,
        PRIMARY KEY(workspace_id, sender_mailbox, email)
    )""",
    """CREATE TABLE IF NOT EXISTS mailing_email_checks (
        check_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, email TEXT NOT NULL,
        check_type TEXT NOT NULL, result TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',
        checked_at TEXT NOT NULL, UNIQUE(workspace_id, email, check_type)
    )"""
)


def _now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _connect(db_path=None):
    database_url = os.getenv("DATABASE_URL", "").strip()
    con = None
    postgres = bool(database_url)
    try:
        if postgres:
            import psycopg
            from psycopg.rows import dict_row
            con = psycopg.connect(
                database_url,
                row_factory=dict_row,
                connect_timeout=10,
                sslmode="require",
            )
        else:
            path = Path(db_path or "data/concede_radar.sqlite3")
            path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(path))
            con.row_factory = sqlite3.Row
        yield con, postgres
        con.commit()
    except Exception:
        if con is not None:
            con.rollback()
        raise
    finally:
        if con is not None:
            con.close()


def _sql(statement, postgres):
    return statement.replace("?", "%s") if postgres else statement


def ensure_schema(db_path=None):
    with _connect(db_path) as (con, postgres):
        for statement in MAILING_SCHEMA:
            con.execute(_sql(statement, postgres))


def upsert_contacts(workspace_id, contacts, db_path=None):
    workspace = str(workspace_id or "").strip()
    if not workspace:
        raise ValueError("workspace_id es obligatorio.")
    now = _now()
    saved = 0
    statement = """INSERT INTO mailing_contacts(
        contact_id, workspace_id, company, email, contact_name, source,
        authorized, email_valid, campaign_eligible, created_at, updated_at
    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(workspace_id, email) DO UPDATE SET
        company=excluded.company,
        contact_name=excluded.contact_name,
        source=excluded.source,
        authorized=excluded.authorized,
        email_valid=excluded.email_valid,
        campaign_eligible=excluded.campaign_eligible,
        updated_at=excluded.updated_at"""
    with _connect(db_path) as (con, postgres):
        for contact in contacts:
            email = str(contact.get("correo", "")).strip().lower()
            if not email:
                continue
            con.execute(
                _sql(statement, postgres),
                (
                    str(uuid.uuid4()), workspace,
                    str(contact.get("empresa", "")).strip(), email,
                    str(contact.get("contacto", "")).strip(),
                    str(contact.get("fuente", "")).strip(),
                    int(bool(contact.get("autorizado", False))),
                    int(bool(contact.get("correo_valido", False))),
                    int(bool(contact.get("apto", False))),
                    now, now,
                ),
            )
            saved += 1
    return saved


def list_contacts(workspace_id, db_path=None):
    with _connect(db_path) as (con, postgres):
        rows = con.execute(
            _sql(
                """SELECT company AS empresa, email AS correo,
                          contact_name AS contacto, source AS fuente,
                          authorized, email_valid, campaign_eligible
                   FROM mailing_contacts
                   WHERE workspace_id=?
                   ORDER BY company, email""",
                postgres,
            ),
            (str(workspace_id),),
        ).fetchall()
    return [
        {
            "empresa": row["empresa"],
            "correo": row["correo"],
            "contacto": row["contacto"],
            "fuente": row["fuente"],
            "autorizado": bool(row["authorized"]),
            "correo_valido": bool(row["email_valid"]),
            "apto": bool(row["campaign_eligible"]),
        }
        for row in rows
    ]


def upsert_enrichment_records(workspace_id, records, db_path=None):
    """Persist DENUE lookup results separately; never mark them campaign-eligible."""
    workspace = str(workspace_id or "").strip()
    if not workspace:
        raise ValueError("workspace_id es obligatorio.")
    now = _now()
    statement = """INSERT INTO mailing_enrichment(
        enrichment_id, workspace_id, denue_id, company, email, website,
        phone, source_url, source_type, email_status, retrieved_at
    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(workspace_id, denue_id) DO UPDATE SET
        company=excluded.company, email=excluded.email, website=excluded.website,
        phone=excluded.phone, source_url=excluded.source_url,
        source_type=excluded.source_type, email_status=excluded.email_status,
        retrieved_at=excluded.retrieved_at"""
    saved = 0
    with _connect(db_path) as (con, postgres):
        for record in records:
            denue_id = str(record.get("denue_id", "")).strip()
            if not denue_id:
                continue
            con.execute(
                _sql(statement, postgres),
                (str(uuid.uuid4()), workspace, denue_id,
                 str(record.get("empresa", "")).strip(),
                 str(record.get("correo", "")).strip().lower(),
                 str(record.get("sitio_web", "")).strip(),
                 str(record.get("telefono", "")).strip(),
                 str(record.get("fuente", "")).strip(),
                 str(record.get("tipo_fuente", "INEGI_DENUE_FICHA")).strip(),
                 str(record.get("estado_correo", "SIN_CORREO_EN_DENUE")).strip(), now),
            )
            saved += 1
    return saved


def list_enrichment_records(workspace_id, db_path=None):
    with _connect(db_path) as (con, postgres):
        rows = con.execute(
            _sql(
                """SELECT denue_id, company AS empresa, email AS correo,
                          website AS sitio_web, phone AS telefono,
                          source_url AS fuente, source_type AS tipo_fuente,
                          email_status AS estado_correo, retrieved_at AS consultado
                   FROM mailing_enrichment WHERE workspace_id=?
                   ORDER BY retrieved_at DESC, company""",
                postgres,
            ),
            (str(workspace_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def upsert_public_emails(workspace_id, records, db_path=None):
    """Persist publicly listed business emails with the exact page URL found."""
    workspace = str(workspace_id or "").strip()
    if not workspace:
        raise ValueError("workspace_id es obligatorio.")
    now = _now()
    statement = """INSERT INTO mailing_public_emails(
        public_email_id, workspace_id, denue_id, company, email,
        source_url, source_type, retrieved_at
    ) VALUES(?,?,?,?,?,?,?,?)
    ON CONFLICT(workspace_id, denue_id, email) DO UPDATE SET
        company=excluded.company, source_url=excluded.source_url,
        source_type=excluded.source_type, retrieved_at=excluded.retrieved_at"""
    saved = 0
    with _connect(db_path) as (con, postgres):
        for record in records:
            email = str(record.get("correo", "")).strip().lower()
            denue_id = str(record.get("denue_id", "")).strip()
            source_url = str(record.get("fuente", "")).strip()
            if not email or not denue_id or not source_url:
                continue
            con.execute(
                _sql(statement, postgres),
                (str(uuid.uuid4()), workspace, denue_id,
                 str(record.get("empresa", "")).strip(), email, source_url,
                 str(record.get("tipo_fuente", "SITIO_WEB_EMPRESARIAL")).strip(), now),
            )
            saved += 1
    return saved


def list_public_emails(workspace_id, db_path=None):
    with _connect(db_path) as (con, postgres):
        rows = con.execute(
            _sql(
                """SELECT denue_id, company AS empresa, email AS correo,
                          source_url AS fuente, source_type AS tipo_fuente,
                          retrieved_at AS consultado
                   FROM mailing_public_emails WHERE workspace_id=?
                   ORDER BY company, email""",
                postgres,
            ),
            (str(workspace_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def save_draft(workspace_id, draft, db_path=None):
    workspace = str(workspace_id or "").strip()
    if not workspace:
        raise ValueError("workspace_id es obligatorio.")
    now = _now()
    campaign_id = str(draft.get("id") or uuid.uuid4())
    statement = """INSERT INTO mailing_campaigns(
        campaign_id, workspace_id, campaign_name, subject, body,
        recipients_json, status, created_at, updated_at, accepted_at
    ) VALUES(?,?,?,?,?,?,?,?,?,NULL)
    ON CONFLICT(campaign_id) DO UPDATE SET
        campaign_name=excluded.campaign_name,
        subject=excluded.subject,
        body=excluded.body,
        recipients_json=excluded.recipients_json,
        status='DRAFT',
        updated_at=excluded.updated_at,
        accepted_at=NULL
    WHERE mailing_campaigns.workspace_id=excluded.workspace_id"""
    with _connect(db_path) as (con, postgres):
        con.execute(
            _sql(statement, postgres),
            (
                campaign_id, workspace, str(draft.get("name", "")).strip(),
                str(draft.get("subject", "")).strip(),
                str(draft.get("body", "")).strip(),
                json.dumps(list(draft.get("recipients", [])), ensure_ascii=False),
                "DRAFT", now, now,
            ),
        )
        alternates = draft.get("alternates", {}) or {}
        alternate_statement = """INSERT INTO mailing_campaign_alternates(
            campaign_id, workspace_id, nombre, empresa
        ) VALUES(?,?,?,?)
        ON CONFLICT(campaign_id, workspace_id) DO UPDATE SET
            nombre=excluded.nombre, empresa=excluded.empresa"""
        con.execute(
            _sql(alternate_statement, postgres),
            (campaign_id, workspace, str(alternates.get("nombre", "") or "").strip(),
             str(alternates.get("empresa", "") or "").strip()),
        )
    return campaign_id


def get_latest_draft(workspace_id, db_path=None):
    with _connect(db_path) as (con, postgres):
        row = con.execute(
            _sql(
                """SELECT campaign_id, campaign_name, subject, body, recipients_json
                   FROM mailing_campaigns
                   WHERE workspace_id=? AND status='DRAFT'
                   ORDER BY updated_at DESC LIMIT 1""",
                postgres,
            ),
            (str(workspace_id),),
        ).fetchone()
    if not row:
        return None
    with _connect(db_path) as (con, postgres):
        alternate = con.execute(
            _sql(
                """SELECT nombre, empresa FROM mailing_campaign_alternates
                   WHERE workspace_id=? AND campaign_id=?""",
                postgres,
            ),
            (str(workspace_id), str(row["campaign_id"])),
        ).fetchone()
    return {
        "id": row["campaign_id"],
        "name": row["campaign_name"],
        "subject": row["subject"],
        "body": row["body"],
        "recipients": json.loads(row["recipients_json"]),
        "alternates": {
            "nombre": str(alternate["nombre"] or "") if alternate else "",
            "empresa": str(alternate["empresa"] or "") if alternate else "",
        },
    }


def mark_accepted(workspace_id, campaign_id, db_path=None):
    now = _now()
    with _connect(db_path) as (con, postgres):
        cur = con.execute(
            _sql(
                """UPDATE mailing_campaigns
                   SET status='ACCEPTED_BY_GRAPH', accepted_at=?, updated_at=?
                   WHERE workspace_id=? AND campaign_id=? AND status='DRAFT'""",
                postgres,
            ),
            (now, now, str(workspace_id), str(campaign_id)),
        )
        if cur.rowcount != 1:
            raise ValueError(
                "El borrador no existe en este workspace o ya fue procesado."
            )

def validate_campaign_recipients(workspace_id, recipients, db_path=None):
    """Return recipients still authorized and eligible at the exact time of sending."""
    requested = list(dict.fromkeys(
        str(email).strip().lower() for email in recipients if str(email).strip()
    ))
    if not requested:
        return [], []
    placeholders = ",".join("?" for _ in requested)
    statement = (
        "SELECT email FROM mailing_contacts "
        "WHERE workspace_id=? AND campaign_eligible=1 "
        f"AND email IN ({placeholders})"
    )
    with _connect(db_path) as (con, postgres):
        rows = con.execute(
            _sql(statement, postgres), (str(workspace_id), *requested)
        ).fetchall()
    eligible = {row["email"] for row in rows}
    allowed = [email for email in requested if email in eligible]
    blocked = [email for email in requested if email not in eligible]
    return allowed, blocked


def get_sender_settings(workspace_id, sender_mailbox, db_path=None):
    with _connect(db_path) as (con, postgres):
        row = con.execute(_sql(
            "SELECT daily_cap, min_interval_seconds, paused, last_sent_at, legal_footer, legal_approved FROM mailing_sender_settings WHERE workspace_id=? AND sender_mailbox=?",
            postgres), (str(workspace_id), str(sender_mailbox).lower())).fetchone()
    if not row:
        return {"daily_cap": 50, "min_interval_seconds": 15, "paused": False, "last_sent_at": None, "legal_footer": "", "legal_approved": False}
    return {"daily_cap": int(row["daily_cap"]), "min_interval_seconds": int(row["min_interval_seconds"]), "paused": bool(row["paused"]), "last_sent_at": row["last_sent_at"], "legal_footer": row["legal_footer"], "legal_approved": bool(row["legal_approved"])}


def set_sender_settings(workspace_id, sender_mailbox, daily_cap=50, min_interval_seconds=15, paused=False, legal_footer="", legal_approved=False, db_path=None):
    if int(daily_cap) < 1 or int(min_interval_seconds) < 1:
        raise ValueError("El tope y el intervalo deben ser positivos.")
    statement = """INSERT INTO mailing_sender_settings(workspace_id,sender_mailbox,daily_cap,min_interval_seconds,paused,legal_footer,legal_approved)
    VALUES(?,?,?,?,?,?,?) ON CONFLICT(workspace_id,sender_mailbox) DO UPDATE SET
    daily_cap=excluded.daily_cap,min_interval_seconds=excluded.min_interval_seconds,paused=excluded.paused,
    legal_footer=excluded.legal_footer,legal_approved=excluded.legal_approved"""
    with _connect(db_path) as (con, postgres):
        con.execute(_sql(statement, postgres), (str(workspace_id), str(sender_mailbox).lower(), int(daily_cap), int(min_interval_seconds), int(bool(paused)), str(legal_footer), int(bool(legal_approved))))


def enqueue_campaign(workspace_id, sender_mailbox, draft, contacts, db_path=None, internal_test=False):
    now = _now()
    by_email = {str(c.get("correo","")).strip().lower(): c for c in contacts}
    inserted = 0
    with _connect(db_path) as (con, postgres):
        settings = con.execute(_sql("SELECT legal_footer, legal_approved FROM mailing_sender_settings WHERE workspace_id=? AND sender_mailbox=?", postgres), (str(workspace_id), str(sender_mailbox).lower())).fetchone()
        if internal_test:
            allowlist = set(get_internal_test_allowlist(workspace_id, sender_mailbox, db_path=db_path))
            if not allowlist:
                raise ValueError("Configura la lista de destinatarios internos autorizados.")
        elif not settings or not settings["legal_approved"] or not str(settings["legal_footer"]).strip():
            raise ValueError("El pie legal debe estar completo y aprobado antes de preparar la cola.")
        for email in dict.fromkeys(str(x).strip().lower() for x in draft.get("recipients", [])):
            if internal_test and email not in allowlist:
                raise ValueError("Destinatario fuera de la lista de prueba interna: " + email)
            c = by_email.get(email, {})
            from mailing_queue import personalize
            alternates = draft.get("alternates", {}) or {}
            name = str(c.get("contacto", "") or "").strip()
            company = str(c.get("empresa", "") or "").strip()
            body = personalize(str(draft.get("body", "")), name or alternates.get("nombre", ""), company or alternates.get("empresa", ""))
            status = "PENDIENTE"
            if body is None:
                body = ""
                status = "OMITIDO_NO_APTO"
            else:
                footer = "[PRUEBA INTERNA CONCEDE · NO ES UNA COMUNICACIÓN COMERCIAL]" if internal_test else str(settings["legal_footer"]).strip()
                body = body.rstrip() + "\n\n" + footer
            statement = """INSERT INTO mailing_deliveries(delivery_id,workspace_id,sender_mailbox,campaign_id,email,company,contact_name,subject,body,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(workspace_id,campaign_id,email) DO NOTHING"""
            cur = con.execute(_sql(statement, postgres), (str(uuid.uuid4()),str(workspace_id),str(sender_mailbox).lower(),str(draft["id"]),email,str(c.get("empresa","")),str(c.get("contacto","")),str(draft.get("subject","")),body,status,now,now))
            inserted += max(cur.rowcount, 0)
    return inserted


def list_deliveries(workspace_id, campaign_id=None, db_path=None):
    query = "SELECT email AS correo, company AS empresa, contact_name AS contacto, status, attempts, graph_status, error_code, error_detail, sent_at FROM mailing_deliveries WHERE workspace_id=?"
    params = [str(workspace_id)]
    if campaign_id:
        query += " AND campaign_id=?"; params.append(str(campaign_id))
    query += " ORDER BY created_at,email"
    with _connect(db_path) as (con, postgres):
        rows = con.execute(_sql(query, postgres), tuple(params)).fetchall()
    return [dict(r) for r in rows]


def count_sender_accepted_24h(workspace_id, sender_mailbox, db_path=None):
    with _connect(db_path) as (con, postgres):
        row = con.execute(_sql("""SELECT COUNT(*) AS total FROM mailing_deliveries
            WHERE workspace_id=? AND sender_mailbox=? AND status='ACEPTADO'
            AND sent_at >= ?""", postgres),
            (str(workspace_id),str(sender_mailbox).lower(), (datetime.now(timezone.utc)-timedelta(hours=24)).isoformat())).fetchone()
    return int(row["total"])


def next_pending_delivery(workspace_id, sender_mailbox, db_path=None):
    with _connect(db_path) as (con, postgres):
        row = con.execute(_sql("""SELECT delivery_id,email,company,contact_name,subject,body FROM mailing_deliveries
            WHERE workspace_id=? AND sender_mailbox=? AND status='PENDIENTE'
            ORDER BY created_at,email LIMIT 1""", postgres), (str(workspace_id),str(sender_mailbox).lower())).fetchone()
        if not row: return None
        cur = con.execute(_sql("""UPDATE mailing_deliveries SET status='ENVIANDO',attempts=attempts+1,updated_at=?
            WHERE delivery_id=? AND status='PENDIENTE'""", postgres), (_now(),row["delivery_id"]))
        if cur.rowcount != 1: return None
    return dict(row)


def finish_delivery(workspace_id, delivery_id, status, graph_status=None, error_code="", error_detail="", db_path=None):
    now = _now()
    sent = now if status == "ACEPTADO" else None
    with _connect(db_path) as (con, postgres):
        con.execute(_sql("""UPDATE mailing_deliveries SET status=?,graph_status=?,error_code=?,error_detail=?,sent_at=COALESCE(?,sent_at),updated_at=?
            WHERE workspace_id=? AND delivery_id=?""", postgres),
            (status,graph_status,str(error_code)[:80],str(error_detail)[:500],sent,now,str(workspace_id),str(delivery_id)))


def defer_delivery(workspace_id, delivery_id, error_detail="", db_path=None):
    """Return HTTP 429 deliveries to PENDIENTE; never mark them failed."""
    now = _now()
    with _connect(db_path) as (con, postgres):
        con.execute(_sql("""UPDATE mailing_deliveries SET status='PENDIENTE',graph_status=429,
            error_code='RATE_LIMIT',error_detail=?,updated_at=?
            WHERE workspace_id=? AND delivery_id=? AND status='ENVIANDO'""", postgres),
            (str(error_detail)[:500], now, str(workspace_id), str(delivery_id)))


def add_suppression(workspace_id, email, reason, source="", db_path=None):
    allowed = {"BAJA_SOLICITADA","REBOTE_PERMANENTE","EXCLUSION_ADMINISTRATIVA"}
    reason = str(reason).upper()
    if reason not in allowed: raise ValueError("Motivo de baja no válido.")
    statement = """INSERT INTO mailing_suppressions(suppression_id,workspace_id,email,reason,source,created_at)
    VALUES(?,?,?,?,?,?) ON CONFLICT(workspace_id,email) DO UPDATE SET reason=excluded.reason,source=excluded.source,created_at=excluded.created_at"""
    with _connect(db_path) as (con, postgres):
        con.execute(_sql(statement,postgres),(str(uuid.uuid4()),str(workspace_id),str(email).strip().lower(),reason,str(source),_now()))


def list_suppressions(workspace_id, db_path=None):
    with _connect(db_path) as (con, postgres):
        rows=con.execute(_sql("SELECT email AS correo,reason,source,created_at FROM mailing_suppressions WHERE workspace_id=? ORDER BY created_at DESC",postgres),(str(workspace_id),)).fetchall()
    return [dict(r) for r in rows]


def is_suppressed(workspace_id,email,db_path=None):
    with _connect(db_path) as (con,postgres):
        row=con.execute(_sql("SELECT 1 FROM mailing_suppressions WHERE workspace_id=? AND email=?",postgres),(str(workspace_id),str(email).strip().lower())).fetchone()
    return bool(row)


def save_email_checks(workspace_id, checks, db_path=None):
    now=_now()
    statement="""INSERT INTO mailing_email_checks(check_id,workspace_id,email,check_type,result,source,checked_at)
    VALUES(?,?,?,?,?,?,?) ON CONFLICT(workspace_id,email,check_type) DO UPDATE SET result=excluded.result,source=excluded.source,checked_at=excluded.checked_at"""
    with _connect(db_path) as (con,postgres):
        for item in checks:
            con.execute(_sql(statement,postgres),(str(uuid.uuid4()),str(workspace_id),item["email"].lower(),item["check_type"],item["result"],item.get("source",""),now))


def verified_email_set(workspace_id, emails, db_path=None):
    requested=[str(x).strip().lower() for x in emails]
    if not requested:return set()
    placeholders=",".join("?" for _ in requested)
    with _connect(db_path) as (con,postgres):
        rows=con.execute(_sql(f"SELECT email FROM mailing_email_checks WHERE workspace_id=? AND check_type='MX' AND result='VALIDO' AND email IN ({placeholders})",postgres),(str(workspace_id),*requested)).fetchall()
    return {r["email"] for r in rows}



def mark_interrupted_deliveries_for_review(workspace_id, sender_mailbox, db_path=None):
    """Never retry an in-flight row left behind by an interrupted Streamlit session."""
    with _connect(db_path) as (con, postgres):
        cur = con.execute(_sql("""UPDATE mailing_deliveries
            SET status='REVISAR', error_code='INTERRUPTED',
                error_detail='La sesión se interrumpió durante el envío; conciliar manualmente contra Elementos enviados.',
                updated_at=?
            WHERE workspace_id=? AND sender_mailbox=? AND status='ENVIANDO'""", postgres),
            (_now(), str(workspace_id), str(sender_mailbox).lower()))
        return cur.rowcount


def set_internal_test_allowlist(workspace_id, sender_mailbox, emails, db_path=None):
    clean = sorted({str(x).strip().lower() for x in emails if str(x).strip()})
    with _connect(db_path) as (con, postgres):
        con.execute(_sql("DELETE FROM mailing_internal_test_allowlist WHERE workspace_id=? AND sender_mailbox=?", postgres), (str(workspace_id), str(sender_mailbox).lower()))
        for email in clean:
            con.execute(_sql("INSERT INTO mailing_internal_test_allowlist(workspace_id,sender_mailbox,email) VALUES(?,?,?)", postgres), (str(workspace_id), str(sender_mailbox).lower(), email))
    return clean


def get_internal_test_allowlist(workspace_id, sender_mailbox, db_path=None):
    with _connect(db_path) as (con, postgres):
        rows = con.execute(_sql("SELECT email FROM mailing_internal_test_allowlist WHERE workspace_id=? AND sender_mailbox=? ORDER BY email", postgres), (str(workspace_id), str(sender_mailbox).lower())).fetchall()
    return [row["email"] for row in rows]
