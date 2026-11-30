from radar_logic import commercial_relevance, hypothesis_from_text
from radar_batch import run_batch
from radar_store import (
    add_signal,
    create_company,
    get_company_dossier,
    review_signal,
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
