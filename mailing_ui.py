"""Mailing workspace for CONCEDE V3 with workspace-scoped contact and draft persistence."""
from __future__ import annotations

import os
import re
import uuid
from time import sleep

import pandas as pd
import streamlit as st

from mailing_auth import render_mail_auth
from denue_enrichment import DenueEnrichmentError, fetch_denue_ficha
from website_contact_enrichment import find_public_business_emails
from mailing_service import (
    APPROVED_SENDER_MAILBOX,
    MailDeliveryError,
    read_mail_config,
    describe_mail_config,
    verify_app_credentials,
    send_single_graph_mail,
)
from mailing_verification import verify_email_list
from mailing_queue import within_send_window, remaining_daily_quota

from mailing_store import (
    ensure_schema,
    get_latest_draft,
    list_contacts,
    list_enrichment_records,
    list_public_emails,
    save_draft,
    upsert_contacts,
    upsert_enrichment_records,
    upsert_public_emails,
    validate_campaign_recipients,
    get_sender_settings, set_sender_settings, enqueue_campaign, list_deliveries,
    count_sender_accepted_24h, next_pending_delivery, finish_delivery,
    add_suppression, list_suppressions, is_suppressed, save_email_checks,
    mark_interrupted_deliveries_for_review, defer_delivery,
    set_internal_test_allowlist, get_internal_test_allowlist,
)

_TRUE = {"SI", "SÍ", "TRUE", "1", "AUTORIZADO", "YES", "Y"}
_CONTACT_COLUMNS = ["empresa", "correo", "contacto", "fuente", "autorizado", "correo_valido", "apto"]


def _read_contacts(uploaded):
    try:
        try:
            frame = pd.read_csv(uploaded, encoding="utf-8-sig", dtype=str).fillna("")
        except UnicodeDecodeError:
            uploaded.seek(0)
            frame = pd.read_csv(uploaded, encoding="latin1", dtype=str).fillna("")
    except Exception as exc:
        raise ValueError(f"No se pudo leer el CSV: {exc}") from exc

    aliases = {
        "empresa": ["empresa", "razon social", "razón social", "company", "nombre empresa"],
        "correo": ["correo", "email", "e-mail", "correo electronico", "correo electrónico"],
        "contacto": ["contacto", "nombre", "contact name", "persona"],
        "fuente": ["fuente", "source", "origen del correo"],
        "autorizado": ["autorizado", "consentimiento", "permiso", "authorization"],
    }
    normalized = {str(c).strip().casefold(): c for c in frame.columns}
    mapping = {
        key: next((normalized[name] for name in names if name in normalized), None)
        for key, names in aliases.items()
    }
    missing = [key for key, column in mapping.items() if column is None]
    if missing:
        raise ValueError("Faltan columnas obligatorias: " + ", ".join(missing))

    result = pd.DataFrame({
        key: frame[column].astype(str).str.strip()
        for key, column in mapping.items()
    })
    result["correo"] = result["correo"].str.lower()
    result["correo_valido"] = result["correo"].map(
        lambda value: bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value))
    )
    result["autorizado"] = result["autorizado"].str.upper().isin(_TRUE)
    result["apto"] = (
        result["correo_valido"]
        & result["autorizado"]
        & result["fuente"].ne("")
    )
    return result.drop_duplicates(subset=["correo"]).reset_index(drop=True)


def _initialize_store(mail_config):
    """Initialize Neon using the same DATABASE_URL setting as Radar."""
    try:
        database_url = st.secrets.get("DATABASE_URL", "")
    except Exception:
        database_url = ""
    if database_url and not os.getenv("DATABASE_URL"):
        os.environ["DATABASE_URL"] = str(database_url)

    ensure_schema()
    workspace_id = mail_config["workspace_id"]
    contacts = pd.DataFrame(list_contacts(workspace_id), columns=_CONTACT_COLUMNS)
    draft = get_latest_draft(workspace_id)
    return contacts, draft, bool(os.getenv("DATABASE_URL"))


def render_mailing_ui(result_df=None, metrics=None, config=None):
    st.markdown("### Mailing · Activación comercial")
    st.caption(
        "Prospección empresarial: localización de correos públicos, trazabilidad y campañas "
        "revisadas desde Microsoft 365."
    )

    if isinstance(result_df, pd.DataFrame) and not result_df.empty:
        candidates = result_df
        if "Candidato_Comercial" in candidates.columns:
            candidates = candidates[candidates["Candidato_Comercial"].fillna(False)]
        st.metric("Candidatos comerciales en la corrida activa", f"{len(candidates):,}")
        if not candidates.empty:
            st.download_button(
                "Exportar candidatos de CONSEDE (CSV)",
                candidates.to_csv(index=False).encode("utf-8-sig"),
                "concede_candidatos_para_activacion.csv",
                "text/csv",
            )
        st.caption(
            "La exportación conserva la fuente de cada registro para revisión comercial y trazabilidad."
        )

    mail_config, missing = read_mail_config(st.secrets)
    workspace_id = mail_config["workspace_id"]
    storage_error = None
    persistent_neon = False

    if not st.session_state.get("concede_mail_store_loaded", False):
        try:
            contacts, draft, persistent_neon = _initialize_store(mail_config)
            st.session_state["concede_mail_contacts"] = contacts
            st.session_state["concede_mail_draft"] = draft
            st.session_state["concede_mail_store_loaded"] = True
        except Exception as exc:
            storage_error = str(exc)
            st.session_state["concede_mail_contacts"] = pd.DataFrame(columns=_CONTACT_COLUMNS)
            st.session_state["concede_mail_draft"] = None
            st.session_state["concede_mail_store_loaded"] = False
    else:
        persistent_neon = bool(os.getenv("DATABASE_URL")) and bool(
            st.session_state.get("concede_mail_store_loaded", False)
        )

    if storage_error:
        st.error(
            "No se pudo inicializar la persistencia de Mailing. "
            "No se guardarán contactos ni borradores: " + storage_error
        )
    elif not persistent_neon:
        st.warning(
            "Neon no está configurado mediante DATABASE_URL. La base local de esta "
            "instancia no garantiza persistencia compartida entre despliegues."
        )
    else:
        st.caption(f"Persistencia Neon activa · Workspace: {workspace_id}")

    if "concede_mail_contacts" not in st.session_state:
        st.session_state["concede_mail_contacts"] = pd.DataFrame(columns=_CONTACT_COLUMNS)
    if "concede_mail_draft" not in st.session_state:
        st.session_state["concede_mail_draft"] = None

    contacts_tab, enrichment_tab, campaign_tab, m365_tab, send_tab = st.tabs(
        ["Contactos", "Enriquecimiento DENUE", "Campañas", "Microsoft 365", "Aprobación y envío"]
    )

    with contacts_tab:
        st.markdown("**Base compartida de contactos y prospectos**")
        st.write(
            "Importa contactos propios o incorpora prospectos con correo empresarial "
            "publicado y fuente verificable. La selección para campaña requiere revisión "
            "del responsable y aprobación expresa del envío."
        )
        sample = pd.DataFrame([{
            "empresa": "Empresa ejemplo",
            "correo": "contacto@empresa.com",
            "contacto": "Nombre del contacto",
            "fuente": "URL o referencia de origen",
            "autorizado": "SI",
        }])
        st.download_button(
            "Descargar plantilla CSV",
            sample.to_csv(index=False).encode("utf-8-sig"),
            "plantilla_contactos_concede.csv",
            "text/csv",
        )
        upload = st.file_uploader(
            "Importar contactos (CSV)", type=["csv"], key="concede_mail_contacts_upload"
        )
        if upload is not None and st.button(
            "Validar e importar contactos", type="primary", disabled=not persistent_neon
        ):
            try:
                parsed = _read_contacts(upload)
                upsert_contacts(workspace_id, parsed.to_dict("records"))
                st.session_state["concede_mail_contacts"] = pd.DataFrame(
                    list_contacts(workspace_id), columns=_CONTACT_COLUMNS
                )
                st.success(
                    f"Contactos guardados: {len(parsed):,} · "
                    f"aptos para campaña: {int(parsed['apto'].sum()):,}"
                )
            except Exception as exc:
                st.error(f"No se guardaron los contactos: {exc}")

        contacts = st.session_state["concede_mail_contacts"]
        if not contacts.empty:
            st.dataframe(
                contacts[["empresa", "correo", "contacto", "fuente", "correo_valido", "apto"]],
                use_container_width=True,
                hide_index=True,
            )
            st.caption(
                "Los contactos no aptos se conservan para corrección, pero no "
                "pueden seleccionarse para envío."
            )

    with enrichment_tab:
        st.markdown("**Localización de correos y canales empresariales desde la ficha oficial DENUE**")
        st.write(
            "La consulta recupera los datos empresariales publicados por INEGI. Si la ficha no contiene correo, "
            "Mailing revisa el sitio oficial y guarda cada correo localizado con su URL de origen."
        )
        st.caption("Fuente oficial: https://www.inegi.org.mx/servicios/api-denue/")
        # DENUE and the INEGI Indicators API are distinct services. Never
        # reuse a generic [mailing].token: it may belong to another INEGI API.
        # Accept only an explicitly named top-level or [denue] secret.
        denue_token = ""
        denue_token_source = ""
        denue_secret_error = ""
        secret_key_names = []
        nested_denue_key_names = []
        nested_mailing_key_names = []
        mailing_generic_token_present = False
        try:
            secret_values = dict(st.secrets)
            secret_key_names = sorted(str(key) for key in secret_values.keys())
            raw_token = secret_values.get("DENUE_API_TOKEN", "")
            if raw_token:
                denue_token = str(raw_token).strip()
                denue_token_source = "DENUE_API_TOKEN"
            else:
                section = secret_values.get("denue", {})
                if hasattr(section, "keys"):
                    nested_denue_key_names = sorted(str(key) for key in section.keys())
                    raw_token = (
                        section.get("DENUE_API_TOKEN", "")
                        or section.get("denue_api_token", "")
                        or section.get("api_token", "")
                        or section.get("token", "")
                    )
                    if raw_token:
                        denue_token = str(raw_token).strip()
                        denue_token_source = "[denue] token"
                mailing_section = secret_values.get("mailing", {})
                if hasattr(mailing_section, "keys"):
                    nested_mailing_key_names = sorted(str(key) for key in mailing_section.keys())
                    mailing_generic_token_present = bool(mailing_section.get("token", ""))
        except Exception as exc:
            denue_secret_error = type(exc).__name__

        if denue_token:
            st.success(f"Token DENUE configurado en Secrets ({denue_token_source}). La clave no se muestra.")
        elif mailing_generic_token_present:
            st.error(
                "Se detectó [mailing].token, pero no se utilizará para DENUE: "
                "puede pertenecer a otra API de INEGI. Configura una clave específica "
                "en DENUE_API_TOKEN o en [denue].api_token."
            )
        else:
            st.warning(
                "Falta una clave específica para la API DENUE. Configura "
                "DENUE_API_TOKEN o [denue].api_token en los Secrets de esta aplicación."
            )
            st.code('DENUE_API_TOKEN = "TOKEN_ESPECIFICO_DENUE"', language="toml")
            st.caption(
                "Usa una clave emitida para la API DENUE; no reutilices la clave de la API de Indicadores. "
                "No compartas el token ni lo guardes en GitHub."
            )
            if denue_secret_error:
                st.caption(f"Streamlit no pudo leer Secrets ({denue_secret_error}). Revisa el formato TOML.")
            elif secret_key_names:
                st.caption("Claves de Secrets visibles para esta app (solo nombres, nunca valores): " + ", ".join(secret_key_names))
                if "denue" in secret_values:
                    st.caption("Claves dentro de [denue]: " + (", ".join(nested_denue_key_names) or "ninguna"))
                if "mailing" in secret_values:
                    st.caption("Claves dentro de [mailing]: " + (", ".join(nested_mailing_key_names) or "ninguna"))

        if not persistent_neon:
            st.warning("El enriquecimiento queda bloqueado hasta confirmar persistencia Neon activa.")
        candidate_rows = pd.DataFrame()
        if isinstance(result_df, pd.DataFrame) and not result_df.empty:
            # Enrichment is a data-acquisition step, not a commercial-score gate.
            # Keep every row with a real DENUE establishment ID; prioritize
            # commercial candidates and higher Score V3 without excluding others.
            candidate_rows = result_df.copy()
            id_col = next(
                (
                    c for c in candidate_rows.columns
                    if str(c).strip().casefold().replace(" ", "_")
                    in {"id", "id_establecimiento", "id_denue", "denue_id"}
                ),
                None,
            )
            name_col = next(
                (
                    c for c in candidate_rows.columns
                    if str(c).strip().casefold().replace(" ", "_")
                    in {"nom_estab", "nombre", "empresa", "nombre_establecimiento"}
                ),
                None,
            )
            entity_col = next(
                (
                    c for c in candidate_rows.columns
                    if str(c).strip().casefold().replace(" ", "_")
                    in {"entidad", "estado", "nombre_entidad"}
                ),
                None,
            )
            municipality_col = next(
                (
                    c for c in candidate_rows.columns
                    if str(c).strip().casefold().replace(" ", "_")
                    in {"municipio", "nombre_municipio"}
                ),
                None,
            )
            score_col = "Score_V3" if "Score_V3" in candidate_rows.columns else None
            if id_col:
                candidate_rows[id_col] = candidate_rows[id_col].astype(str).str.strip()
                candidate_rows = candidate_rows[candidate_rows[id_col].str.fullmatch(r"\d+", na=False)]
                sort_cols = []
                ascending = []
                if "Candidato_Comercial" in candidate_rows.columns:
                    candidate_rows["_prioridad_enriquecimiento"] = candidate_rows["Candidato_Comercial"].fillna(False).astype(bool)
                    sort_cols.append("_prioridad_enriquecimiento")
                    ascending.append(False)
                if score_col:
                    sort_cols.append(score_col)
                    ascending.append(False)
                if sort_cols:
                    candidate_rows = candidate_rows.sort_values(sort_cols, ascending=ascending)
                candidate_rows = candidate_rows.drop_duplicates(subset=[id_col]).head(100)
                st.caption(
                    f"{len(candidate_rows):,} establecimientos con ID DENUE disponibles. "
                    "Se priorizan candidatos comerciales y Score V3, sin excluir otros registros."
                )
                options = {}
                for _, row in candidate_rows.iterrows():
                    label_name = str(row.get(name_col, "Establecimiento")) if name_col else "Establecimiento"
                    options[f"{label_name} · DENUE {row[id_col]}"] = row[id_col]
                selected_labels = st.multiselect(
                    "Selecciona establecimientos para consultar su ficha (máximo 25 por corrida)",
                    list(options),
                    key="concede_denue_selected",
                )
                if len(selected_labels) > 25:
                    st.warning("Selecciona como máximo 25 establecimientos por consulta.")
                if st.button(
                    "Consultar fichas oficiales INEGI",
                    type="primary",
                    disabled=(not denue_token or not persistent_neon or not selected_labels or len(selected_labels) > 25),
                ):
                    found = []
                    failures = []
                    progress = st.progress(0)
                    for index, label in enumerate(selected_labels, start=1):
                        denue_id = options[label]
                        source_row = candidate_rows.loc[candidate_rows[id_col].eq(denue_id)].iloc[0]
                        source_name = (
                            str(source_row.get(name_col, "")).strip() if name_col else label.split(" · DENUE ")[0]
                        )
                        source_entity = (
                            str(source_row.get(entity_col, "")).strip() if entity_col else ""
                        )
                        source_municipality = (
                            str(source_row.get(municipality_col, "")).strip() if municipality_col else ""
                        )
                        try:
                            record = fetch_denue_ficha(
                                denue_id,
                                denue_token,
                                establishment_name=source_name,
                                entity=source_entity,
                                municipality=source_municipality,
                            )
                            record["empresa"] = record["empresa"] or source_name
                            public_emails = []
                            if record.get("correo"):
                                public_emails.append({
                                    "correo": record["correo"],
                                    "fuente": record.get("fuente", "https://www.inegi.org.mx/servicios/api-denue/"),
                                    "tipo_fuente": "INEGI_DENUE_FICHA",
                                })
                            elif record.get("sitio_web"):
                                public_emails = find_public_business_emails(record["sitio_web"])
                            record["correos_publicos"] = public_emails
                            found.append(record)
                        except DenueEnrichmentError as exc:
                            failures.append(f"{denue_id}: {exc}")
                        progress.progress(index / len(selected_labels))
                    if found:
                        try:
                            saved = upsert_enrichment_records(workspace_id, found)
                            email_rows = []
                            for record in found:
                                for email_record in record.get("correos_publicos", []):
                                    email_rows.append({
                                        **email_record,
                                        "denue_id": record["denue_id"],
                                        "empresa": record.get("empresa", ""),
                                    })
                            saved_emails = upsert_public_emails(workspace_id, email_rows) if email_rows else 0
                            st.success(
                                f"Fichas guardadas en Neon: {saved:,} · "
                                f"correos públicos localizados: {saved_emails:,}."
                            )
                        except Exception as exc:
                            st.error(f"Las consultas se realizaron, pero no se guardaron en Neon: {exc}")
                    if failures:
                        st.warning("Consultas con incidencias: " + " · ".join(failures[:10]))
            else:
                st.info("La base activa no contiene la columna Id de establecimiento DENUE. No se harán búsquedas por nombre para evitar asociar fichas equivocadas.")
        else:
            st.info("Ejecuta primero una corrida con la base DENUE para seleccionar prospectos.")
        try:
            enriched = pd.DataFrame(list_enrichment_records(workspace_id)) if persistent_neon else pd.DataFrame()
        except Exception as exc:
            enriched = pd.DataFrame()
            st.error(f"No se pudo consultar el historial de enriquecimiento en Neon: {exc}")
        if not enriched.empty:
            st.markdown("**Historial de enriquecimiento**")
            st.dataframe(enriched, use_container_width=True, hide_index=True)
            public_emails = pd.DataFrame(list_public_emails(workspace_id)) if persistent_neon else pd.DataFrame()
            if not public_emails.empty:
                st.markdown("**Correos empresariales públicos localizados**")
                st.caption("Cada correo conserva la página exacta donde fue publicado. Revisa la pertinencia del contacto antes de incorporarlo a una campaña.")
                st.dataframe(public_emails, use_container_width=True, hide_index=True)
                st.download_button(
                    "Exportar directorio de correos públicos (CSV)",
                    public_emails.to_csv(index=False).encode("utf-8-sig"),
                    "concede_directorio_correos_publicos.csv",
                    "text/csv",
                )
                if st.button("Incorporar correos públicos a la base de prospección", type="primary", disabled=not persistent_neon):
                    prospects = []
                    for row in public_emails.to_dict("records"):
                        email = str(row.get("correo", "")).strip().lower()
                        valid = bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email))
                        if valid:
                            prospects.append({
                                "empresa": row.get("empresa", ""),
                                "correo": email,
                                "contacto": "",
                                "fuente": row.get("fuente", ""),
                                "autorizado": False,
                                "correo_valido": True,
                                "apto": True,
                            })
                    if prospects:
                        saved_contacts = upsert_contacts(workspace_id, prospects)
                        st.session_state["concede_mail_contacts"] = pd.DataFrame(
                            list_contacts(workspace_id), columns=_CONTACT_COLUMNS
                        )
                        st.success(f"Prospectos incorporados a la base: {saved_contacts:,}. Ya pueden seleccionarse para preparar una campaña.")
                    else:
                        st.info("No hay correos válidos para incorporar.")
                st.caption("La publicación permite consultar y documentar el correo. La incorporación es una decisión manual; revisa pertinencia, exclusiones y reglas aplicables antes de aprobar cualquier campaña.")
            else:
                st.info("Todavía no hay correos públicos localizados. Al consultar fichas, Mailing revisará también las páginas de contacto de los sitios empresariales disponibles.")


    with campaign_tab:
        contacts = st.session_state["concede_mail_contacts"]
        if contacts.empty or not contacts["apto"].any():
            st.info(
                "Primero importa contactos o incorpora prospectos desde el directorio "
                "de correos empresariales públicos."
            )
        else:
            eligible = contacts[contacts["apto"]]
            options = {
                f"{row.empresa} · {row.correo}": row.correo
                for row in eligible.itertuples(index=False)
            }
            selected = st.multiselect("Destinatarios", list(options), key="concede_mail_selected")
            campaign_name = st.text_input(
                "Nombre de campaña",
                "CONSEDE · Activación comercial",
                key="concede_mail_campaign_name",
            )
            subject = st.text_input("Asunto", key="concede_mail_subject")
            body = st.text_area("Mensaje", height=230, key="concede_mail_body")
            st.caption("Textos alternos opcionales: solo se usan cuando la plantilla incluye la variable correspondiente y el contacto no tiene ese dato.")
            alternate_name = st.text_input(
                "Texto alterno para {{nombre}}",
                key="concede_mail_alternate_name",
                placeholder="Ej. equipo de compras",
            )
            alternate_company = st.text_input(
                "Texto alterno para {{empresa}}",
                key="concede_mail_alternate_company",
                placeholder="Ej. su organización",
            )
            if selected:
                selected_rows = eligible[
                    eligible["correo"].isin([options[item] for item in selected])
                ]
                st.markdown("**Destinatarios seleccionados**")
                st.dataframe(
                    selected_rows[["empresa", "contacto", "correo", "fuente"]],
                    use_container_width=True,
                    hide_index=True,
                )
            if st.button("Guardar borrador", type="primary", disabled=not persistent_neon):
                if not selected:
                    st.error("Selecciona al menos un destinatario.")
                elif not subject.strip() or not body.strip():
                    st.error("El asunto y el mensaje son obligatorios.")
                else:
                    draft = {
                        "id": str(uuid.uuid4()),
                        "name": campaign_name.strip(),
                        "subject": subject.strip(),
                        "body": body.strip(),
                        "recipients": [options[item] for item in selected],
                        "alternates": {
                            "nombre": alternate_name.strip(),
                            "empresa": alternate_company.strip(),
                        },
                    }
                    try:
                        save_draft(workspace_id, draft)
                        st.session_state["concede_mail_draft"] = draft
                        st.success("Borrador guardado en Neon. No se ha enviado ningún correo.")
                    except Exception as exc:
                        st.error(f"No se pudo guardar el borrador: {exc}")

        draft = st.session_state.get("concede_mail_draft")
        if draft:
            st.info(f"Borrador actual: {draft['name']} · {len(draft['recipients'])} destinatario(s)")

    with m365_tab:
        st.markdown("**Buzón institucional autorizado**")
        st.write(f"Remitente permitido: **{APPROVED_SENDER_MAILBOX}**")

        with st.expander("Diagnóstico de configuración (sin secretos)"):
            diagnostics = describe_mail_config(mail_config)
            st.json(diagnostics)
            if diagnostics["secret_looks_like_guid"]:
                st.warning(
                    "El valor configurado parece un Secret ID, no el Value. "
                    "No se muestra ningún carácter del secreto."
                )
            if st.button("Verificar credenciales de la aplicación", key="concede_verify_app_credentials"):
                with st.spinner("Validando tenant, client_id y secreto con Microsoft Entra…"):
                    verification = verify_app_credentials(mail_config)
                if verification["ok"]:
                    st.success("Entra aceptó tenant, client_id y secreto.")
                else:
                    aadsts = verification.get("aadsts") or "código no disponible"
                    st.error(f"Entra rechazó las credenciales: {aadsts}.")
                    if diagnostics["secret_looks_like_guid"]:
                        st.warning(
                            "El valor configurado parece un Secret ID, no el Value."
                        )
                    st.caption(verification.get("error", ""))

        if missing:
            st.warning("Falta configurar en Streamlit Secrets: " + ", ".join(missing))
            st.code(
                '[mailing]\ntenant_id = "..."\nclient_id = "..."\n'
                'client_secret = "..."\nsender_mailbox = "comercial2@consedesoluciones.com"\n'
                'workspace_id = "consede"',
                language="toml",
            )
        else:
            render_mail_auth(mail_config)

    with send_tab:
        draft = st.session_state.get("concede_mail_draft")
        sender = APPROVED_SENDER_MAILBOX
        settings = get_sender_settings(workspace_id, sender) if persistent_neon else {
            "daily_cap": 50, "min_interval_seconds": 15, "paused": True,
            "legal_footer": "", "legal_approved": False
        }
        st.markdown("**Política de envío por buzón**")
        st.caption(f"Remitente: {sender} · Tope configurado: {settings['daily_cap']} en ventana móvil de 24 horas.")
        with st.expander("Configuración del remitente y pie legal"):
            with st.form("concede_sender_settings_form"):
                cap_value = st.number_input("Tope diario del buzón", min_value=1, max_value=200, value=int(settings["daily_cap"]), step=1)
                interval_value = st.number_input("Pausa entre correos (segundos)", min_value=15, max_value=3600, value=max(15, int(settings["min_interval_seconds"])), step=5)
                footer_value = st.text_area("Pie legal aprobado", value=settings.get("legal_footer", ""), height=120)
                legal_ok = st.checkbox("Confirmo que el pie legal contiene los datos reales y fue revisado jurídicamente.", value=bool(settings.get("legal_approved", False)))
                internal_test_enabled = st.checkbox("Modo de prueba interna (solo destinatarios autorizados)", value=bool(get_internal_test_allowlist(workspace_id, sender)))
                internal_test_recipients = st.text_area("Lista de correos internos autorizados por César (uno por línea)", value="\n".join(get_internal_test_allowlist(workspace_id, sender)))
                paused_value = st.checkbox("Pausar este buzón", value=bool(settings.get("paused", False)))
                save_sender = st.form_submit_button("Guardar configuración del buzón")
            if save_sender:
                try:
                    set_sender_settings(workspace_id, sender, int(cap_value), int(interval_value), paused_value, footer_value, legal_ok)
                    set_internal_test_allowlist(workspace_id, sender, internal_test_recipients.splitlines() if internal_test_enabled else [])
                    st.success("Configuración del buzón guardada.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"No se pudo guardar la configuración: {exc}")
        if draft:
            st.markdown(f"**{draft['name']}**")
            st.write(f"Destinatarios: {len(draft['recipients'])}")
            contacts_df = st.session_state["concede_mail_contacts"]
            selected_rows = contacts_df[contacts_df["correo"].isin(draft["recipients"])]
            st.dataframe(selected_rows[["empresa", "contacto", "correo", "fuente"]], use_container_width=True, hide_index=True)
            preview = selected_rows.head(3).copy()
            if not preview.empty:
                from mailing_queue import personalize
                preview["mensaje"] = preview.apply(
                    lambda row: personalize(
                        draft["body"],
                        str(row.get("contacto") or "").strip() or (draft.get("alternates", {}) or {}).get("nombre", ""),
                        str(row.get("empresa") or "").strip() or (draft.get("alternates", {}) or {}).get("empresa", ""),
                    ) or "OMITIDO_NO_APTO · faltan datos de personalización",
                    axis=1,
                )
                st.markdown("**Vista previa personalizada**")
                st.dataframe(preview[["correo", "mensaje"]], use_container_width=True, hide_index=True)
            approved = st.checkbox(
                "Apruebo el contenido y la lista para preparar la cola.",
                key=f"concede_mail_explicit_approval_{draft['id']}",
            )
            if st.button("Verificar correos y preparar cola", type="primary", disabled=(not approved or not persistent_neon)):
                try:
                    checks = verify_email_list(draft["recipients"])
                    save_email_checks(workspace_id, [
                        {"email": x["email"], "check_type": "MX", "result": x["result"], "source": x["reason"]}
                        for x in checks
                    ])
                    bad = [x for x in checks if not x["valid"]]
                    bad_emails = {x["email"] for x in bad}
                    suppressed = [e for e in draft["recipients"] if is_suppressed(workspace_id, e)]
                    allowed, blocked = validate_campaign_recipients(workspace_id, draft["recipients"])
                    excluded = [(x["email"], x["reason"]) for x in bad]
                    excluded += [(e, "SUPRIMIDO") for e in suppressed]
                    excluded += [(e, "SIN AUTORIZACIÓN / NO APTO") for e in blocked]
                    valid_emails = [e for e in allowed if e not in bad_emails and e not in suppressed]
                    internal_test_mode = not bool(settings.get("legal_approved")) and bool(get_internal_test_allowlist(workspace_id, sender))
                    if valid_emails:
                        valid_draft = {**draft, "recipients": valid_emails}
                        inserted = enqueue_campaign(workspace_id, sender, valid_draft, contacts_df.to_dict("records"), internal_test=internal_test_mode)
                        st.success(f"Cola preparada: {inserted} destinatario(s) válido(s).")
                    else:
                        st.warning("No hay destinatarios válidos para encolar.")
                    if excluded:
                        st.markdown("**Destinatarios excluidos y motivo**")
                        st.dataframe(pd.DataFrame(excluded, columns=["correo", "motivo"]), use_container_width=True, hide_index=True)
                except Exception as exc:
                    st.error(f"No se pudo verificar o preparar la cola: {exc}")
        else:
            st.info("No hay un borrador listo para aprobación.")

        st.divider()
        st.markdown("**Lista de bajas**")
        with st.form("concede_mailing_suppression_form"):
            suppression_email = st.text_input("Correo a excluir")
            suppression_reason = st.selectbox("Motivo", ["BAJA_SOLICITADA", "REBOTE_PERMANENTE", "EXCLUSION_ADMINISTRATIVA"])
            suppression_source = st.text_input("Fuente / nota")
            suppression_submit = st.form_submit_button("Registrar baja")
        if suppression_submit:
            try:
                add_suppression(workspace_id, suppression_email, suppression_reason, suppression_source)
                st.success("Dirección agregada a la lista de supresión.")
            except Exception as exc:
                st.error(f"No se pudo registrar la baja: {exc}")
        suppressions = list_suppressions(workspace_id) if persistent_neon else []
        if suppressions:
            st.dataframe(pd.DataFrame(suppressions), use_container_width=True, hide_index=True)

        st.divider()
        st.markdown("**Cola y ejecución**")
        if persistent_neon:
            mark_interrupted_deliveries_for_review(workspace_id, sender)
        deliveries = list_deliveries(workspace_id) if persistent_neon else []
        if deliveries:
            st.dataframe(pd.DataFrame(deliveries), use_container_width=True, hide_index=True)
            accepted_24h = count_sender_accepted_24h(workspace_id, sender) if persistent_neon else 0
            remaining = remaining_daily_quota(settings["daily_cap"], accepted_24h)
            st.metric("Cupo restante del buzón (24 horas)", remaining)
            token = st.session_state.get("concede_mail_access_token")
            if not token:
                st.info("Conecta Microsoft 365 antes de iniciar el lote.")
            if not settings.get("legal_approved", False):
                st.warning("Envíos externos bloqueados: el pie legal real todavía no está aprobado.")
            if st.button(
                "Enviar lote de hoy", type="primary",
                disabled=(not token or not persistent_neon or settings.get("paused", False)
                          or (not settings.get("legal_approved", False) and not get_internal_test_allowlist(workspace_id, sender)) or remaining <= 0
                          or not within_send_window()),
            ):
                progress = st.progress(0)
                status = st.empty()
                sent = 0
                try:
                    while sent < remaining:
                        item = next_pending_delivery(workspace_id, sender)
                        if not item:
                            break
                        try:
                            if not within_send_window():
                                finish_delivery(workspace_id, item["delivery_id"], "PENDIENTE", None, "OUTSIDE_WINDOW", "Fuera de la ventana de envío.")
                                break
                            if not settings.get("legal_approved", False) and item["email"] not in get_internal_test_allowlist(workspace_id, sender):
                                finish_delivery(workspace_id, item["delivery_id"], "OMITIDO_NO_APTO", None, "OUTSIDE_INTERNAL_ALLOWLIST", "Fuera de la lista de prueba interna autorizada.")
                                continue
                            if is_suppressed(workspace_id, item["email"]):
                                finish_delivery(workspace_id, item["delivery_id"], "OMITIDO_BAJA")
                                continue
                            allowed, blocked = validate_campaign_recipients(workspace_id, [item["email"]])
                            if blocked or not allowed:
                                finish_delivery(workspace_id, item["delivery_id"], "OMITIDO_NO_APTO")
                                continue
                            send_single_graph_mail(mail_config, item["email"], item["subject"], item["body"], access_token=token)
                            finish_delivery(workspace_id, item["delivery_id"], "ACEPTADO", 202)
                            sent += 1
                            status.info(f"Aceptado por Microsoft: {sent} · {item['email']}")
                            progress.progress(min(1.0, sent / max(1, remaining)))
                            if sent < remaining:
                                sleep(settings["min_interval_seconds"])
                        except MailDeliveryError as exc:
                            message = str(exc)
                            if "HTTP 429" in message:
                                retry_after = message.split("Retry-After:", 1)[-1].strip() if "Retry-After:" in message else "no indicado"
                                defer_delivery(workspace_id, item["delivery_id"], "Retry-After: " + retry_after)
                            elif "HTTP 401" in message or "HTTP 403" in message:
                                finish_delivery(workspace_id, item["delivery_id"], "FALLIDO", None, "AUTH_OR_POLICY", message)
                            else:
                                finish_delivery(workspace_id, item["delivery_id"], "REVISAR", None, "UNCERTAIN", message)
                            break
                    st.success(f"Lote finalizado. Mensajes aceptados por Microsoft: {sent}.")
                except Exception as exc:
                    st.error(f"El lote se detuvo por una incidencia: {exc}")
            st.caption("Mantén esta pestaña abierta. Cualquier clic durante el lote puede interrumpirlo; los resultados dudosos quedan en REVISAR y nunca se reenvían automáticamente.")
        else:
            st.info("Todavía no hay destinatarios en la cola.")
