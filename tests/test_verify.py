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


# --- признаки неподтверждённого утверждения, найденные состязательной проверкой

def _one(text, quote, item="F1"):
    return check_statements([{"text": text, "sources": [{"id": item, "quote": quote}]}], REGISTRY, DIVISIONS)


def test_norm_called_law_is_rejected():
    check = _one("Срок, установленный законом, — не менее 3 рабочих дней.",
                 "не менее чем за 3 рабочих дня до подачи предложения Заказчику")
    assert not check.statements and "законом" in check.problems[0]


def test_example_turned_into_obligation_is_rejected():
    registry = {"F1": FakeItem("TD:2.12", "— Требования к субподрядчику (членство в СРО, наличие лицензий, опыт работы);",
                               "Техническая дирекция")}
    check = check_statements([{"text": "Членство в СРО обязательно.",
                               "sources": [{"id": "F1", "quote": "Требования к субподрядчику (членство в СРО, наличие лицензий"}]}],
                             registry, DIVISIONS)
    assert not check.statements and "обязательн" in check.problems[0]


def test_deadline_norm_may_be_phrased_as_obligation():
    text = "— списания фактического времени – все члены проектной команды – по пятницам, еженедельно, до 14:00 мск;"
    check = check_statements([{"text": "Фактическое время должны быть списано всеми членами команды по пятницам до 14:00 мск.",
                               "sources": [{"id": "F3", "quote": text}]}],
                             {"F3": FakeItem("DBR:15.3", text, "ДБРЦТ")}, DIVISIONS)
    assert check.statements and not check.problems


def test_absence_claim_belongs_to_caveat():
    check = _one("В регламенте не указаны сроки рассмотрения заявки.",
                 "не менее чем за 3 рабочих дня до подачи предложения Заказчику")
    assert not check.statements and "caveat" in check.problems[0]


def test_fragment_ids_in_text_are_rejected():
    check = _one("По F1 заявку заводят за 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")
    assert not check.statements


def test_obligation_supported_by_quote_passes():
    registry = {"F1": FakeItem("X:1", "SS обязан собрать данные и выложить их в заявку.", "ДБРЦТ")}
    check = check_statements([{"text": "SS обязан выложить данные в заявку.",
                               "sources": [{"id": "F1", "quote": "SS обязан собрать данные и выложить их в заявку"}]}],
                             registry, DIVISIONS)
    assert check.ok


def test_assumptions_from_question_are_detected():
    from app.verify import foreign_numbers, foreign_terms
    question = "В выходные ездил на такси до объекта. Компенсируют ли такси?"
    assert foreign_terms("Расходы, в том числе на такси, оплачиваются из сметы.", question,
                         "понесенные затраты (командировочные расходы)", "смета проекта", set()) == ["такси"]
    assert foreign_terms("Расходы оплачиваются из сметы проекта.", question,
                         "понесенные затраты (командировочные расходы)", "смета проекта", set()) == []
    assert foreign_numbers("Передача без Акта (КС-2) запрещена", "Передача без подписанного Акта запрещена") == ["2"]
    assert foreign_numbers("не позднее 2 рабочих дней", "в срок не позднее 2 рабочих дней") == []


def test_clarification_that_conflicts_with_regulation_is_rejected():
    from types import SimpleNamespace
    text = "Вопрос: срок заявки?\nОтвет службы качества: достаточно 1 рабочего дня."
    faq = SimpleNamespace(key="FAQ:1", text=text, division="ДБРЦТ", kind="faq", label="Разъяснение службы качества №1",
                          doc_title="Разъяснения службы качества", clause_no="1",
                          meta={"conflict_note": "в п. 1.5 — не менее 3 рабочих дней"})
    check = check_statements([{"text": "Достаточно 1 рабочего дня.",
                               "sources": [{"id": "F9", "quote": "достаточно 1 рабочего дня"}]}], {"F9": faq}, DIVISIONS)
    assert not check.statements and "расходится с регламентом" in check.problems[0]


def test_role_from_other_division_is_rejected():
    text = "9.3. Руководитель отдела управления проектами проверяет выполнение условий и назначает РП."
    check = check_statements(
        [{"text": "РП назначает Руководитель отдела управления проектами и технологической компетенцией.",
          "sources": [{"id": "F5", "quote": "Руководитель отдела управления проектами проверяет выполнение условий"}]}],
        {"F5": FakeItem("TD:9.3", text, "Техническая дирекция")}, DIVISIONS)
    assert not check.statements and "должность" in check.problems[0]


def test_role_expanded_from_glossary_is_allowed():
    text = "5.1. ПА обязан принять заявку в работу в течение 1 рабочего дня с момента назначения."
    check = check_statements(
        [{"text": "Пресейл-архитектор принимает заявку в работу в течение 1 рабочего дня.",
          "sources": [{"id": "F6", "quote": "ПА обязан принять заявку в работу в течение 1 рабочего дня"}]}],
        {"F6": FakeItem("IBP:5.1", text, "Дирекция ИБ")}, DIVISIONS)
    assert check.statements and not check.problems


def test_not_written_claim_is_rejected_and_common_words_are_not_roles():
    check = _one("Срок назначения в регламенте не прописан.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")
    assert not check.statements and "caveat" in check.problems[0]
    from app.verify import _foreign_roles
    assert _foreign_roles("Ресурсы проекта согласует руководитель", "Руководитель проекта согласует состав команды") == ""
