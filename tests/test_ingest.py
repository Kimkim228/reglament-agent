from app import db
from app.ingest import classify_document, load_division_rules
from app.retrieval import get_index


def test_documents_get_division_and_code(indexed):
    by_code = {d.code: d for d in indexed}
    assert by_code["TD"].division == "Техническая дирекция"
    assert by_code["DBR"].division == "ДБРЦТ"


def test_clauses_are_units_and_lists_attach(indexed):
    clause = db.row("SELECT * FROM chunks WHERE id = 'TD:1.1'")
    assert clause["text"].startswith("1.1. TPS самостоятельно")
    assert "— инженерная инфраструктура," in clause["text"]
    assert "— мультимедийные системы." in clause["text"]
    assert clause["section_title"] == "Первичный скоринг"


def test_important_note_stays_with_its_clause(indexed):
    clause = db.row("SELECT text FROM chunks WHERE id = 'TD:1.5'")
    assert "за 2 недели до подачи конкурса" in clause["text"]


def test_subclause_keeps_parent_lead(indexed):
    clause = db.row("SELECT parent_lead FROM chunks WHERE id = 'TD:2.2.1'")
    assert clause["parent_lead"].startswith("п. 2.2: При комплексных проектах")


def test_section_preamble_becomes_chunk(indexed):
    clause = db.row("SELECT text, section_title FROM chunks WHERE id = 'DBR:5'")
    assert clause["text"].startswith("РП подключается")
    assert clause["section_title"] == "Согласование расчёта"


def test_title_is_not_indexed(indexed):
    assert not db.rows("SELECT id FROM chunks WHERE text = 'Проектная деятельность ДБРЦТ'")


def test_unknown_document_is_common():
    rules = load_division_rules()
    division, code = classify_document("Регламент командировок.docx", rules, set())
    assert division == rules.common and code == "DOC"
    assert classify_document("Положение об отпусках.docx", rules, {"DOC"})[1] == "DOC2"


def test_search_respects_division_filter_and_glossary(indexed):
    index = get_index()
    hits = index.search(["в какой срок назначают проджекта"], division="ДБРЦТ", k=3)
    assert hits and all(h.item.division == "ДБРЦТ" for h in hits)
    assert hits[0].item.key == "DBR:7.2"
    both = {h.item.division for h in index.search(["срок назначения руководителя проекта"], division=None, k=6)}
    assert both == {"ДБРЦТ", "Техническая дирекция"}
