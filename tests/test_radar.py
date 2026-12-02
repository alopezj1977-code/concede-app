from radar_logic import commercial_relevance, hypothesis_from_text, get_tavily_api_key
from radar_batch import run_batch
from radar_store import (
    add_signal,
    create_company,
    get_company_dossier,
    review_signal,
    get_run_summary,
    get_or_create_company,
)


def test_relevance_requires_explicit_business_signal():
    assert commercial_relevance("Nueva planta industrial", "La empresa anunció inversión") [0]
    assert commercial_relevance("Horóscopo semanal", "Predicciones zodiacales") [0] is False


def test_hypothesis_is_explicitly_unvalidated():
    hypothesis, question = hypothesis_from_text(
        "La empresa anunció expansión de su planta", "NOTICIA-CORPORATIVA"
    )
    assert "Hipótesis no validada" in hypothesis
    assert question.startswith("¿Este proyecto")


def test_batch_limit_prevents_oversized_runs():
    companies = [{"display_name": f"Empresa {i}"} for i in range(3)]
    try:
        run_batch(companies, search_fn=lambda company: [], max_batch=2)
    except ValueError as exc:
        assert "excede el máximo" in str(exc)
    else:
        raise AssertionError("El lote excedido debió rechazarse")


def test_store_deduplicates_without_overwriting_review(tmp_path):
    db = tmp_path / "radar.sqlite3"
    company_id = create_company(str(db), "Empresa de prueba", denue_id="DENUE-001")
    kwargs = dict(
        company_id=company_id,
        source_id="TEST",
        source_url="https://example.com/noticia",
        signal_type="NOTICIA-CORPORATIVA",
        title="Anuncio de expansión",
        snippet="Evidencia de prueba",
        source_status="LOCALIZADA",
        identity_status="PENDIENTE_REVISION",
        need_hypothesis="Hipótesis no validada",
        next_best_question="¿Hay una necesidad actual?",
        competition_status="INDETERMINADO",
        run_id="TEST-RUN-001",
        rule_version="TEST-1",
        return_created=True,
    )
    signal_id, created = add_signal(str(db), **kwargs)
    assert created is True
    review_signal(str(db), signal_id, "NO_CONCLUYENTE", "QA", "Evidencia insuficiente")

    duplicate_id, duplicate_created = add_signal(
        str(db), **{**kwargs, "title": "Título posterior", "run_id": "TEST-RUN-002"}
    )
    assert duplicate_id == signal_id
    assert duplicate_created is False

    dossier = get_company_dossier(str(db), company_id)
    assert dossier["signal_count"] == 1
    assert dossier["signals"][0]["title"] == "Anuncio de expansión"
    assert dossier["signals"][0]["human_review_status"] == "NO_CONCLUYENTE"
    assert dossier["signals"][0]["score_impact"] == 0.0



def test_run_summary_separates_veracruz_from_previous_run(tmp_path):
    db = tmp_path / "radar.sqlite3"
    old_company = create_company(str(db), "Empresa Nuevo León", denue_id="NL-001")
    new_company = create_company(str(db), "Empresa Veracruz", denue_id="VER-001")

    common = dict(
        source_id="TEST",
        source_url="https://example.com/senal",
        signal_type="NOTICIA-CORPORATIVA",
        snippet="Anuncio de inversión",
        source_status="LOCALIZADA",
        identity_status="PENDIENTE_REVISION",
        need_hypothesis="Hipótesis no validada",
        next_best_question="¿Hay una necesidad actual?",
        competition_status="INDETERMINADO",
        rule_version="TEST-1",
    )
    add_signal(str(db), company_id=old_company, title="Señal histórica",
               run_id="RUN-NUEVO-LEON", **common)
    veracruz_signal = {**common, "source_url": "https://example.com/veracruz"}
    add_signal(str(db), company_id=new_company, title="Señal Veracruz",
               run_id="RUN-VERACRUZ", **veracruz_signal)

    assert get_run_summary(str(db), "RUN-VERACRUZ") == {
        "company_count": 1, "signal_count": 1, "pending_count": 1
    }
    assert get_run_summary(str(db), "RUN-NUEVO-LEON") == {
        "company_count": 1, "signal_count": 1, "pending_count": 1
    }


def test_radar_maps_motor_v3_denue_columns():
    import pandas as pd
    from radar_ui import _company_columns

    frame = pd.DataFrame(columns=[
        "ID", "NOMBRE DEL ESTABLECIMIENTO", "RAZÓN SOCIAL",
        "ENTIDAD_FUENTE", "MUNICIPIO", "NOMBRE_ACT",
    ])
    columns = _company_columns(frame)
    assert columns["id"] == "ID"
    assert columns["name"] == "NOMBRE DEL ESTABLECIMIENTO"
    assert columns["razon"] == "RAZÓN SOCIAL"
    assert columns["state"] == "ENTIDAD_FUENTE"
    assert columns["municipality"] == "MUNICIPIO"
    assert columns["activity"] == "NOMBRE_ACT"



def test_tavily_key_reads_streamlit_secrets_when_env_missing(monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "streamlit",
        SimpleNamespace(secrets={"TAVILY_API_KEY": "tvly-test-secret"}),
    )
    assert get_tavily_api_key() == "tvly-test-secret"


def test_tavily_key_prefers_environment(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-env-secret")
    assert get_tavily_api_key() == "tvly-env-secret"



def test_radar_requires_real_active_motor_v3_run():
    import pandas as pd
    from radar_ui import _has_active_v3_run

    frame = pd.DataFrame([{
        "NOMBRE DEL ESTABLECIMIENTO": "Empresa Veracruz",
        "Run_ID": "CONCEDE-20261202-001",
        "Candidato_Comercial": True,
    }])
    assert _has_active_v3_run(frame, {"run_id": "CONCEDE-20261202-001"}) is True
    assert _has_active_v3_run(frame, None) is False
    assert _has_active_v3_run(frame, {"run_id": "RUN-SIN-CORRIDA"}) is False
    assert _has_active_v3_run(None, {"run_id": "CONCEDE-20261202-001"}) is False



def test_radar_uses_only_active_v3_commercial_candidates_and_skips_nan():
    import pandas as pd
    from radar_ui import _active_v3_companies, _batch_companies, _company_columns

    frame = pd.DataFrame([
        {"ID": "1001", "NOM_ESTAB": "EMPRESA VERACRUZ 1", "RAZ_SOCIAL": "GRUPO UNO",
         "ENTIDAD": "Veracruz", "MUNICIPIO": "Xalapa", "NOMBRE_ACT": "Logística",
         "Candidato_Comercial": True},
        {"ID": "1002", "NOM_ESTAB": float("nan"), "RAZ_SOCIAL": "GRUPO DOS",
         "ENTIDAD": "Veracruz", "MUNICIPIO": "Veracruz", "NOMBRE_ACT": "Alimentos",
         "Candidato_Comercial": True},
        {"ID": "1003", "NOM_ESTAB": "FUERA DE COBERTURA", "RAZ_SOCIAL": "",
         "ENTIDAD": "Nuevo León", "MUNICIPIO": "Monterrey", "NOMBRE_ACT": "Industria",
         "Candidato_Comercial": False},
        {"ID": "1004", "NOM_ESTAB": "nan", "RAZ_SOCIAL": "None",
         "ENTIDAD": "Veracruz", "MUNICIPIO": "Boca del Río", "NOMBRE_ACT": "Comercio",
         "Candidato_Comercial": True},
    ])

    active = _active_v3_companies(frame)
    columns = _company_columns(active)
    batch = _batch_companies(active, columns, 20)

    assert len(active) == 3
    assert [company["display_name"] for company in batch] == [
        "EMPRESA VERACRUZ 1", "GRUPO DOS"
    ]
    assert [company["denue_id"] for company in batch] == ["1001", "1002"]
    assert all(company["display_name"].casefold() not in {"nan", "none", "null"} for company in batch)


def test_radar_batch_limit_applies_after_candidate_filter_and_identity_cleanup():
    import pandas as pd
    from radar_ui import _active_v3_companies, _batch_companies, _company_columns

    frame = pd.DataFrame([
        {"ID": str(i), "NOM_ESTAB": f"EMPRESA {i}", "ENTIDAD": "Veracruz",
         "Candidato_Comercial": i < 25}
        for i in range(30)
    ])
    active = _active_v3_companies(frame)
    batch = _batch_companies(active, _company_columns(active), 20)
    assert len(active) == 25
    assert len(batch) == 20



def test_radar_fails_closed_when_v3_candidate_contract_is_missing():
    import pandas as pd
    from radar_ui import _active_v3_companies

    raw_universe = pd.DataFrame([
        {"ID": "1", "NOM_ESTAB": "EMPRESA SIN FLAG"},
        {"ID": "2", "NOM_ESTAB": "OTRA EMPRESA SIN FLAG"},
    ])
    assert _active_v3_companies(raw_universe).empty


def test_radar_does_not_treat_string_false_as_commercial_candidate():
    import pandas as pd
    from radar_ui import _active_v3_companies

    frame = pd.DataFrame([
        {"ID": "1", "NOM_ESTAB": "CANDIDATA", "Candidato_Comercial": "True"},
        {"ID": "2", "NOM_ESTAB": "NO CANDIDATA", "Candidato_Comercial": "False"},
        {"ID": "3", "NOM_ESTAB": "SIN FLAG", "Candidato_Comercial": None},
    ])
    assert _active_v3_companies(frame)["ID"].tolist() == ["1"]


def test_radar_rejects_dataframe_from_a_different_v3_run():
    import pandas as pd
    from radar_ui import _has_active_v3_run

    frame = pd.DataFrame([
        {"Run_ID": "RUN-ANTERIOR", "Candidato_Comercial": True}
    ])
    assert _has_active_v3_run(frame, {"run_id": "RUN-ACTUAL"}) is False
    assert _has_active_v3_run(
        pd.DataFrame([{"Run_ID": "RUN-ACTUAL", "Candidato_Comercial": True}]),
        {"run_id": "RUN-ACTUAL"},
    ) is True



def test_get_or_create_company_reuses_dossier_by_denue_id(tmp_path):
    db = str(tmp_path / "radar.sqlite3")
    original_id = create_company(
        db, "Empresa Original", denue_id="DENUE-REPEAT",
        state_code="30", municipality="Xalapa",
    )
    reused_id, created = get_or_create_company(
        db, "Nombre actualizado", denue_id="DENUE-REPEAT",
        state_code="30", municipality="Xalapa",
    )
    assert reused_id == original_id
    assert created is False
    dossier = get_company_dossier(db, original_id)
    assert dossier["company"]["display_name"] == "Empresa Original"


def test_get_or_create_company_reuses_unambiguous_name_location(tmp_path):
    db = str(tmp_path / "radar.sqlite3")
    original_id = create_company(
        db, "Empresa Sin ID", state_code="30", municipality="Xalapa"
    )
    reused_id, created = get_or_create_company(
        db, "  empresa sin id  ", state_code="30", municipality="Xalapa"
    )
    assert reused_id == original_id
    assert created is False


def test_get_or_create_company_does_not_choose_between_ambiguous_dossiers(tmp_path):
    db = str(tmp_path / "radar.sqlite3")
    create_company(db, "Empresa Ambigua", state_code="30", municipality="Xalapa")
    create_company(db, "Empresa Ambigua", state_code="30", municipality="Xalapa")
    try:
        get_or_create_company(
            db, "Empresa Ambigua", state_code="30", municipality="Xalapa"
        )
    except ValueError as exc:
        assert "más de un expediente" in str(exc)
    else:
        raise AssertionError("No debe elegir silenciosamente entre expedientes duplicados")
