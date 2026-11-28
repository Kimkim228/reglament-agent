"""Логика агента на подменённой модели: проверяем правила, а не качество генерации."""
import pytest

from app import db
from app.agent import loop


class FakeLLM:
    """Отвечает заранее заданными JSON по названию шага; записывает полученные промпты."""

    def __init__(self, monkeypatch, script: dict[str, list[dict]]):
        self.script = {step: list(replies) for step, replies in script.items()}
        self.calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(loop.llm, "chat_json", self)

    def __call__(self, step, system, user, request_id="", max_tokens=0, extra=None):
        self.calls.append((step, system, user))
        replies = self.script.get(step)
        assert replies, f"неожиданный вызов шага «{step}»"
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        return reply(user) if callable(reply) else reply

    def steps(self) -> list[str]:
        return [c[0] for c in self.calls]


def run(message, conversation_id=None, email=""):
    events = list(loop.run(conversation_id, message, email))
    assert events[-1]["type"] == "result"
    assert all(e["type"] == "step" for e in events[:-1])
    return events[-1]


def plan(question, divisions=(), **extra):
    return {"action": "search", "question": question, "queries": [question], "divisions": list(divisions),
            "division_basis": "explicit" if divisions else None, "user_does_not_know_division": False, **extra}


def alias_of(user_prompt: str, fragment_text: str) -> str:
    """Псевдоним (F1, F2 …) фрагмента, содержащего данный текст, в промпте шага «ответ»."""
    alias = ""
    for line in user_prompt.splitlines():
        if line.startswith("[F") and "]" in line:
            alias = line[1:line.index("]")]
        if alias and fragment_text in line:
            return alias
    raise AssertionError(f"фрагмент с текстом «{fragment_text}» не показан модели")


def answer_citing(text: str, quote: str, fragment_text: str | None = None):
    """Ответ модели из одного утверждения с цитатой из фрагмента, где встречается fragment_text."""
    def build(user_prompt: str) -> dict:
        alias = alias_of(user_prompt, fragment_text or quote)
        return {"action": "answer", "caveat": None, "see_also": [],
                "statements": [{"text": text, "sources": [{"id": alias, "quote": quote}]}]}
    return build


OK = {"results": [{"n": 1, "ok": True, "problem": ""}]}


def test_answer_with_named_division(indexed, monkeypatch):
    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("За сколько до подачи предложения заказчику инициировать заявку на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("Заявку нужно завести не позже чем за 3 рабочих дня до подачи предложения.",
                                "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    result = run("за сколько заводить заявку в ДБРЦТ?")
    assert result["kind"] == "answer"
    assert result["statements"][0]["sources"][0]["key"] == "DBR:1.5"
    assert result["statements"][0]["division"] == "ДБРЦТ"
    assert fake.steps() == ["планирование", "ответ", "проверка"]
    assert "Техническая дирекция" not in [c for c in fake.calls if c[0] == "ответ"][0][2]  # фильтр по подразделению


def test_division_guard_turns_answer_into_clarification(indexed, monkeypatch):
    """Модель «забыла» спросить подразделение и ответила по одному регламенту — код не даёт этого сделать."""
    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("В какой срок назначается руководитель проекта")],
        "ответ": [answer_citing("РП назначают за один рабочий день.",
                                "Срок назначения Руководителя проекта – 1 рабочий день")],
    })
    result = run("в какой срок назначают РП?")
    assert result["kind"] == "clarify"
    assert "Техническая дирекция" in result["options"] and "ДБРЦТ" in result["options"]
    assert result["options"][-1] == loop.DONT_KNOW
    assert "проверка" not in fake.steps()  # до проверки смысла дело не дошло


def test_clarification_reply_sets_division_and_answers(indexed, monkeypatch):
    first = FakeLLM(monkeypatch, {
        "планирование": [plan("В какой срок назначается руководитель проекта")],
        "ответ": [{"action": "clarify", "question": "О каком подразделении речь?", "options": ["ДБРЦТ", "Техническая дирекция"]}],
    })
    asked = run("в какой срок назначают проджекта?")
    assert asked["kind"] == "clarify" and first.steps() == ["планирование", "ответ"]

    second = FakeLLM(monkeypatch, {
        # Планировщик не распознал подразделение — срабатывает запасной разбор ответа сотрудника
        "планирование": [plan("В какой срок назначается руководитель проекта в ДБРЦТ")],
        "ответ": [answer_citing("РП назначают не позднее 12 рабочих часов с момента запроса.",
                                "не позднее 12 рабочих часов с момента запроса")],
        "проверка": [OK],
    })
    answered = run("ДБРЦТ", conversation_id=asked["conversation_id"])
    assert answered["kind"] == "answer"
    assert answered["statements"][0]["sources"][0]["key"] == "DBR:7.2"
    assert "уточняющих вопросов осталось: 2" in [c for c in second.calls if c[0] == "ответ"][0][1]


def test_invented_quote_is_regenerated_then_escalated(indexed, monkeypatch):
    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("Можно ли привлекать самозанятых как субподрядчиков в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [{"action": "answer", "statements": [
            {"text": "Да, самозанятых привлекать можно.",
             "sources": [{"id": "F1", "quote": "самозанятые могут привлекаться в качестве субподрядчиков"}]}]}],
    })
    result = run("можно ли самозанятых в ДБРЦТ?", email="user@example.test")
    assert result["kind"] == "escalated"
    assert fake.steps() == ["планирование", "ответ", "ответ"]
    assert "не прошёл проверку" in fake.calls[-1][2]
    ticket = db.row("SELECT * FROM tickets WHERE id = ?", (result["ticket"]["id"],))
    assert ticket["status"] == "open" and ticket["user_email"] == "user@example.test"
    assert result["ticket"]["cc"] == "user@example.test"


def test_meaning_check_drops_unsupported_statement(indexed, monkeypatch):
    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("Заявку нужно завести за 3 рабочих дня, иначе менеджера оштрафуют.",
                                "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [{"results": [{"n": 1, "ok": False, "problem": "про штраф в цитате ничего нет"}]}],
    })
    result = run("срок заявки в ДБРЦТ")
    assert result["kind"] == "escalated"  # после перегенерации утверждение снова не прошло — ответ не показан
    assert fake.steps() == ["планирование", "ответ", "проверка", "ответ", "проверка"]


def test_off_topic_is_refused_without_ticket(indexed, monkeypatch):
    before = db.row("SELECT COUNT(*) AS n FROM tickets")["n"]
    fake = FakeLLM(monkeypatch, {"планирование": [{"action": "refuse", "reason": "личные выплаты"}]})
    result = run("какая у меня будет премия за сделку?")
    assert result["kind"] == "refused" and result["text"] == loop.REFUSE_TEXT
    assert fake.steps() == ["планирование"]
    assert db.row("SELECT COUNT(*) AS n FROM tickets")["n"] == before


def test_clarification_limit_leads_to_escalation(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Какой порядок согласования")],
        "ответ": [{"action": "clarify", "question": "Уточните, пожалуйста, детали.", "options": []}],
    })
    result = run("какой порядок?")
    for _ in range(2):
        assert result["kind"] == "clarify"
        result = run("не понимаю", conversation_id=result["conversation_id"])
    assert result["kind"] == "clarify"  # третье уточнение — последнее разрешённое
    result = run("всё равно не понимаю", conversation_id=result["conversation_id"])
    assert result["kind"] == "escalated"


def test_escalate_by_button_uses_last_question(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("За 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    answered = run("срок заявки в ДБРЦТ?")
    assert answered["kind"] == "answer" and answered["can_escalate"]
    escalated = loop.escalate(answered["conversation_id"], "boss@example.test")
    assert escalated["kind"] == "escalated"
    ticket = db.row("SELECT * FROM tickets WHERE id = ?", (escalated["ticket"]["id"],))
    assert ticket["question"] == "Срок инициации заявки на пресейл в ДБРЦТ"


def test_model_failure_gives_error_result(indexed, monkeypatch):
    def broken(*args, **kwargs):
        raise loop.LLMError("провайдер недоступен")

    monkeypatch.setattr(loop.llm, "chat_json", broken)
    result = run("срок заявки в ДБРЦТ?")
    assert result["kind"] == "error" and "недоступна" in result["text"]
    assert "провайдер недоступен" not in result["text"]  # детали ошибки остаются в журнале


@pytest.mark.parametrize("text,expected", [
    ("ДБРЦТ", ["ДБРЦТ"]),
    ("это для техдирекции", ["Техническая дирекция"]),
    ("какой порядок согласования договора", []),
    ("Техническая дирекция", ["Техническая дирекция"]),
    ("ИБ и ДБРЦТ", ["ДБРЦТ", "Дирекция ИБ"]),
])
def test_division_fallback_parser(text, expected):
    assert loop._divisions_in_text(text, loop.tools.rules()) == expected


def test_off_topic_during_clarification_is_refused_not_escalated(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("В какой срок назначается руководитель проекта")],
        "ответ": [{"action": "clarify", "question": "О каком подразделении речь?", "options": ["ДБРЦТ"]}],
    })
    asked = run("в какой срок назначают РП?")
    assert asked["kind"] == "clarify"

    before = db.row("SELECT COUNT(*) AS n FROM tickets")["n"]
    fake = FakeLLM(monkeypatch, {"планирование": [{"action": "refuse", "reason": "личные выплаты"}]})
    result = run("а какая у меня будет премия за эту сделку в этом квартале?", conversation_id=asked["conversation_id"])
    assert result["kind"] == "refused" and fake.steps() == ["планирование"]
    assert db.row("SELECT COUNT(*) AS n FROM tickets")["n"] == before


def test_escalation_button_does_not_bypass_refusal(indexed, monkeypatch):
    FakeLLM(monkeypatch, {"планирование": [{"action": "refuse", "reason": "не по теме"}]})
    refused = run("напиши за меня письмо заказчику")
    before = db.row("SELECT COUNT(*) AS n FROM tickets")["n"]
    again = loop.escalate(refused["conversation_id"], "user@example.test")
    assert again["kind"] == "refused"
    assert db.row("SELECT COUNT(*) AS n FROM tickets")["n"] == before


def test_inherited_division_is_dropped_when_it_gives_no_answer(indexed, monkeypatch):
    """Подразделение из прошлого вопроса не должно приводить к ложной эскалации следующего."""
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("За 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    first = run("срок заявки в ДБРЦТ?")
    assert first["kind"] == "answer"

    def second_answer(user_prompt: str) -> dict:
        if "TPS самостоятельно валидирует" not in user_prompt:  # с фильтром ДБРЦТ нужного пункта нет
            return {"action": "escalate", "reason": "нет во фрагментах"}
        return answer_citing("Спецификацию проверяет TPS.", "TPS самостоятельно валидирует спецификацию по направлениям")(user_prompt)

    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("Кто валидирует спецификацию")],
        "ответ": [second_answer],
        "проверка": [OK],
    })
    second = run("кто валидирует спецификацию?", conversation_id=first["conversation_id"])
    assert fake.steps()[:3] == ["планирование", "ответ", "ответ"]  # второй заход — уже без фильтра
    assert second["kind"] in ("answer", "clarify")                  # но не эскалация
    assert not db.rows("SELECT id FROM tickets WHERE conversation_id = ?", (first["conversation_id"],))


def test_ticket_division_is_single_name_or_empty(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Можно ли привлекать самозанятых", user_does_not_know_division=True)],
        "ответ": [{"action": "escalate", "reason": "нет в регламентах"}],
    })
    result = run("можно ли самозанятых? подразделение не знаю")
    assert result["kind"] == "escalated"
    assert db.row("SELECT division FROM tickets WHERE id = ?", (result["ticket"]["id"],))["division"] == ""


def test_dropped_statement_adds_caveat(indexed, monkeypatch):
    def two_statements(user_prompt: str) -> dict:
        good = answer_citing("Заявку заводят минимум за 3 рабочих дня.",
                             "не менее чем за 3 рабочих дня до подачи предложения Заказчику")(user_prompt)
        good["statements"].append({"text": "Иначе менеджера штрафуют.",
                                   "sources": [{"id": "F1", "quote": "менеджер получает штраф за просрочку заявки"}]})
        return good

    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [two_statements],
        "проверка": [OK],
    })
    result = run("срок заявки в ДБРЦТ и что будет за просрочку?")
    assert result["kind"] == "answer" and len(result["statements"]) == 1
    assert "не удалось подтвердить" in result["caveat"]


def test_model_cannot_invent_division_or_dont_know(indexed, monkeypatch):
    """Модель на планировании «угадала» подразделение и пометила «не знает» — код этому не верит."""
    for guess in ({"divisions": ["ДБРЦТ"]}, {"user_does_not_know_division": True}):
        FakeLLM(monkeypatch, {
            "планирование": [{**plan("В какой срок назначается руководитель проекта"), **guess}],
            "ответ": [answer_citing("РП назначают за один рабочий день.",
                                    "Срок назначения Руководителя проекта – 1 рабочий день")],
            "проверка": [OK],
        })
        result = run("в какой срок назначают РП?")
        assert result["kind"] == "clarify", guess


def test_repeated_search_requests_do_not_end_in_escalation(indexed, monkeypatch):
    """Модель трижды просит поиск — агент не сдаётся, а просит ответить по найденному."""
    replies = [{"action": "search", "queries": ["срок заявки"]}, {"action": "search", "queries": ["заявка на пресейл"]},
               {"action": "search", "queries": ["ещё раз"]},
               answer_citing("Заявку заводят минимум за 3 рабочих дня.",
                             "не менее чем за 3 рабочих дня до подачи предложения Заказчику")]
    fake = FakeLLM(monkeypatch, {"планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
                                 "ответ": replies, "проверка": [OK]})
    result = run("срок заявки в ДБРЦТ?")
    assert result["kind"] == "answer"
    assert "Повторный поиск больше недоступен" in [c for c in fake.calls if c[0] == "ответ"][-1][2]


def test_unverified_caveat_is_replaced_and_cleaned(indexed, monkeypatch):
    def with_caveat(user_prompt):
        out = answer_citing("Заявку заводят минимум за 3 рабочих дня.",
                            "не менее чем за 3 рабочих дня до подачи предложения Заказчику")(user_prompt)
        out["caveat"] = "Подробности в регламенте о вознаграждениях (F2)."
        return out

    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [with_caveat],
        "проверка": [{"results": [{"n": 1, "ok": True}, {"n": "оговорка", "ok": False, "problem": "документа нет"}]}],
    })
    result = run("срок заявки в ДБРЦТ?")
    assert result["kind"] == "answer" and result["caveat"] == loop.SAFE_CAVEAT


def test_glossary_term_from_question_is_offered_as_source(indexed, monkeypatch):
    def cite_glossary(user_prompt):
        return answer_citing("АМ — это аккаунт-менеджер.", "АМ — Аккаунт-менеджер")(user_prompt)

    FakeLLM(monkeypatch, {"планирование": [plan("Что означает сокращение АМ")], "ответ": [cite_glossary], "проверка": [OK]})
    result = run("ам это кто, расшифруй")
    assert result["kind"] == "answer"
    assert result["statements"][0]["sources"][0]["label"] == "Глоссарий сокращений"


def test_glossary_definition_needs_no_model(indexed, monkeypatch):
    fake = FakeLLM(monkeypatch, {"планирование": [plan("Что означает РТЗ")]})
    result = run("расшифруй РТЗ")
    assert result["kind"] == "answer" and result["text"].startswith("РТЗ — Расчёт трудозатрат")
    assert fake.steps() == ["планирование"]


def test_comparison_question_shows_all_divisions_instead_of_asking(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("В каком подразделении короче срок назначения руководителя проекта")],
        "ответ": [answer_citing("Техническая дирекция: РП назначают за 1 рабочий день.",
                                "Срок назначения Руководителя проекта – 1 рабочий день")],
        "проверка": [OK],
    })
    result = run("в каком подразделении быстрее назначают РП?")
    assert result["kind"] == "answer"


def test_thanks_after_answer_is_not_a_greeting(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("За 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    first = run("срок заявки в ДБРЦТ?")
    FakeLLM(monkeypatch, {"планирование": [{"action": "greet"}]})
    assert run("спасибо", conversation_id=first["conversation_id"])["text"] == loop.THANKS_TEXT


def test_refusal_kinds(indexed, monkeypatch):
    FakeLLM(monkeypatch, {"планирование": [{"action": "refuse", "refuse_kind": "task"}]})
    assert run("составь письмо заказчику")["text"] == loop.TASK_TEXT
    FakeLLM(monkeypatch, {"планирование": [{"action": "refuse", "refuse_kind": "personal"}]})
    assert run("сколько дней отпуска мне положено")["text"] == loop.PERSONAL_TEXT


@pytest.mark.parametrize("caveat,kept", [
    ("Сроков в регламентах нет. Уточняйте в соответствующем регламенте.", False),
    ("Предположение из вопроса регламентом не подтверждается.", True),
    ("Ответ применим только к проектам по госконтракту.", True),
    ("Регламент не описывает конкретно процедуру корректировки РТЗ.", False),
    ("Регламент не указывает точный момент привлечения субподрядчика.", False),
    ("Детали этих вариантов не раскрыты в регламентах.", False),
    ("Эти вопросы регулируются другими разделами.", False),
    ("Сроки не указаны (п. 8.4) и запрет на работу без договора (п. 8.3).", False),
])
def test_caveat_absence_and_referral_sentences_are_removed(caveat, kept):
    cleaned = loop._clean_caveat(caveat)
    assert (cleaned == caveat) is kept
    if not kept:
        assert cleaned == loop.NEUTRAL_CAVEAT


def test_caveat_is_not_split_after_clause_abbreviation():
    cleaned = loop._clean_caveat("Срок не указан (см. п. 8.4) для ДБРЦТ. Ответ применим к ДБРЦТ.")
    assert "8.4)" not in cleaned and cleaned.startswith("Ответ применим к ДБРЦТ.")


def test_documents_list_is_answered_from_database(indexed, monkeypatch):
    FakeLLM(monkeypatch, {"планирование": [plan("Какие регламенты есть")]})
    result = run("Какие регламенты есть в базе?")
    assert result["kind"] == "answer" and "«Проектная деятельность ДБРЦТ»" in result["text"]


def test_obligation_question_gets_honest_caveat(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Обязательно ли TPS валидирует спецификацию в Технической дирекции", ["Техническая дирекция"])],
        "ответ": [answer_citing("TPS валидирует спецификацию по направлениям.",
                                "TPS самостоятельно валидирует спецификацию по направлениям")],
        "проверка": [OK],
    })
    result = run("Техническая дирекция: обязательно ли TPS проверяет спецификацию?")
    assert result["kind"] == "answer" and result["caveat"].startswith(loop.NOT_MANDATORY_NOTE)


def test_bare_division_after_answer_repeats_previous_question(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("За 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    first = run("срок заявки в ДБРЦТ?")
    fake = FakeLLM(monkeypatch, {
        "планирование": [{"action": "greet"}],  # модель сочла голое название подразделения приветствием
        "ответ": [{"action": "escalate", "reason": "нет"}],
    })
    second = run("Техническая дирекция", conversation_id=first["conversation_id"])
    assert second["kind"] != "refused" and "ответ" in fake.steps()


def _conflicting_faq():
    from app.retrieval import get_index
    with db.tx() as conn:
        faq_id = conn.execute(
            "INSERT INTO faq (question, answer, division, related_chunk_id, conflict_note, author, ticket_id, active,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?)",
            ("За сколько до подачи предложения заказчику заводить заявку на пресейл в ДБРЦТ?",
             "Заявку на пресейл в ДБРЦТ достаточно завести за 1 рабочий день до подачи предложения.", "ДБРЦТ",
             "DBR:1.5", "в п. 1.5 срок — не менее 3 рабочих дней", "quality@example.com", db.now()),
        ).lastrowid
    get_index().rebuild()
    return faq_id


def test_conflicting_clarification_is_never_a_source(indexed, monkeypatch):
    """Регламент главнее службы качества: разъяснение, противоречащее пункту, не цитируется, конфликт подсвечивается."""
    faq_id = _conflicting_faq()
    FakeLLM(monkeypatch, {
        "планирование": [plan("За сколько до подачи предложения заказчику заводить заявку на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [
            answer_citing("Заявку достаточно завести за 1 рабочий день.",
                          "Заявку на пресейл в ДБРЦТ достаточно завести за 1 рабочий день до подачи предложения."),
            answer_citing("Заявку нужно завести не позже чем за 3 рабочих дня до подачи предложения.",
                          "не менее чем за 3 рабочих дня до подачи предложения Заказчику"),
        ],
        "проверка": [OK],
    })
    result = run("за сколько заводить заявку в ДБРЦТ?")
    assert result["kind"] == "answer"
    assert [s["sources"][0]["key"] for s in result["statements"]] == ["DBR:1.5"]
    assert f"Разъяснение службы качества №{faq_id} расходится" in result["caveat"]
    assert "Приоритет у утверждённого регламента" in result["caveat"]


def test_conflicting_clarification_brings_its_clause_into_search(indexed):
    faq_id = _conflicting_faq()
    from app.agent import tools
    faq = tools.get_item(f"FAQ:{faq_id}")
    found = loop._with_conflicting_clauses([faq])
    assert [i.key for i in found] == [f"FAQ:{faq_id}", "DBR:1.5"]


@pytest.mark.parametrize("text", ["ладно, а какие регламенты вообще есть?", "А какие вообще есть регламенты?",
                                  "какие регламенты у тебя есть"])
def test_documents_list_phrasings(text):
    assert loop.RE_LIST_DOCS.search(text)


def test_repeated_question_does_not_open_second_ticket(indexed):
    from app.agent import tools
    first = tools.create_ticket("c1", "Сколько длится ретроспектива проекта в Технической дирекции?", "", "нет", "", "")
    again = tools.create_ticket("c1", "Сколько длится ретроспектива проекта Технической дирекции", "", "нет", "", "")
    other = tools.create_ticket("c1", "Кто согласует смету в Дирекции ИБ?", "", "нет", "", "")
    ib = tools.create_ticket("c1", "Сколько дней на согласование ТКП в Дирекции ИБ?", "", "нет", "Дирекция ИБ", "")
    dbr = tools.create_ticket("c1", "Сколько дней на согласование ТКП в ДБРЦТ?", "", "нет", "ДБРЦТ", "")
    assert again["id"] == first["id"] and again.get("duplicate")
    assert other["id"] != first["id"] and dbr["id"] != ib["id"]


def test_numeric_reply_selects_clarification_option(indexed, monkeypatch):
    from app.agent import memory
    cid, state = memory.load(None)
    state.question, state.awaiting_clarification, state.clarify_count = "За сколько заводить заявку на пресейл", True, 1
    state.clarifications = [{"q": "О каком подразделении речь?", "a": ""}]
    state.options = ["Техническая дирекция", "ДБРЦТ", "Не знаю"]
    memory.save(cid, state)
    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("За сколько до подачи предложения заказчику инициировать заявку на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("Заявку нужно завести не позже чем за 3 рабочих дня до подачи предложения.",
                                "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    result = run("2", cid)
    assert result["kind"] == "answer"
    assert "ДБРЦТ" in fake.calls[0][2]


def test_division_survives_escalation_after_widened_search(indexed, monkeypatch):
    """«А если заказчик просит скидку?» уходит в службу качества — но подразделение диалога не теряется."""
    from app.agent import memory
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("За 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    first = run("срок заявки в ДБРЦТ?")
    FakeLLM(monkeypatch, {
        "планирование": [plan("Можно ли дать заказчику скидку")],
        "ответ": [{"action": "escalate", "reason": "нет во фрагментах"}],
    })
    second = run("а если заказчик просит скидку?", conversation_id=first["conversation_id"])
    assert second["kind"] == "escalated"
    _, state = memory.load(first["conversation_id"])
    assert state.divisions == ["ДБРЦТ"]


def test_caveat_keeps_abbreviation_with_space():
    cleaned = loop._clean_caveat("Ответ касается п. 3 и т. д. для ДБРЦТ.")
    assert "и т. д." in cleaned and "и т." + " " + "Если" not in cleaned


def test_verbatim_repeat_does_not_call_model_or_open_ticket(indexed, monkeypatch):
    FakeLLM(monkeypatch, {"планирование": [plan("Сколько длится ретроспектива проекта")],
                          "ответ": [{"action": "escalate", "reason": "нет во фрагментах"}]})
    first = run("Сколько длится ретроспектива проекта?")
    assert first["kind"] == "escalated"
    fake = FakeLLM(monkeypatch, {})
    second = run("сколько длится ретроспектива проекта", conversation_id=first["conversation_id"])
    assert second["kind"] == "escalated" and "уже передан" in second["text"] and fake.calls == []
    assert len(db.rows("SELECT id FROM tickets WHERE conversation_id = ?", (first["conversation_id"],))) == 1


def test_demo_escalation_text_does_not_claim_sending(indexed, monkeypatch):
    FakeLLM(monkeypatch, {"планирование": [plan("Сколько длится ретроспектива проекта")],
                          "ответ": [{"action": "escalate", "reason": "нет во фрагментах"}]})
    result = run("Сколько длится ретроспектива проекта?")
    assert "Я отправил" not in result["text"] and "Демо-почта" in result["text"]


def test_comparison_names_division_without_answer(indexed, monkeypatch):
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок заявки на пресейл в ДБРЦТ и в Технической дирекции", ["ДБРЦТ", "Техническая дирекция"])],
        "ответ": [answer_citing("В ДБРЦТ заявку заводят не позже чем за 3 рабочих дня до подачи предложения.",
                                "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    result = run("Сравни срок заявки в ДБРЦТ и в Технической дирекции")
    assert result["kind"] == "answer"
    assert "Техническая дирекция" in result["caveat"] and "подходящий пункт не найден" in result["caveat"]


def test_division_echoed_by_planner_is_still_rechecked(indexed, monkeypatch):
    """Модель повторила подразделение из прошлой темы — но сотрудник его не называл: ответа нет — ищем по всем."""
    FakeLLM(monkeypatch, {
        "планирование": [plan("Срок инициации заявки на пресейл в ДБРЦТ", ["ДБРЦТ"])],
        "ответ": [answer_citing("За 3 рабочих дня.", "не менее чем за 3 рабочих дня до подачи предложения Заказчику")],
        "проверка": [OK],
    })
    first = run("срок заявки в ДБРЦТ?")

    def second_answer(user_prompt: str) -> dict:
        if "TPS самостоятельно валидирует" not in user_prompt:
            return {"action": "escalate", "reason": "нет во фрагментах"}
        return answer_citing("Спецификацию проверяет TPS.", "TPS самостоятельно валидирует спецификацию по направлениям")(user_prompt)

    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("Кто валидирует спецификацию", ["ДБРЦТ"])],  # эхо прошлого подразделения
        "ответ": [second_answer],
        "проверка": [OK],
    })
    second = run("кто валидирует спецификацию?", conversation_id=first["conversation_id"])
    assert fake.steps()[:3] == ["планирование", "ответ", "ответ"]
    assert second["kind"] in ("answer", "clarify")


def test_yes_obligation_without_duty_in_quote_is_regenerated(indexed, monkeypatch):
    """«Обязательно ли …?» — «Да, должен» нельзя, если пункт лишь перечисляет требования."""
    fake = FakeLLM(monkeypatch, {
        "планирование": [plan("Обязательно ли TPS валидирует спецификацию в Технической дирекции", ["Техническая дирекция"])],
        "ответ": [answer_citing("Да, TPS должен валидировать спецификацию.", "TPS самостоятельно валидирует спецификацию по направлениям"),
                  answer_citing("TPS валидирует спецификацию по направлениям.", "TPS самостоятельно валидирует спецификацию по направлениям")],
        "проверка": [OK],
    })
    result = run("Обязательно ли TPS валидирует спецификацию в Технической дирекции?")
    assert result["kind"] == "answer" and not result["text"].startswith("Да")
    assert loop.NOT_MANDATORY_NOTE in result["caveat"]
    assert fake.steps().count("ответ") == 2
