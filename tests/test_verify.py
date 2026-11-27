from dataclasses import dataclass

from app.verify import check_statements, quote_in_text

TEXT = "1.5. Заявка должна быть инициирована не менее чем за 3 рабочих дня до подачи предложения Заказчику.\n— При невыполнении сроков Заявка отклоняется."


@dataclass
class FakeItem:
    key: str
    text: str
    division: str
    kind: str = "clause"
    label: str = "«Документ», п. 1.5"
    doc_title: str = "Документ"
    clause_no: str = "1.5"


REGISTRY = {
    "F1": FakeItem("DBR:1.5", TEXT, "ДБРЦТ"),
    "F2": FakeItem("TD:1.5", "Важно: Расчёт должен быть инициирован за 2 недели до подачи конкурса.", "Техническая дирекция"),
}
DIVISIONS = {"ДБРЦТ", "Техническая дирекция", "Дирекция ИБ"}


def test_exact_quote_is_found():
    assert quote_in_text("не менее чем за 3 рабочих дня до подачи предложения", TEXT)


def test_quote_ignores_punctuation_case_and_yo():
    assert quote_in_text("НЕ МЕНЕЕ, чем за 3  рабочих дня — до подачи предложения «Заказчику»", TEXT)
    assert quote_in_text("Расчет должен быть инициирован", REGISTRY["F2"].text)


def test_ellipsis_means_gap_in_order():
    assert quote_in_text("Заявка должна быть инициирована … до подачи предложения Заказчику", TEXT)
    assert not quote_in_text("до подачи предложения Заказчику … Заявка должна быть инициирована", TEXT)


def test_altered_quote_is_rejected():
    assert not quote_in_text("не менее чем за 5 рабочих дней до подачи предложения", TEXT)


def test_too_short_quote_is_rejected():
    assert not quote_in_text("3 дня", TEXT)


def test_valid_statement_passes_with_division():
    check = check_statements(
        [{"text": "Заявку нужно завести минимум за 3 рабочих дня.",
          "sources": [{"id": "F1", "quote": "не менее чем за 3 рабочих дня до подачи предложения Заказчику"}]}],
        REGISTRY, DIVISIONS)
    assert check.ok
    assert check.statements[0].division == "ДБРЦТ"
    assert check.statements[0].sources[0].key == "DBR:1.5"


def test_statement_without_source_is_rejected():
    check = check_statements([{"text": "Обычно хватает недели.", "sources": []}], REGISTRY, DIVISIONS)
    assert not check.ok and not check.statements


def test_unknown_fragment_is_rejected():
    check = check_statements(
        [{"text": "Срок — 3 дня.", "sources": [{"id": "F9", "quote": "не менее чем за 3 рабочих дня"}]}],
        REGISTRY, DIVISIONS)
    assert not check.statements and "не входит в показанные фрагменты" in check.problems[0]


def test_invented_quote_is_rejected():
    check = check_statements(
        [{"text": "Срок — 5 дней.", "sources": [{"id": "F1", "quote": "не менее чем за 5 рабочих дней до подачи"}]}],
        REGISTRY, DIVISIONS)
    assert not check.statements and "не найдена дословно" in check.problems[0]


def test_mixing_divisions_in_one_statement_is_rejected():
    check = check_statements(
        [{"text": "Расчёт заводят за 3 дня или за 2 недели.",
          "sources": [{"id": "F1", "quote": "не менее чем за 3 рабочих дня до подачи предложения"},
                      {"id": "F2", "quote": "инициирован за 2 недели до подачи конкурса"}]}],
        REGISTRY, DIVISIONS)
    assert not check.statements and "смешивает нормы разных подразделений" in check.problems[0]
