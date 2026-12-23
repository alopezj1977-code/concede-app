from unittest.mock import patch
import pandas as pd
from streamlit.testing.v1 import AppTest
import mailing_ui


def test_approval_send_tab_renders_with_active_neon_queue(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://test.invalid/db")
    contacts = pd.DataFrame([{
        "empresa": "Acme", "correo": "ana@acme.example", "contacto": "Ana",
        "fuente": "web", "autorizado": True, "correo_valido": True, "apto": True,
    }])
    draft = {
        "id": "draft-1", "name": "Prueba", "subject": "Hola",
        "body": "Hola {{nombre}} de {{empresa}}",
        "recipients": ["ana@acme.example"], "alternates": {},
    }
    script = "import mailing_ui\nmailing_ui.render_mailing_ui()"
    with patch.object(mailing_ui, "read_mail_config", return_value=({
        "workspace_id": "consede", "sender_mailbox": mailing_ui.APPROVED_SENDER_MAILBOX
    }, [])), patch.object(mailing_ui, "_initialize_store", return_value=(contacts, draft, True)), \
         patch.object(mailing_ui, "get_sender_settings", return_value={
             "daily_cap": 50, "min_interval_seconds": 15, "paused": False,
             "legal_footer": "Legal", "legal_approved": True
         }), patch.object(mailing_ui, "mark_interrupted_deliveries_for_review", return_value=0), \
         patch.object(mailing_ui, "list_deliveries", return_value=[{
             "correo": "ana@acme.example", "empresa": "Acme", "contacto": "Ana",
             "status": "PENDIENTE", "attempts": 0, "graph_status": None,
             "error_code": "", "error_detail": "", "sent_at": None,
         }]), patch.object(mailing_ui, "count_sender_accepted_24h", return_value=0), \
         patch.object(mailing_ui, "list_suppressions", return_value=[]), \
         patch.object(mailing_ui, "get_internal_test_allowlist", return_value=[]), \
         patch.object(mailing_ui, "render_mail_auth"):
        at = AppTest.from_string(script).run()
    assert not at.exception
    assert any("Enviar lote de hoy" in button.label for button in at.button)
