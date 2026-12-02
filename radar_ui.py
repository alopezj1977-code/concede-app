"""CONCEDE AAA RADAR UI: isolated from V3 scoring and pipeline."""
from __future__ import annotations
from pathlib import Path

import pandas as pd
import streamlit as st

from radar_store import create_company, get_or_create_company, add_signal, review_signal, get_company_dossier, get_run_summary, connect, link_company_denue
from radar_logic import fetch_official_page, hypothesis_from_text, get_tavily_api_key
from radar_batch import run_batch, RadarProviderError, RULE_VERSION as BATCH_RULE_VERSION
import os
from core import identify_columns

# Streamlit secrets are not automatically exported as environment variables.
# Load Radar's required credentials into this process without printing values.
for _secret_name in ("DATABASE_URL", "TAVILY_API_KEY"):
    if not os.getenv(_secret_name, "").strip():
        try:
            _secret_value = st.secrets.get(_secret_name, "")
            if _secret_value:
                os.environ[_secret_name] = str(_secret_value).strip()
        except Exception:
            pass


ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "concede_radar.sqlite3"
RULE_VERSION = "RADAR-0.1.0"
SOURCE_CATALOG = {
    "Nuevo León — anuncio oficial de inversión Munters": {
        "url": "https://www.nl.gob.mx/es/boletines/inaugura-munters-su-segunda-planta-en-nuevo-leon-y-refuerza-inversion-industrial-de",
        "type": "INV-EXPANSION", "domain": "www.nl.gob.mx", "state": 'Nuevo León',
        "note": "Fuente oficial estatal; verificar fecha y contenido al consultar."
    },
    "Veracruz — anuncio oficial proyecto energético URSUS": {
        "url": "https://www.veracruz.gob.mx/2026/07/13/confianza-en-veracruz-atrae-proyecto-energetico-de-mas-de-2-mil-millones-de-dolares/",
        "type": "INV-EXPANSION", "domain": "www.veracruz.gob.mx", "state": 'Veracruz',
        "note": "Anuncio de proyecto; distinguir inversión prevista de operación confirmada."
    },
    "Nuevo León — catálogo oficial de nuevas inversiones": {
        "url": "https://www.nl.gob.mx/es/publicaciones/nuevas-inversiones-en-nuevo-leon",
        "type": "INV-EXPANSION", "domain": "www.nl.gob.mx", "state": 'Nuevo León',
        "note": "Catálogo; confirmar vigencia y fecha de cada registro."
    },
    "Veracruz — portal oficial de datos abiertos": {
        "url": "https://datos.veracruzmunicipio.gob.mx/dataset/licencias-de-construccion-a-dic-t4-2024",
        "type": "PERMISO-LICENCIA", "domain": "datos.veracruzmunicipio.gob.mx", "state": 'Veracruz',
        "note": "Dataset histórico de licencias; revisar periodo y columnas antes de inferir actividad actual."
    },
}


def _normalize_column(value):
    import re
    import unicodedata
    value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _company_columns(df):
    aliases = {
        "id": ["id", "denue_id", "codigo del establecimiento"],
        "name": ["nom_estab", "nombre establecimiento", "nombre del establecimiento", "nombre", "empresa", "establecimiento", "nombre comercial", "proveedor o contratista", "proveedor", "razon social", "raz_social"],
        "razon": ["raz_social", "razon social", "proveedor o contratista"],
        "rfc": ["rfc"],
        "state": ["entidad", "entidad fuente", "entidad canonica", "estado", "entidad federativa"],
        "municipality": ["municipio", "municipio fuente"],
        "activity": ["nombre_act", "actividad", "titulo del contrato", "titulo del expediente", "tipo de contratacion"],
        "contract_id": ["codigo del contrato", "numero de procedimiento", "codigo del expediente"],
        "contract_title": ["titulo del contrato", "titulo del expediente"],
    }
    norm = {_normalize_column(c): c for c in df.columns}
    found = {k: next((norm[_normalize_column(a)] for a in opts if _normalize_column(a) in norm), None) for k, opts in aliases.items()}
    # Reuse the canonical Motor V3 mapping when DENUE headers differ from Radar aliases.
    v3 = identify_columns(df)
    if not found.get("id"):
        found["id"] = v3.get("id")
    if not found.get("name"):
        found["name"] = v3.get("nom_estab") or v3.get("raz_social")
    if not found.get("razon"):
        found["razon"] = v3.get("raz_social")
    if not found.get("activity"):
        found["activity"] = v3.get("nombre_act")
    if not found.get("state"):
        found["state"] = v3.get("entidad")
    if not found.get("municipality"):
        found["municipality"] = v3.get("municipio")
    found["kind"] = "comprasmx_contracts" if found.get("rfc") and found.get("name") and found.get("contract_id") else "company_directory"
    return found


def _read_uploaded_csv(uploaded_file):
    """Read official Compras MX exports (Windows-1252) and standard UTF-8 CSVs."""
    import io
    raw = uploaded_file.getvalue()
    last_error = None
    for encoding in ("utf-8-sig", "cp1252", "latin1"):
        try:
            frame = pd.read_csv(io.BytesIO(raw), dtype=str, encoding=encoding, low_memory=False).fillna("")
            return frame, encoding
        except UnicodeDecodeError as exc:
            last_error = exc
    raise last_error or ValueError("No fue posible identificar la codificación del CSV.")


def _clean_value(value):
    """Normalize missing values without turning NaN/None into searchable company names."""
    if value is None or pd.isna(value):
        return ""
    value = str(value).strip()
    return "" if value.casefold() in {"", "nan", "none", "null", "nat", "<na>"} else value


def _is_true_flag(value):
    """Interpret the explicit V3 candidate flag; unknown/missing values fail closed."""
    if isinstance(value, bool):
        return value
    if pd.isna(value):
        return False
    return str(value).strip().casefold() in {"true", "1", "si", "sí", "yes", "y"}


def _active_v3_companies(result_df):
    """Return only explicit V3 commercial candidates; never fall back to the raw universe."""
    if not isinstance(result_df, pd.DataFrame) or result_df.empty:
        return pd.DataFrame()
    if "Candidato_Comercial" not in result_df.columns:
        return pd.DataFrame()
    frame = result_df.loc[result_df["Candidato_Comercial"].map(_is_true_flag)].copy()
    return frame.reset_index(drop=True)


def _unique_company_count(frame, columns):
    """Count unique valid establishments using the same fallback order as batching."""
    if frame is None or frame.empty:
        return 0
    keys = set()
    for _, row in frame.iterrows():
        denue_id = _clean_value(row.get(columns.get("id"))) if columns.get("id") else ""
        rfc = _clean_value(row.get(columns.get("rfc"))).upper() if columns.get("rfc") else ""
        name = _clean_value(row.get(columns.get("name"))) if columns.get("name") else ""
        if not name and columns.get("razon"):
            name = _clean_value(row.get(columns.get("razon")))
        key = ("DENUE:" + denue_id) if denue_id else (("RFC:" + rfc) if rfc else ("NAME:" + name.casefold() if name else ""))
        if key:
            keys.add(key)
    return len(keys)


def _batch_companies(frame, columns, limit):
    """Build a bounded batch from active V3 candidates; skip missing identities."""
    companies = []
    seen = set()
    for _, row in frame.iterrows():
        name = _clean_value(row.get(columns.get("name"))) if columns.get("name") else ""
        legal_name = _clean_value(row.get(columns.get("razon"))) if columns.get("razon") else ""
        name = name or legal_name
        if not name:
            continue
        rfc = _clean_value(row.get(columns.get("rfc"))).upper() if columns.get("rfc") else ""
        denue_id = _clean_value(row.get(columns.get("id"))) if columns.get("id") else ""
        # DENUE establishment ID is the strongest identity for this directory;
        # Compras MX is consolidated by RFC; otherwise use normalized business name.
        dedupe_key = ("DENUE:" + denue_id) if denue_id else (("RFC:" + rfc) if rfc else ("NAME:" + name.casefold()))
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        activity = _clean_value(row.get(columns.get("activity"))) if columns.get("activity") else ""
        contract_title = _clean_value(row.get(columns.get("contract_title"))) if columns.get("contract_title") else ""
        if columns.get("kind") == "comprasmx_contracts":
            activity = " | ".join(x for x in (contract_title, activity) if x)[:500]
        companies.append({
            "display_name": name, "legal_name": legal_name or name, "rfc": rfc,
            "denue_id": denue_id,
            "state": _clean_value(row.get(columns.get("state"))) if columns.get("state") else "",
            "municipality": _clean_value(row.get(columns.get("municipality"))) if columns.get("municipality") else "",
            "activity": activity,
            "contract_reference": _clean_value(row.get(columns.get("contract_id"))) if columns.get("contract_id") else "",
        })
        if len(companies) >= int(limit):
            break
    return companies


def _has_active_v3_run(result_df, metrics):
    """Require a real V3 run and prove the dataframe belongs to that exact run."""
    if not isinstance(result_df, pd.DataFrame) or result_df.empty:
        return False
    if not isinstance(metrics, dict):
        return False
    run_id = str(metrics.get("run_id") or "").strip()
    if not run_id or run_id.upper() in {"SIN-CORRIDA", "RUN-SIN-CORRIDA", "RUN-BATCH"}:
        return False
    if "Run_ID" not in result_df.columns or "Candidato_Comercial" not in result_df.columns:
        return False
    run_ids = result_df["Run_ID"].dropna().astype(str).str.strip().unique()
    return len(run_ids) == 1 and run_ids[0] == run_id


def render_radar_ui(result_df, metrics, config, source_name=None, selected_entities=None):
    st.markdown("## 🛰️ CONCEDE AAA RADAR")
    st.caption("Detección de señales públicas y expediente de evidencia. Radar no modifica el Score ni el pipeline de V3.")
    if not _has_active_v3_run(result_df, metrics):
        st.warning("Radar está en espera: no hay una corrida activa de CONSEDE V3 en esta sesión.")
        st.info("Para investigar Veracruz, primero carga su base DENUE, selecciona Veracruz como cobertura y ejecuta CONSEDE V3. Radar tomará exactamente ese resultado y su Run_ID. Los expedientes históricos permanecen conservados, pero no se mostrarán como si pertenecieran a una corrida nueva.")
        st.stop()
    if not os.getenv("DATABASE_URL", "").strip():
        st.error("Radar no está habilitado: falta la conexión compartida DATABASE_URL de Neon. No se utilizará SQLite local en la aplicación.")
        st.stop()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    active_run_id = str(metrics["run_id"]).strip()
    run_summary = get_run_summary(DB_PATH, active_run_id)
    company_count = run_summary["company_count"]
    signal_count = run_summary["signal_count"]
    pending_count = run_summary["pending_count"]
    m1,m2,m3 = st.columns(3)
    m1.metric("Expedientes con señales · corrida activa", company_count)
    m2.metric("Señales · corrida activa", signal_count)
    m3.metric("Pendientes · corrida activa", pending_count)
    st.caption(f"Run_ID activo: {active_run_id}. El histórico de otras corridas se conserva por separado.")
    if os.getenv("DATABASE_URL", "").strip():
        st.caption("Persistencia activa: Neon PostgreSQL.")
    else:
        st.warning("Radar está usando SQLite local porque DATABASE_URL no está configurada. Los registros no se comparten ni deben considerarse persistencia de producción.")
    tab_radar, tab_batch, tab_dossier, tab_review = st.tabs(["🔎 Radar / nuevas señales", "⚡ Investigación por lote", "📁 Expediente digital", "🧾 Validación humana"])

    with tab_radar:
        st.markdown("### 1. Detectar una señal en una fuente oficial")
        active_entities = {
            str(entity).strip().casefold()
            for entity in (selected_entities or [])
        }
        source_options = {
            label: source for label, source in SOURCE_CATALOG.items()
            if str(source.get("state", "")).strip().casefold() in active_entities
        }
        if source_options:
            src_label = st.selectbox("Fuente candidata", list(source_options.keys()))
            src = source_options[src_label]
        else:
            src_label = "sin_fuente"
            st.warning("No hay fuentes catalogadas para la cobertura P0.2 seleccionada. No se consultará una fuente de otra entidad.")
            src = {"note": "Sin fuentes compatibles con la cobertura activa.", "url": "", "domain": ""}
        st.caption(src["note"])
        st.text_input("URL de la fuente", value=src["url"], disabled=True, key=f"radar_source_url_{src_label}")
        if st.button("Consultar fuente oficial", key="radar_fetch_source", disabled=not bool(source_options)):
            try:
                fetched = fetch_official_page(src["url"], src["domain"])
                st.session_state["radar_fetched"] = {**fetched, "type": src["type"], "source_id": src_label}
                st.success("Página recuperada en vivo. Revisa el título y el extracto antes de guardarlos.")
            except Exception as exc:
                st.session_state.pop("radar_fetched", None)
                st.error(f"La consulta no pudo completarse: {type(exc).__name__}: {exc}. No se registró una señal como si hubiera sido recuperada.")
        fetched = st.session_state.get("radar_fetched")
        if fetched:
            st.write("**Título detectado:**", fetched["title"])
            st.text_area("Extracto recuperado (revisar antes de guardar)", fetched["snippet"], height=130, key="radar_fetched_snippet")
            with st.form("radar_save_fetched"):
                st.markdown("**Asociación empresarial (opcional si la identidad no está confirmada)**")
                display_name = st.text_input("Nombre de establecimiento / empresa", key="radar_company_name")
                state_code = st.selectbox("Entidad", ["No determinada", "Nuevo León", "Veracruz"], key="radar_state")
                municipality = st.text_input("Municipio (si se conoce)")
                source_status = st.selectbox("Estado de fuente", ["INSPECCIONADA", "ACCESIBLE"])
                submitted = st.form_submit_button("Guardar señal y expediente")
            if submitted:
                if not display_name.strip():
                    st.error("Para guardar la señal debes asociarla a una empresa o dejarla como señal regional sin empresa; en esta primera UI ingresa un nombre verificable del comunicado.")
                else:
                    cid, company_created = get_or_create_company(
                        DB_PATH, display_name,
                        state_code={"Nuevo León":"19","Veracruz":"30"}.get(state_code),
                        municipality=municipality or None,
                    )
                    snippet = st.session_state.get("radar_fetched_snippet", fetched["snippet"])
                    hyp, question = hypothesis_from_text(fetched["title"] + " " + snippet, fetched["type"])
                    from datetime import datetime
                    radar_run_id = (metrics or {}).get("run_id")
                    if not radar_run_id or radar_run_id == "RUN-SIN-CORRIDA":
                        radar_run_id = "RADAR-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                    sid = add_signal(DB_PATH, company_id=cid, source_id=fetched["source_id"], source_url=fetched["url"], signal_type=fetched["type"], title=fetched["title"], snippet=snippet, source_status=source_status, identity_status="PENDIENTE_REVISION", need_hypothesis=hyp, next_best_question=question, competition_status="INDETERMINADO", run_id=str(radar_run_id), rule_version=RULE_VERSION, payload={"v3_rule_version": config["motor"]["version"], "v3_source_name": source_name, "heuristic_not_llm": True, "state_label": state_code})
                    st.success(f"Señal guardada: {sid}. Hipótesis heurística marcada como no validada; Score_Impact = 0.")
                    st.session_state.pop("radar_fetched", None)
                    st.rerun()
        st.divider()
        st.markdown("### 2. Crear un expediente desde una empresa del universo actual")
        v3_companies = _active_v3_companies(result_df)
        cols = _company_columns(v3_companies) if not v3_companies.empty else {}
        if not v3_companies.empty and cols.get("name"):
            display = v3_companies.copy()
            display["_radar_name"] = display[cols["name"]].map(_clean_value)
            if cols.get("razon"):
                legal_names = display[cols["razon"]].map(_clean_value)
                display["_radar_name"] = display["_radar_name"].where(display["_radar_name"] != "", legal_names)
            display = display.loc[display["_radar_name"] != ""].copy().reset_index(drop=True)
            if not display.empty:
                id_col = cols.get("id")
                display["_radar_label"] = display.apply(
                    lambda row: (
                        f"{row['_radar_name']} · DENUE {_clean_value(row[id_col])}"
                        if id_col and _clean_value(row.get(id_col)) else row["_radar_name"]
                    ),
                    axis=1,
                )
                labels = display["_radar_label"].tolist()
                st.caption(f"Empresas elegibles en la corrida activa: {len(display):,}")
                selected_idx = st.selectbox(
                    "Empresa del resultado V3",
                    options=list(range(len(labels))),
                    format_func=lambda idx: labels[idx],
                    key="radar_v3_company",
                )
                row = display.iloc[int(selected_idx)]
                st.caption("El expediente conserva el identificador DENUE y el contexto de la corrida. Crear expediente no cambia la clasificación.")
                if st.button("Crear / abrir expediente de esta empresa", key="radar_create_from_v3"):
                    name = _clean_value(row.get("_radar_name"))
                    denue_id = _clean_value(row.get(cols.get("id"))) if cols.get("id") else ""
                    state = _clean_value(row.get(cols.get("state"))) if cols.get("state") else ""
                    municipality = _clean_value(row.get(cols.get("municipality"))) if cols.get("municipality") else ""
                    with connect(DB_PATH) as con:
                        existing = con.execute("SELECT company_id FROM companies WHERE denue_id=?", (denue_id,)).fetchone() if denue_id else None
                    cid = existing[0] if existing else create_company(
                        DB_PATH, name, denue_id=denue_id or None,
                        state_code=state or None, municipality=municipality or None,
                    )
                    st.session_state["radar_selected_company_id"] = cid
                    st.success(f"Expediente listo: {cid}")
            else:
                st.warning("La corrida V3 sí contiene candidatos, pero no hay nombres comerciales ni razones sociales válidas para crear expedientes.")
        else:
            st.info("La corrida activa no contiene empresas elegibles identificables. Radar no utilizará el universo bruto ni inventará nombres.")
        st.info("La interpretación que aparece es una heurística transparente, no una llamada a un LLM. La conexión a un proveedor de IA se incorpora después de validar credenciales y contrato de referencias.")

    with tab_batch:
        st.markdown("### Investigación automatizada por lote")
        st.caption("Busca señales públicas mediante proveedor externo. Los resultados son pistas por revisar, no necesidades confirmadas; no cambian Score ni categorías V3.")
        key = get_tavily_api_key()
        tavily_configurada = bool(key)
        if not tavily_configurada:
            st.warning("Requiere configurar el secreto TAVILY_API_KEY en Streamlit. No se ejecutarán búsquedas simuladas.")
        batch_df = _active_v3_companies(result_df)
        if batch_df is None or batch_df.empty:
            st.info("Ejecuta Motor V3 para alimentar la investigación. Radar utilizará el universo activo; no requiere volver a cargar el CSV.")
        else:
            try:
                batch_cols = _company_columns(batch_df)
                if not batch_cols.get("name"):
                    st.error("No identifiqué una columna de empresa/proveedor. Se aceptan bases AA/VALIDAR y exportaciones oficiales de Compras MX.")
                elif batch_cols.get("kind") == "comprasmx_contracts" and not batch_cols.get("rfc"):
                    st.error("La exportación de Compras MX debe incluir RFC y Proveedor o contratista.")
                else:
                    batch_kind = "Contratos / adjudicaciones de Compras MX" if batch_cols.get("kind") == "comprasmx_contracts" else "Directorio de empresas AA / VALIDAR"
                    st.caption(f"Universo activo de Motor V3 · {batch_kind} · Registros disponibles: {len(batch_df):,}.")
                    st.caption("Se consolidan empresas repetidas por RFC y se limita cada búsqueda a 20 empresas únicas del resultado activo.")
                    unique_count = _unique_company_count(batch_df, batch_cols)
                    n = min(20, unique_count)
                    if n == 0:
                        st.warning("El resultado V3 no contiene empresas elegibles con identidad válida para investigar.")
                    else:
                        limit = st.number_input("Empresas únicas a investigar en este lote", min_value=1, max_value=n, value=min(10,n), step=1, key="radar_batch_limit")
                        companies = _batch_companies(batch_df, batch_cols, int(limit))
                        preview = pd.DataFrame([{"Empresa / proveedor": c["display_name"], "RFC": c.get("rfc") or "No disponible", "Actividad / contrato": c.get("activity") or "No disponible", "Referencia": c.get("contract_reference") or c.get("denue_id") or "No disponible"} for c in companies])
                        st.dataframe(preview.head(5), use_container_width=True, hide_index=True)
                        if st.button("Buscar señales del lote", key="radar_batch_run", disabled=not companies or not tavily_configurada):
                            key = get_tavily_api_key()
                            if not key:
                                st.error("No se ejecutó la búsqueda: falta configurar TAVILY_API_KEY en los secretos de la aplicación.")
                            else:
                                companies = _batch_companies(batch_df, batch_cols, int(limit))
                                results = run_batch(companies, search_fn=lambda c: __import__("radar_batch").search_company_tavily(c, api_key=key), max_batch=20)
                                stored=0; duplicates=0; summary=[]
                                for item in results:
                                    co=item["company"]
                                    diag = item.get("diagnostics") or {}
                                    reasons = diag.get("discard_reasons") or {}
                                    reason_text = ", ".join(f"{k}: {v}" for k,v in reasons.items()) or ""
                                    summary.append({"Empresa":co["display_name"],"Estado":item["status"],"Resultados proveedor":item.get("raw_count",0),"Aceptadas":item["result_count"],"Descartadas":item.get("discarded_count",0),"URL inválida":diag.get("invalid_url_count",0),"Motivo de descarte":reason_text,"Error":item["error"] or ""})
                                    if item["status"] != "OK": continue
                                    denue_id=co.get("denue_id") or None
                                    cid, company_created = get_or_create_company(
                                        DB_PATH, co["display_name"], denue_id=denue_id,
                                        state_code=co.get("state") or None,
                                        municipality=co.get("municipality") or None,
                                    )
                                    for hit in item["results"]:
                                        _, created = add_signal(DB_PATH,company_id=cid,source_id=hit["source_id"],source_url=hit["source_url"],signal_type="NOTICIA-CORPORATIVA",title=hit["title"],snippet=hit["snippet"],published_at=hit.get("published_at"),source_status="LOCALIZADA",identity_status=hit["identity_status"],need_hypothesis=hit["need_hypothesis"],next_best_question=hit["next_best_question"],competition_status="INDETERMINADO",run_id=str(metrics.get("run_id","RUN-BATCH")),rule_version=BATCH_RULE_VERSION,payload={"search_query":hit["query"],"heuristic_not_llm":True,"score_impact":0.0,"company_identity_requires_review":True},return_created=True)
                                        if created:
                                            stored+=1
                                        else:
                                            duplicates+=1
                                st.session_state["radar_batch_summary"] = summary
                                total_raw = sum(int(x.get("raw_count",0)) for x in results)
                                total_accepted = sum(int(x.get("result_count",0)) for x in results)
                                total_discarded = sum(int(x.get("discarded_count",0)) for x in results)
                                total_errors = sum(1 for x in results if x["status"] == "ERROR")
                                st.success(f"Lote terminado. Proveedor: {total_raw} resultados; aceptadas: {total_accepted}; descartadas: {total_discarded}; errores: {total_errors}. Señales nuevas registradas: {stored}; duplicadas omitidas: {duplicates}. Score V3 no fue modificado.")
                                if total_raw == 0 and total_errors == 0:
                                    st.warning("Tavily no devolvió resultados para las empresas consultadas. Esto no se interpreta como ausencia de actividad comercial.")
                                elif total_raw > 0 and total_accepted == 0:
                                    st.warning("Tavily devolvió resultados, pero ninguno superó la validación. Revisa los motivos de descarte en la tabla; no se registraron como señales.")
                    if st.session_state.get("radar_batch_summary"):
                        st.dataframe(pd.DataFrame(st.session_state["radar_batch_summary"]), use_container_width=True, hide_index=True)
            except Exception as exc:
                st.error(f"No se pudo preparar el universo activo de Motor V3: {type(exc).__name__}: {exc}")

    with tab_dossier:
        show_all_history = st.checkbox("Incluir expedientes de corridas anteriores", value=False, key="radar_show_all_history")
        with connect(DB_PATH) as con:
            if show_all_history:
                companies = con.execute("SELECT * FROM companies ORDER BY created_at DESC").fetchall()
            else:
                companies = con.execute(
                    """SELECT DISTINCT c.* FROM companies c
                       INNER JOIN signals s ON s.company_id=c.company_id
                       WHERE s.run_id=? ORDER BY c.created_at DESC""",
                    (active_run_id,),
                ).fetchall()
        if not companies:
            st.info("Esta corrida todavía no tiene expedientes con señales. El histórico anterior permanece disponible al activar la opción de arriba.")
        else:
            options = {f"{c['display_name']} · {c['company_id'][:8]}": c['company_id'] for c in companies}
            chosen = st.selectbox("Expediente", list(options.keys()), key="radar_dossier_select")
            cid = options[chosen]
            dossier = get_company_dossier(DB_PATH, cid)
            co = dossier["company"]
            c1,c2,c3 = st.columns(3); c1.metric("Señales", dossier["signal_count"]); c2.metric("Impacto Score", f"{dossier['score_impact_total']:.1f}"); c3.metric("ID DENUE", co.get("denue_id") or "No vinculado")
            st.write({"Empresa":co["display_name"], "Entidad":co["state_code"], "Municipio":co["municipality"], "CLEE":co.get("denue_clee") or "No vinculada", "Creado":co["created_at"]})
            with st.expander("🔗 Vincular / actualizar identidad oficial DENUE"):
                st.caption("Solo actualiza identificadores y ubicación del expediente seleccionado. No crea empresas, no cambia señales ni modifica Score o pipeline V3.")
                denue_id_input = st.text_input("ID oficial DENUE", value=str(co.get("denue_id") or ""), key=f"denue_id_{cid}")
                denue_clee_input = st.text_input("CLEE oficial", value=str(co.get("denue_clee") or ""), key=f"denue_clee_{cid}")
                denue_state_code = st.text_input("Clave de entidad INEGI (01–32)", value=str(co.get("state_code") or ""), key=f"denue_state_{cid}")
                denue_municipality = st.text_input("Municipio", value=str(co.get("municipality") or ""), key=f"denue_municipality_{cid}")
                if st.button("Validar y vincular DENUE", key=f"link_denue_{cid}"):
                    try:
                        link_company_denue(DB_PATH, cid, denue_id_input, denue_clee_input, state_code=denue_state_code.strip(), municipality=denue_municipality.strip())
                        st.success("Identidad DENUE vinculada al expediente existente. No se modificaron señales ni variables de V3.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"No se vinculó el registro: {exc}")
            if dossier["signals"]:
                sig_df = pd.DataFrame(dossier["signals"])
                st.dataframe(sig_df[[c for c in ["signal_id","title","signal_type","source_url","captured_at","human_review_status","need_hypothesis","next_best_question","score_impact"] if c in sig_df]], use_container_width=True, hide_index=True)
                for sig in dossier["signals"]:
                    with st.expander(f"Fuente: {sig['title'][:100]}"):
                        st.markdown(f"[Abrir fuente original]({sig['source_url']})")
                        st.text_area("Contenido de la fuente", sig["snippet"], height=180, key=f"dossier_snippet_{sig['signal_id']}")
                        st.write("**Hipótesis (no validada):**", sig["need_hypothesis"] or "Sin hipótesis")
                        st.write("**Pregunta sugerida:**", sig["next_best_question"] or "Pendiente")
                        st.caption(f"Run_ID: {sig['run_id']} · Rule_Version Radar: {sig['rule_version']} · Impacto Score: {sig['score_impact']}")
            else: st.info("Expediente creado sin señales. El resultado cero también queda registrado al consultar una fuente sin hallazgos.")

    with tab_review:
        show_all_pending = st.checkbox("Incluir pendientes de corridas anteriores", value=False, key="radar_show_all_pending")
        with connect(DB_PATH) as con:
            if show_all_pending:
                pending = con.execute("SELECT * FROM signals WHERE human_review_status='PENDIENTE' ORDER BY captured_at DESC").fetchall()
            else:
                pending = con.execute(
                    "SELECT * FROM signals WHERE run_id=? AND human_review_status='PENDIENTE' ORDER BY captured_at DESC",
                    (active_run_id,),
                ).fetchall()
        if not pending: st.info("No hay señales pendientes de revisión.")
        else:
            opts = {f"{s['title'][:90]} · {s['signal_id'][:8]}": s['signal_id'] for s in pending}
            label = st.selectbox("Señal pendiente", list(opts.keys()), key="radar_review_signal")
            sig_id = opts[label]
            sig = next(dict(s) for s in pending if s["signal_id"] == sig_id)
            st.markdown(f"[Abrir fuente original]({sig['source_url']})")
            st.text_area("Contenido de la fuente", sig["snippet"], height=180, key="review_snippet")
            st.write("**Hipótesis:**", sig["need_hypothesis"] or "Ninguna")
            with st.form("radar_review_form"):
                status = st.selectbox("Dictamen humano", ["VALIDADA_COMERCIAL", "DESCARTADA", "NO_CONCLUYENTE"])
                reviewer = st.text_input("Revisor / responsable")
                reason = st.text_area("Justificación y evidencia revisada")
                submitted = st.form_submit_button("Registrar revisión")
            if submitted:
                try:
                    review_signal(DB_PATH, sig_id, status, reviewer.strip(), reason.strip())
                    st.success("Revisión registrada con responsable y justificación. El Score V3 no se modificó.")
                    st.rerun()
                except Exception as exc: st.error(str(exc))
