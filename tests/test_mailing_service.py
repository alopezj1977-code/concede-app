import unittest

from mailing_service import (
    APPROVED_SENDER_MAILBOX,
    MailDeliveryError,
    read_mail_config,
    get_cached_mail_token,
    new_token_cache,
    send_graph_mail,
)


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeGraph:
    def __init__(self, mailbox=APPROVED_SENDER_MAILBOX, send_status=202):
        self.mailbox = mailbox
        self.send_status = send_status
        self.get_calls = []
        self.post_calls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return FakeResponse(200, {"mail": self.mailbox})

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return FakeResponse(self.send_status)


class MailingServiceTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "tenant_id": "tenant",
            "client_id": "client",
            "client_secret": "not-a-real-secret",
            "sender_mailbox": APPROVED_SENDER_MAILBOX,
        }

    def test_config_requires_exact_approved_sender(self):
        config, missing = read_mail_config({
            "mailing": {**self.config, "sender_mailbox": "other@example.com"}
        })
        self.assertIn("sender_mailbox", missing)


    def test_config_accepts_consede_sender_and_defaults_consede_workspace(self):
        config, missing = read_mail_config({
            "mailing": {**self.config, "sender_mailbox": "comercial2@consedesoluciones.com"}
        })
        self.assertEqual(config["sender_mailbox"], "comercial2@consedesoluciones.com")
        self.assertEqual(config["workspace_id"], "consede")
        self.assertNotIn("sender_mailbox", missing)

    def test_cached_token_does_not_fall_back_to_old_mailbox(self):
        class FakeApp:
            def __init__(self):
                self.requested_usernames = []

            def get_accounts(self, username=None):
                self.requested_usernames.append(username)
                return []

        fake_app = FakeApp()
        from unittest.mock import patch
        with patch("mailing_service._client", return_value=fake_app):
            token = get_cached_mail_token(self.config, new_token_cache())

        self.assertIsNone(token)
        self.assertEqual(
            fake_app.requested_usernames,
            ["comercial2@consedesoluciones.com", None],
        )

    def test_send_checks_graph_identity_before_delivery(self):
        graph = FakeGraph(mailbox="other@example.com")
        with self.assertRaises(MailDeliveryError):
            send_graph_mail(
                self.config, ["buyer@example.com"], "Subject", "Body",
                access_token="token", http=graph,
            )
        self.assertEqual(len(graph.get_calls), 1)
        self.assertEqual(len(graph.post_calls), 0)

    def test_send_uses_bcc_and_accepts_http_202(self):
        graph = FakeGraph()
        result = send_graph_mail(
            self.config,
            ["buyer@example.com", "buyer@example.com", "second@example.com"],
            "  Subject  ",
            "  Body  ",
            access_token="token",
            http=graph,
        )
        self.assertEqual(result, {
            "accepted": True, "recipient_count": 2, "http_status": 202
        })
        payload = graph.post_calls[0][1]["json"]
        self.assertEqual(
            [x["emailAddress"]["address"] for x in payload["message"]["bccRecipients"]],
            ["buyer@example.com", "second@example.com"],
        )
        self.assertTrue(payload["saveToSentItems"])

    def test_send_rejects_graph_failure(self):
        graph = FakeGraph(send_status=403)
        with self.assertRaisesRegex(MailDeliveryError, "HTTP 403"):
            send_graph_mail(
                self.config, ["buyer@example.com"], "Subject", "Body",
                access_token="token", http=graph,
            )

    def test_send_enforces_campaign_recipient_limit(self):
        graph = FakeGraph()
        recipients = [f"user{i}@example.com" for i in range(501)]
        with self.assertRaisesRegex(MailDeliveryError, "500 destinatarios"):
            send_graph_mail(
                self.config, recipients, "Subject", "Body",
                access_token="token", http=graph,
            )
        self.assertEqual(graph.get_calls, [])
        self.assertEqual(graph.post_calls, [])


if __name__ == "__main__":
    unittest.main()

from urllib.parse import parse_qs, urlsplit

from mailing_service import protect_mail_auth_flow, restore_mail_auth_flow
from mailing_store import ensure_schema, get_latest_draft, list_contacts, mark_accepted, save_draft, upsert_contacts, validate_campaign_recipients


def test_oauth_state_round_trip_is_encrypted_and_restorable():
    config = {"client_secret": "test-secret"}
    flow = {
        "auth_uri": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize?client_id=x&state=original",
        "state": "original",
        "redirect_uri": "https://example.streamlit.app/",
        "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "code_verifier": "verifier",
    }
    auth_url, protected_state = protect_mail_auth_flow(config, flow)
    assert "original" not in protected_state
    restored = restore_mail_auth_flow(config, protected_state)
    assert restored["state"] == protected_state
    assert restored["code_verifier"] == "verifier"
    assert parse_qs(urlsplit(auth_url).query)["state"][0] == protected_state


def test_oauth_restore_rejects_missing_state_with_actionable_error():
    import pytest

    with pytest.raises(MailDeliveryError, match="sin el parámetro de seguridad OAuth"):
        restore_mail_auth_flow({"client_secret": "test-secret"}, "")


def test_mailing_store_is_workspace_scoped_and_draft_lifecycle(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "mailing.sqlite3"
    ensure_schema(db_path=db)
    contacts = [{
        "empresa": "Empresa A",
        "correo": "persona@example.com",
        "contacto": "Persona",
        "fuente": "https://example.com",
        "autorizado": True,
        "correo_valido": True,
        "apto": True,
    }]
    assert upsert_contacts("workspace-a", contacts, db_path=db) == 1
    assert len(list_contacts("workspace-a", db_path=db)) == 1
    assert list_contacts("workspace-b", db_path=db) == []

    draft = {
        "id": "campaign-1",
        "name": "Prueba",
        "subject": "Asunto",
        "body": "Mensaje",
        "recipients": ["persona@example.com"],
    }
    save_draft("workspace-a", draft, db_path=db)
    assert get_latest_draft("workspace-a", db_path=db)["id"] == "campaign-1"
    mark_accepted("workspace-a", "campaign-1", db_path=db)
    assert get_latest_draft("workspace-a", db_path=db) is None


def test_campaign_rechecks_current_consent_before_send(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = tmp_path / "consent.sqlite3"
    ensure_schema(db_path=db)
    contact = {
        "empresa": "Empresa",
        "correo": "persona@example.com",
        "contacto": "Persona",
        "fuente": "Referencia",
        "autorizado": True,
        "correo_valido": True,
        "apto": True,
    }
    upsert_contacts("workspace-a", [contact], db_path=db)
    allowed, blocked = validate_campaign_recipients(
        "workspace-a", ["persona@example.com"], db_path=db
    )
    assert allowed == ["persona@example.com"]
    assert blocked == []

    contact["autorizado"] = False
    contact["apto"] = False
    upsert_contacts("workspace-a", [contact], db_path=db)
    allowed, blocked = validate_campaign_recipients(
        "workspace-a", ["persona@example.com"], db_path=db
    )
    assert allowed == []
    assert blocked == ["persona@example.com"]


def test_cached_token_falls_back_to_accounts_and_verifies_graph_mailbox(monkeypatch):
    from unittest.mock import patch

    class FakeApp:
        def __init__(self):
            self.accounts_requested = []

        def get_accounts(self, username=None):
            self.accounts_requested.append(username)
            if username:
                return []
            return [{"username": "entra-upn@tenant.onmicrosoft.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "verified-token"}

    fake_app = FakeApp()
    with patch("mailing_service._client", return_value=fake_app), patch(
        "mailing_service.get_signed_in_mailbox",
        return_value=APPROVED_SENDER_MAILBOX,
    ):
        token = get_cached_mail_token(
            {
                "tenant_id": "tenant",
                "client_id": "client",
                "client_secret": "test-secret",
            },
            new_token_cache(),
        )

    assert token == "verified-token"
    assert fake_app.accounts_requested == [APPROVED_SENDER_MAILBOX, None]


def test_cached_token_rejects_account_when_graph_mailbox_is_not_approved():
    from unittest.mock import patch

    class FakeApp:
        def get_accounts(self, username=None):
            return [{"username": "someone-else@tenant.onmicrosoft.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "wrong-account-token"}

    with patch("mailing_service._client", return_value=FakeApp()), patch(
        "mailing_service.get_signed_in_mailbox",
        return_value="someone-else@tenant.onmicrosoft.com",
    ):
        token = get_cached_mail_token(
            {
                "tenant_id": "tenant",
                "client_id": "client",
                "client_secret": "test-secret",
            },
            new_token_cache(),
        )

    assert token is None


def test_oauth_error_formatter_keeps_aad_code_without_raw_description():
    from mailing_service import format_oauth_error

    message = format_oauth_error(
        "invalid_client",
        "AADSTS7000215: invalid secret value SECRET_SHOULD_NOT_APPEAR",
    )

    assert "AADSTS7000215" in message
    assert "SECRET_SHOULD_NOT_APPEAR" not in message



def test_describe_mail_config_never_exposes_secret_fragments():
    from mailing_service import describe_mail_config

    secret = "s3cr3t-DO-NOT-LEAK-91xy"
    details = describe_mail_config({
        "tenant_id": "tenant-12345678",
        "client_id": "client-abcdefgh",
        "client_secret": secret,
        "redirect_uri": "https://example.streamlit.app/",
        "sender_mailbox": APPROVED_SENDER_MAILBOX,
        "workspace_id": "consede",
    })
    rendered = repr(details)
    assert secret not in rendered
    assert "DO-NOT-LEAK" not in rendered
    assert "91xy" not in rendered
    assert details["secret_length"] == len(secret)
    assert details["client_id_last4"] == "efgh"
    assert details["tenant_id_last4"] == "5678"


def test_describe_mail_config_detects_guid_secret_id_but_not_value():
    from mailing_service import describe_mail_config

    base = {"tenant_id": "tenant", "client_id": "client"}
    secret_id = "12345678-1234-abcd-9876-1234567890ab"
    value = "N8Q~p2vLx7K4mR9sT1wY3zA5bC6dE0fG"
    assert describe_mail_config({**base, "client_secret": secret_id})[
        "secret_looks_like_guid"
    ] is True
    assert describe_mail_config({**base, "client_secret": value})[
        "secret_looks_like_guid"
    ] is False


def test_verify_app_credentials_maps_invalid_client_without_returning_token():
    from unittest.mock import patch
    from mailing_service import verify_app_credentials

    class FakeApp:
        def acquire_token_for_client(self, scopes):
            assert scopes == ["https://graph.microsoft.com/.default"]
            return {
                "access_token": "THIS_TOKEN_MUST_NEVER_ESCAPE",
                "error": "invalid_client",
                "error_description": "AADSTS7000215: invalid secret value",
            }

    with patch("mailing_service._client", return_value=FakeApp()):
        result = verify_app_credentials({
            "tenant_id": "tenant", "client_id": "client", "client_secret": "secret"
        })

    assert result == {
        "ok": False,
        "aadsts": "AADSTS7000215",
        "error": result["error"],
    }
    assert "THIS_TOKEN_MUST_NEVER_ESCAPE" not in repr(result)
    assert "AADSTS7000215" in result["error"]


def test_verify_app_credentials_success_discards_token():
    from unittest.mock import patch
    from mailing_service import verify_app_credentials

    class FakeApp:
        def acquire_token_for_client(self, scopes):
            return {"access_token": "TOKEN_NOT_RETURNED"}

    with patch("mailing_service._client", return_value=FakeApp()):
        result = verify_app_credentials({
            "tenant_id": "tenant", "client_id": "client", "client_secret": "secret"
        })

    assert result == {"ok": True, "aadsts": None, "error": ""}
    assert "TOKEN_NOT_RETURNED" not in repr(result)


def test_complete_mail_sign_in_sanitizes_aadsts_description():
    from unittest.mock import patch
    from mailing_service import complete_mail_sign_in

    class FakeApp:
        def acquire_token_by_auth_code_flow(self, flow, auth_response):
            return {
                "error": "invalid_client",
                "error_description": (
                    "AADSTS7000215: invalid secret value "
                    "SECRET_TEXT_MUST_NOT_BE_SHOWN"
                ),
            }

    with patch("mailing_service._client", return_value=FakeApp()):
        with unittest.TestCase().assertRaises(MailDeliveryError) as caught:
            complete_mail_sign_in({}, {}, {}, new_token_cache())

    assert "AADSTS7000215" in str(caught.exception)
    assert "SECRET_TEXT_MUST_NOT_BE_SHOWN" not in str(caught.exception)


def test_microsoft_365_auth_uses_native_link_button_with_login_url():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from urllib.parse import urlsplit

    import mailing_auth

    auth_url = (
        "https://login.microsoftonline.com/tenant/oauth2/v2.0/authorize"
        "?client_id=client&response_type=code"
    )

    class FakeQueryParams(dict):
        def to_dict(self):
            return dict(self)

    fake_st = SimpleNamespace(
        session_state={},
        query_params=FakeQueryParams(),
        warning=Mock(),
        link_button=Mock(),
        caption=Mock(),
        error=Mock(),
        success=Mock(),
    )

    with patch("mailing_auth.st", fake_st), \
         patch("mailing_auth.new_token_cache", return_value=object()), \
         patch("mailing_auth.get_cached_mail_token", return_value=None), \
         patch("mailing_auth._redirect_uri", return_value="https://example.streamlit.app/"), \
         patch("mailing_auth.start_mail_sign_in", return_value={"flow": "test"}), \
         patch("mailing_auth.protect_mail_auth_flow", return_value=(auth_url, "protected-state")):
        mailing_auth.render_mail_auth({
            "tenant_id": "tenant",
            "client_id": "client",
            "client_secret": "test-secret",
        })

    fake_st.link_button.assert_called_once_with(
        "Conectar Microsoft 365 · " + APPROVED_SENDER_MAILBOX,
        auth_url,
    )
    assert urlsplit(fake_st.link_button.call_args.args[1]).hostname == "login.microsoftonline.com"
    assert any(
        "Se abrirá una pestaña nueva" in call.args[0]
        for call in fake_st.caption.call_args_list
    )



def test_single_send_uses_one_to_recipient_and_never_bcc():
    graph = FakeGraph()
    from mailing_service import send_single_graph_mail
    result = send_single_graph_mail(
        {
            "tenant_id": "tenant", "client_id": "client",
            "client_secret": "not-a-real-secret",
            "sender_mailbox": APPROVED_SENDER_MAILBOX,
        },
        "buyer@example.com", "Subject", "Body",
        access_token="token", http=graph,
    )
    assert result == {"accepted": True, "recipient": "buyer@example.com", "http_status": 202}
    payload = graph.post_calls[0][1]["json"]["message"]
    assert payload["toRecipients"][0]["emailAddress"]["address"] == "buyer@example.com"
    assert "bccRecipients" not in payload
