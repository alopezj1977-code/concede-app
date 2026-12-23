"""Microsoft Graph delivery for CONCEDE Motor V3."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit, parse_qsl, urlencode
import base64
import hashlib
import json
import logging
import re
import subprocess

from cryptography.fernet import Fernet, InvalidToken
import msal
import requests

APPROVED_SENDER_MAILBOX = "comercial2@consedesoluciones.com"
GRAPH_SCOPES = ["Mail.Send", "User.Read"]
MAX_CAMPAIGN_RECIPIENTS = 500


class MailDeliveryError(RuntimeError):
    """Safe-to-display Microsoft 365 authentication or delivery failure."""


def read_mail_config(secrets: Any) -> tuple[dict[str, str], list[str]]:
    try:
        raw = secrets.get("mailing", {})
    except Exception:
        raw = {}
    keys = ("tenant_id", "client_id", "client_secret", "sender_mailbox")
    config = {key: str(raw.get(key, "")).strip() for key in keys}
    config["redirect_uri"] = str(raw.get("redirect_uri", "")).strip()
    config["workspace_id"] = str(raw.get("workspace_id", "consede")).strip() or "consede"
    missing = [key for key, value in config.items() if key != "redirect_uri" and not value]
    if config.get("sender_mailbox", "").casefold() != APPROVED_SENDER_MAILBOX.casefold():
        if "sender_mailbox" not in missing:
            missing.append("sender_mailbox")
    return config, missing


def new_token_cache(serialized: str | None = None) -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    if serialized:
        try:
            cache.deserialize(serialized)
        except (ValueError, TypeError):
            pass
    return cache


def _client(config, cache):
    if any(not config.get(k) for k in ("tenant_id", "client_id", "client_secret")):
        raise MailDeliveryError("Falta configurar Microsoft Entra en los secretos de Streamlit.")
    return msal.ConfidentialClientApplication(
        client_id=config["client_id"],
        client_credential=config["client_secret"],
        authority=f"https://login.microsoftonline.com/{quote(config['tenant_id'], safe='')}",
        token_cache=cache,
    )


def start_mail_sign_in(config, redirect_uri, cache):
    try:
        return _client(config, cache).initiate_auth_code_flow(
            scopes=GRAPH_SCOPES,
            redirect_uri=redirect_uri,
            login_hint=APPROVED_SENDER_MAILBOX,
        )
    except Exception as exc:
        raise MailDeliveryError("No se pudo iniciar la autenticación de Microsoft 365.") from exc


def _flow_cipher(config):
    secret = config.get("client_secret", "")
    if not secret:
        raise MailDeliveryError("Falta el secreto de aplicación para proteger el flujo OAuth.")
    key = base64.urlsafe_b64encode(
        hashlib.sha256(("CONCEDEMotorOAuth:" + secret).encode()).digest()
    )
    return Fernet(key)


def protect_mail_auth_flow(config, flow):
    payload = {k: v for k, v in flow.items() if k not in ("auth_uri", "state")}
    token = _flow_cipher(config).encrypt(json.dumps(payload).encode()).decode("ascii")
    parts = urlsplit(flow["auth_uri"])
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "state"]
    query.append(("state", token))
    auth_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return auth_url, token


def restore_mail_auth_flow(config, state):
    """Restore the stateless auth-code flow returned by Microsoft.

    Streamlit may rerun or recycle the session during the external redirect, so
    the flow is carried in an authenticated, encrypted state token. Allow up to
    one hour for the user to complete MFA/consent, while rejecting empty or
    tampered state values explicitly.
    """
    if not isinstance(state, str) or not state.strip():
        raise MailDeliveryError(
            "Microsoft regresó sin el parámetro de seguridad OAuth (state). "
            "Inicia la conexión nuevamente."
        )
    try:
        payload = _flow_cipher(config).decrypt(state.encode("ascii"), ttl=3600)
        flow = json.loads(payload.decode())
    except (InvalidToken, ValueError, TypeError, UnicodeError) as exc:
        raise MailDeliveryError(
            "No se pudo validar el estado de seguridad OAuth. "
            "Puede haber expirado o cambiado durante el retorno de Microsoft. "
            "Inicia la conexión nuevamente."
        ) from exc
    # The encrypted state token is the value Microsoft returns to the callback.
    flow["state"] = state
    return flow


def complete_mail_sign_in(config, flow, auth_response, cache):
    try:
        result = _client(config, cache).acquire_token_by_auth_code_flow(flow, auth_response)
    except Exception as exc:
        raise MailDeliveryError("Microsoft no pudo completar la autenticación.") from exc
    if not result.get("access_token"):
        safe_detail = format_oauth_error(
            result.get("error"), result.get("error_description")
        )
        raise MailDeliveryError(safe_detail)
    return result


def verify_app_credentials(config):
    """Validate the configured Entra app credentials without retaining its token."""
    try:
        app = _client(config, None)
        result = app.acquire_token_for_client(
            scopes=["https://graph.microsoft.com/.default"]
        ) or {}
        token = result.pop("access_token", None)
        token_obtained = bool(token)
        # Deliberately discard the token; it is never persisted, logged or returned.
        del token
        if result.get("error") or result.get("error_description") or not token_obtained:
            message = format_oauth_error(
                result.get("error"), result.get("error_description")
            )
            aadsts = re.search(r"\bAADSTS\d+\b", message, flags=re.IGNORECASE)
            return {
                "ok": False,
                "aadsts": aadsts.group(0) if aadsts else None,
                "error": message,
            }
        return {"ok": True, "aadsts": None, "error": ""}
    except Exception as exc:
        message = format_oauth_error(type(exc).__name__, "")
        aadsts = re.search(r"\bAADSTS\d+\b", message, flags=re.IGNORECASE)
        return {
            "ok": False,
            "aadsts": aadsts.group(0) if aadsts else None,
            "error": message,
        }


def describe_mail_config(config):
    """Return safe configuration metadata; never return or echo secret characters."""
    secret = str(config.get("client_secret") or "")
    guid_secret = bool(re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", secret
    ))
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout.strip() or "desconocido"
    except Exception:
        commit = "desconocido"
    redirect_uri = str(config.get("redirect_uri") or "").strip()
    if not redirect_uri:
        redirect_uri = "URL pública activa de Streamlit (derivada en runtime)"
    return {
        "secret_length": len(secret),
        "secret_looks_like_guid": guid_secret,
        "secret_contains_internal_spaces": any(ch.isspace() and ch not in "\r\n" for ch in secret),
        "secret_contains_quotes": "'" in secret or '"' in secret,
        "secret_contains_newlines": "\n" in secret or "\r" in secret,
        "client_id_last4": str(config.get("client_id") or "")[-4:],
        "tenant_id_last4": str(config.get("tenant_id") or "")[-4:],
        "redirect_uri_effective": redirect_uri,
        "sender_mailbox": str(config.get("sender_mailbox") or ""),
        "workspace_id": str(config.get("workspace_id") or "consede"),
        "deployed_commit": commit,
    }


def get_cached_mail_token(config, cache):
    """Find a silent token by verified Graph identity, not MSAL's username hint.

    Entra UPN and Exchange mailbox address can differ. Try cached accounts, but
    return a token only when Microsoft Graph confirms the approved mailbox.
    """
    try:
        app = _client(config, cache)
        accounts = app.get_accounts(username=APPROVED_SENDER_MAILBOX)
        if not accounts:
            accounts = app.get_accounts()
        for account in accounts:
            result = app.acquire_token_silent(GRAPH_SCOPES, account=account)
            token = result.get("access_token") if result else None
            if not token:
                continue
            try:
                mailbox = get_signed_in_mailbox(token)
            except MailDeliveryError as exc:
                logging.warning(
                    "Mail cached-account Graph validation failed (%s).",
                    type(exc).__name__,
                )
                continue
            if mailbox.casefold() == APPROVED_SENDER_MAILBOX.casefold():
                return token
        return None
    except Exception as exc:
        logging.warning(
            "Mail cached-token lookup failed (%s).", type(exc).__name__
        )
        return None


def format_oauth_error(error: str, description: str = "") -> str:
    """Return actionable OAuth diagnostics without echoing tokens or raw payloads."""
    import re

    code = (error or "Microsoft devolvió un error OAuth").strip()
    aad_code = re.search(r"\bAADSTS\d+\b", description or "", flags=re.IGNORECASE)
    detail = f" Código: {aad_code.group(0)}." if aad_code else ""
    safe_error = re.sub(r"[^A-Za-z0-9_. -]", "", code)[:80]
    return f"Microsoft no completó la autenticación ({safe_error or 'error OAuth'}).{detail} Revisa el registro de inicio de sesión en Entra; no vuelvas a usar este enlace."


def get_signed_in_mailbox(access_token, *, http=requests):
    try:
        response = http.get(
            "https://graph.microsoft.com/v1.0/me?$select=mail,userPrincipalName",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=20,
        )
    except requests.RequestException as exc:
        raise MailDeliveryError("No fue posible validar la cuenta en Microsoft Graph.") from exc
    if response.status_code != 200:
        raise MailDeliveryError(
            f"Microsoft Graph no pudo validar la cuenta (HTTP {response.status_code})."
        )
    try:
        payload = response.json()
    except (ValueError, TypeError) as exc:
        raise MailDeliveryError("Microsoft Graph devolvió una respuesta de cuenta inválida.") from exc
    mailbox = (payload.get("mail") or payload.get("userPrincipalName") or "").strip()
    if not mailbox:
        raise MailDeliveryError("Microsoft Graph no devolvió la cuenta autenticada.")
    return mailbox


def send_graph_mail(config, recipients, subject, body, *, access_token, http=requests):
    clean = list(dict.fromkeys(a.strip() for a in recipients if a and a.strip()))
    if not clean:
        raise MailDeliveryError("El borrador no contiene destinatarios.")
    if len(clean) > MAX_CAMPAIGN_RECIPIENTS:
        raise MailDeliveryError(
            f"Una campaña no puede superar {MAX_CAMPAIGN_RECIPIENTS} destinatarios por envío."
        )
    if not subject.strip() or not body.strip():
        raise MailDeliveryError("El asunto y el mensaje son obligatorios.")
    if config.get("sender_mailbox", "").casefold() != APPROVED_SENDER_MAILBOX.casefold():
        raise MailDeliveryError(f"El remitente debe ser {APPROVED_SENDER_MAILBOX}.")
    if not access_token:
        raise MailDeliveryError("Primero conecta Microsoft 365 con comercial2@consedesoluciones.com.")

    # Enforce the approved mailbox at the delivery boundary, not only in the UI.
    mailbox = get_signed_in_mailbox(access_token, http=http)
    if mailbox.casefold() != APPROVED_SENDER_MAILBOX.casefold():
        raise MailDeliveryError(
            f"La sesión pertenece a {mailbox}; el envío solo está autorizado desde "
            f"{APPROVED_SENDER_MAILBOX}."
        )

    try:
        response = http.post(
            "https://graph.microsoft.com/v1.0/me/sendMail",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json={
                "message": {
                    "subject": subject.strip(),
                    "body": {"contentType": "Text", "content": body.strip()},
                    "bccRecipients": [{"emailAddress": {"address": a}} for a in clean],
                },
                "saveToSentItems": True,
            },
            timeout=20,
        )
    except requests.RequestException as exc:
        raise MailDeliveryError("No fue posible conectar con Microsoft Graph.") from exc
    if response.status_code != 202:
        raise MailDeliveryError(
            f"Microsoft Graph rechazó el envío (HTTP {response.status_code}). "
            "El correo no se marcó como enviado."
        )
    return {"accepted": True, "recipient_count": len(clean), "http_status": 202}



def send_single_graph_mail(config, recipient, subject, body, *, access_token, http=requests):
    """Send one personalized message to exactly one recipient through the verified mailbox."""
    email = str(recipient or "").strip().lower()
    if not email or not subject.strip() or not body.strip():
        raise MailDeliveryError("Destinatario, asunto y mensaje son obligatorios.")
    if config.get("sender_mailbox", "").casefold() != APPROVED_SENDER_MAILBOX.casefold():
        raise MailDeliveryError(f"El remitente debe ser {APPROVED_SENDER_MAILBOX}.")
    if not access_token:
        raise MailDeliveryError("Primero conecta Microsoft 365 con comercial2@consedesoluciones.com.")
    mailbox = get_signed_in_mailbox(access_token, http=http)
    if mailbox.casefold() != APPROVED_SENDER_MAILBOX.casefold():
        raise MailDeliveryError(
            f"La sesión pertenece a {mailbox}; el envío solo está autorizado desde {APPROVED_SENDER_MAILBOX}."
        )
    try:
        response = http.post(
            "https://graph.microsoft.com/v1.0/me/sendMail",
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            json={
                "message": {
                    "subject": subject.strip(),
                    "body": {"contentType": "Text", "content": body.strip()},
                    "toRecipients": [{"emailAddress": {"address": email}}],
                },
                "saveToSentItems": True,
            },
            timeout=20,
        )
    except requests.RequestException as exc:
        raise MailDeliveryError("Resultado incierto al conectar con Microsoft Graph; requiere revisión manual.") from exc
    if response.status_code == 429:
        retry_after = response.headers.get("Retry-After", "")
        raise MailDeliveryError(f"Microsoft Graph limitó el envío (HTTP 429). Retry-After: {retry_after or 'no indicado'}.")
    if response.status_code in (401, 403):
        raise MailDeliveryError(f"Microsoft Graph detuvo el envío (HTTP {response.status_code}); revisa la sesión y permisos.")
    if response.status_code != 202:
        raise MailDeliveryError(f"Microsoft Graph rechazó el envío (HTTP {response.status_code}).")
    return {"accepted": True, "recipient": email, "http_status": 202}
