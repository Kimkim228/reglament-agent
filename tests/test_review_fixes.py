"""Регрессионные тесты на исправления, внесённые после ревью кода.

Каждый тест работает в собственной базе во временном каталоге и с собственным поисковым индексом,
поэтому не влияет на общую базу остальных тестов. Сети и настоящей модели нет: HTTP-клиент провайдера,
chat_json в разборе почты и модель эмбеддингов подменены.
"""
from __future__ import annotations

import copy
import dataclasses
import sys
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db, llm, retrieval  # noqa: E402
from app.config import settings as real_settings  # noqa: E402
from app.ingest import ingest_dir, load_division_rules  # noqa: E402
from app.llm import LLMError, chat_json, extract_json  # noqa: E402
from app.mail import inbound, learner, outbound  # noqa: E402
from app.retrieval import Embedder, get_index  # noqa: E402

QUALITY = "quality@corp.test"
BOT = "bot@corp.test"
USER = "ivanov@corp.test"
ADMIN_PASSWORD = "test-admin-password"

TICKET_QUESTION = "В какой срок назначается руководитель проекта и можно ли привлекать самозанятых исполнителей?"
FAQ_QUESTION = "Можно ли привлекать самозанятых исполнителей к проекту?"
FAQ_ANSWER = "Нет, самозанятых исполнителей привлекать к проекту нельзя: только юридические лица."
FAQ_SEARCH = "можно ли привлекать самозанятых исполнителей"
PREVIOUS_ANSWER_MARK = "Ранее сохранённый ответ по этому обращению"


class FakeLearnerLLM:
    """Подмена chat_json в разборе почты: возвращает заданный вердикт и запоминает запросы."""

    def __init__(self) -> None:
        self.verdict: dict = {
            "final": True, "question": FAQ_QUESTION, "answer": FAQ_ANSWER, "related": "F1", "conflict": None,
        }
        self.calls: list[dict] = []

    def __call__(self, step, system, user, request_id="", max_tokens=900):
        self.calls.append({"step": step, "system": system, "user": user, "request_id": request_id, "max_tokens": max_tokens})
        return dict(self.verdict)


class FakeResponse:
    """Ответ провайдера модели: код, тело и результат json()."""

    def __init__(self, status_code: int = 200, payload=None, text: str = "", json_error: Exception | None = None):
        self.status_code = status_code
        self.text = text
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class FakeHTTP:
    """Подмена httpx.Client: по очереди отдаёт заготовленные ответы (последний повторяется) и запоминает запросы."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    def post(self, url, headers=None, json=None):
        # Тело запроса копируем: chat_json меняет один и тот же словарь между попытками
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": copy.deepcopy(json)})
        reply = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply


def completion(content, prompt_tokens: int = 11, completion_tokens: int = 7) -> FakeResponse:
    """Успешный ответ провайдера с текстом модели content."""
    return FakeResponse(payload={
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    })


def install_http(monkeypatch, *replies) -> FakeHTTP:
    fake = FakeHTTP(*replies)
    monkeypatch.setattr(llm, "_http", lambda: fake)
    return fake


def llm_calls() -> list[dict]:
    return db.rows("SELECT * FROM llm_calls ORDER BY id")


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """Изолированное окружение: своя пустая база, свой поисковый индекс, демо-почта, пароль администратора не задан."""
    test_settings = dataclasses.replace(
        real_settings, var_dir=tmp_path / "var", regulations_dir=tmp_path / "regulations",
        mail_mode="demo", quality_email=QUALITY, quality_senders=[], bot_email=BOT, smtp_host="", imap_host="",
        admin_password="", demo_mail_enabled=True,
        llm_base_url="http://llm.invalid/v1", llm_model="test-model", llm_api_key="", llm_extra_body="",
        llm_json_mode=True, daily_token_limit=0,
    )
    for module in (db, llm, inbound, outbound):
        monkeypatch.setattr(module, "settings", test_settings)
    # Общий индекс сессии не трогаем: на время теста get_index() строит новый — по временной базе
    monkeypatch.setattr(retrieval, "_index", None)
    learner_llm = FakeLearnerLLM()
    monkeypatch.setattr(learner, "chat_json", learner_llm)
    yield SimpleNamespace(settings=test_settings, llm=learner_llm)
    connection = db._local.connections.pop(str(test_settings.db_path), None)
    if connection is not None:
        connection.close()


@pytest.fixture
def iso_docs(iso, regulations_dir):
    """Изолированное окружение с двумя учебными регламентами (Техническая дирекция и ДБРЦТ) в базе и в индексе."""
    assert len(ingest_dir(regulations_dir)) == 2
    get_index()
    return iso


@pytest.fixture
def client(iso, monkeypatch):
    """HTTP-клиент приложения, работающего на изолированной базе."""
    from fastapi.testclient import TestClient

    from app import main

    monkeypatch.setattr(main, "settings", iso.settings)
    with TestClient(main.app) as test_client:
        yield test_client


def make_ticket(division: str = "", question: str = TICKET_QUESTION, conversation_id: str = "c_review") -> dict:
    now = db.now()
    db.execute(
        "INSERT OR IGNORE INTO conversations (id, user_email, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (conversation_id, USER, now, now),
    )
    ticket_id = db.execute(
        "INSERT INTO tickets (conversation_id, question, context, reason, division, user_email, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, question, "", "в регламентах нет ответа", division, USER, now),
    )
    return db.row("SELECT * FROM tickets WHERE id = ?", (ticket_id,))


def faq_found(faq_id: int, division: str | None) -> bool:
    hits = get_index().search([FAQ_SEARCH], division=division, k=8)
    return f"FAQ:{faq_id}" in {hit.item.key for hit in hits}


def reply_subject(ticket: dict) -> str:
    return f"Re: [Вопрос по регламентам #{ticket['id']}] вопрос"


def docx_bytes(title: str, paragraphs: list[str]) -> bytes:
    from docx import Document

    document = Document()
    document.add_paragraph(title)
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def upload(client, name: str, data: bytes, password: str | None = None):
    headers = {} if password is None else {"X-Admin-Password": password}
    return client.post("/api/admin/upload", files={"file": (name, data)}, headers=headers)


# ---------------------------------------------------------------------- 1. подразделение разъяснения


@pytest.mark.parametrize("division, other", [("ДБРЦТ", "Техническая дирекция"), ("Дирекция ИБ", "ДБРЦТ")])
def test_faq_takes_division_when_ticket_names_exactly_one(iso_docs, division, other):
    """Обращение с одним точным названием подразделения из справочника → разъяснение привязано к этому подразделению."""
    ticket = make_ticket(division=division)

    result = learner.learn_from_reply(ticket, "Нет, нельзя.", author=QUALITY)

    assert result["outcome"] == "learned"
    assert db.row("SELECT division FROM faq WHERE id = ?", (result["faq_id"],))["division"] == division
    # Такое разъяснение видно в своём подразделении и без фильтра, но не в чужом
    assert faq_found(result["faq_id"], division) and faq_found(result["faq_id"], None)
    assert not faq_found(result["faq_id"], other)


@pytest.mark.parametrize("division", ["", "все подразделения", "Техническая дирекция, ДБРЦТ"])
def test_faq_without_single_division_is_common_and_found_everywhere(iso_docs, division):
    """Обращение без одного точного подразделения → разъяснение общее (division = ''), даже если модель
    связала его с пунктом конкретного подразделения; оно находится при любом фильтре и без фильтра."""
    rules = load_division_rules()
    ticket = make_ticket(division=division)

    result = learner.learn_from_reply(ticket, "Нет, самозанятых привлекать нельзя.", author=QUALITY)

    assert result["outcome"] == "learned"
    faq = db.row("SELECT * FROM faq WHERE id = ?", (result["faq_id"],))
    assert faq["division"] == ""
    # Подразделение обращения не подставляется и в запрос к модели
    assert "Подразделение сотрудника" not in iso_docs.llm.calls[0]["user"]

    # Модель сослалась на [F1] — это пункт регламента конкретного подразделения
    assert "[F1]" in iso_docs.llm.calls[0]["user"]
    assert faq["related_chunk_id"], "модель связала ответ с пунктом [F1], привязка должна сохраниться"
    related = db.row("SELECT division FROM chunks WHERE id = ?", (faq["related_chunk_id"],))
    assert related["division"] in rules.names

    for search_division in [None, *rules.names, rules.common]:
        assert faq_found(faq["id"], search_division), f"разъяснение не найдено при фильтре {search_division!r}"


# ---------------------------------------------------------------------- 2. повторный ответ по обращению


def test_second_final_reply_replaces_previous_faq(iso):
    """Второй ответ по существу на то же обращение отключает прежнее разъяснение (активно ровно одно),
    а прежний ответ передаётся модели в запросе."""
    ticket = make_ticket(division="ДБРЦТ")
    first_answer = "Нет, самозанятых исполнителей привлекать нельзя."
    second_answer = "Самозанятых исполнителей можно привлекать только по согласованию с юристами."

    iso.llm.verdict = {**iso.llm.verdict, "answer": first_answer}
    first = inbound.ingest_reply(QUALITY, reply_subject(ticket), "Нет, нельзя.", message_id="<r1@mail>")
    iso.llm.verdict = {**iso.llm.verdict, "answer": second_answer}
    second = inbound.ingest_reply(QUALITY, reply_subject(ticket), "Поправка: можно по согласованию с юристами.",
                                  message_id="<r2@mail>")

    assert first["outcome"] == "learned" and second["outcome"] == "learned"
    assert second["faq_id"] != first["faq_id"]
    rows = db.rows("SELECT id, answer, active FROM faq WHERE ticket_id = ? ORDER BY id", (ticket["id"],))
    assert [(r["id"], r["active"]) for r in rows] == [(first["faq_id"], 0), (second["faq_id"], 1)]
    assert rows[1]["answer"] == second_answer
    assert db.row("SELECT faq_id, status FROM tickets WHERE id = ?", (ticket["id"],)) == {
        "faq_id": second["faq_id"], "status": "answered",
    }

    first_prompt, second_prompt = (call["user"] for call in iso.llm.calls)
    assert PREVIOUS_ANSWER_MARK not in first_prompt
    assert f"{PREVIOUS_ANSWER_MARK}:\n{first_answer}" in second_prompt

    # В поиске остаётся только действующее разъяснение
    assert {item.key for item in get_index().items if item.kind == "faq"} == {f"FAQ:{second['faq_id']}"}


# ---------------------------------------------------------------------- 3–4. демо-почта


def test_demo_mail_lists_only_emails_of_tickets(client, iso):
    """/api/demo-mail показывает только письма, привязанные к обращению: постороннее входящее письмо не выдаётся."""
    ticket = make_ticket()
    sent = outbound.send_escalation(ticket["id"])
    stray = inbound.ingest_reply("Рассылка <promo@elsewhere.test>", "Поздравляем с праздником", "Секретный текст рассылки",
                                 message_id="<promo@mail>")
    assert stray["outcome"] == "unmatched"
    assert db.row("SELECT ticket_id FROM emails WHERE id = ?", (stray["email_id"],))["ticket_id"] is None

    mail = client.get("/api/demo-mail").json()

    assert mail["enabled"] is True
    assert [e["id"] for e in mail["emails"]] == [sent["email_id"]]
    assert all(e["ticket_id"] is not None for e in mail["emails"])
    assert "Секретный текст рассылки" not in str(mail)


def test_demo_reply_conflict_on_answered_ticket_and_404_on_unknown(client, iso):
    """/api/demo-mail/reply: на уже отвеченное обращение — 409, на несуществующее — 404."""
    ticket = make_ticket()
    visitor = "v_" + "c3" * 12
    db.execute("UPDATE conversations SET visitor = ? WHERE id = ?", (visitor, ticket["conversation_id"]))
    client.headers["X-Visitor-Id"] = visitor  # ответить на демо-почте можно только из браузера, где создано обращение
    payload = {"ticket_id": ticket["id"], "body": "Нет, самозанятых привлекать нельзя."}

    # Промежуточное письмо обращение не закрывает — следующий ответ принимается
    iso.llm.verdict = {**iso.llm.verdict, "final": False}
    interim = client.post("/api/demo-mail/reply", json={**payload, "body": "Уточним и вернёмся."})
    assert interim.status_code == 200 and interim.json()["outcome"] == "interim"

    iso.llm.verdict = {**iso.llm.verdict, "final": True}
    answered = client.post("/api/demo-mail/reply", json=payload)
    assert answered.status_code == 200 and answered.json()["outcome"] == "learned"

    repeated = client.post("/api/demo-mail/reply", json=payload)
    assert repeated.status_code == 409
    assert db.row("SELECT COUNT(*) AS n FROM faq")["n"] == 1
    assert len(iso.llm.calls) == 2  # повторный ответ до разбора не дошёл
    assert db.row("SELECT COUNT(*) AS n FROM emails WHERE direction = 'in'")["n"] == 2

    assert client.post("/api/demo-mail/reply", json={**payload, "ticket_id": ticket["id"] + 1000}).status_code == 404


# ---------------------------------------------------------------------- 5. длина conversation_id


def test_overlong_conversation_id_is_rejected(client):
    """/api/chat и /api/escalate отклоняют conversation_id длиннее 64 символов кодом 422."""
    too_long = "c" * 65

    assert client.post("/api/chat", json={"message": "вопрос", "conversation_id": too_long}).status_code == 422
    assert client.post("/api/escalate", json={"conversation_id": too_long}).status_code == 422
    assert db.row("SELECT COUNT(*) AS n FROM conversations")["n"] == 0
    # Ровно 64 символа проходят проверку длины: такого диалога просто нет
    assert client.post("/api/escalate", json={"conversation_id": "c" * 64}).status_code == 404


# ---------------------------------------------------------------------- 6. загрузка регламента


def test_upload_is_forbidden_without_configured_password(client, iso):
    """Пока ADMIN_PASSWORD не задан, загрузка закрыта при любом значении заголовка."""
    data = docx_bytes("Пресейл Дирекции ИБ", ["1. Аудит", "1.1. Пентест согласуется с заказчиком."])

    for password in (None, "", "admin", ADMIN_PASSWORD):
        assert upload(client, "Пресейл Дирекции ИБ.docx", data, password).status_code == 403

    assert not iso.settings.uploads_dir.exists() or not list(iso.settings.uploads_dir.iterdir())
    assert db.row("SELECT COUNT(*) AS n FROM documents")["n"] == 0


def test_upload_saves_to_uploads_dir_and_indexes_clauses(client, iso, monkeypatch):
    """С верным паролем .docx сохраняется в папку загрузок (не в папку регламентов), разбирается,
    и его пункты сразу находятся поиском."""
    from app import main

    monkeypatch.setattr(main, "settings", dataclasses.replace(iso.settings, admin_password=ADMIN_PASSWORD))
    iso.settings.regulations_dir.mkdir(parents=True, exist_ok=True)
    name = "Пресейл Дирекции ИБ.docx"
    data = docx_bytes("Пресейл Дирекции ИБ", [
        "1. Аудит защищённости",
        "1.1. Пентест внешнего периметра согласуется с заказчиком не менее чем за 7 рабочих дней.",
        "1.2. Отчёт об аудите передаётся заказчику только по защищённому каналу.",
        "2. Сопровождение",
        "2.1. Заявки на сопровождение принимает дежурный инженер.",
        "2.2. Срок реакции на критичный инцидент составляет 30 минут.",
        "2.3. Ежемесячная сводка направляется руководителю дирекции.",
    ])  # пунктов несколько: на корпусе из двух записей BM25 даёт нулевой вес любому слову

    assert upload(client, name, data, "wrong-password").status_code == 403
    assert upload(client, name, data).status_code == 403

    response = upload(client, name, data, ADMIN_PASSWORD)

    assert response.status_code == 200, response.text
    assert response.json() == {"title": "Пресейл Дирекции ИБ", "division": "Дирекция ИБ", "clauses": 5}
    assert [p.name for p in iso.settings.uploads_dir.iterdir()] == [name]
    assert (iso.settings.uploads_dir / name).read_bytes() == data
    assert list(iso.settings.regulations_dir.iterdir()) == []  # папка регламентов в контейнере только для чтения
    assert db.row("SELECT division FROM documents WHERE filename = ?", (name,)) == {"division": "Дирекция ИБ"}

    hits = get_index().search(["пентест внешнего периметра"], division=None, k=5)
    assert hits and hits[0].item.kind == "clause" and hits[0].item.clause_no == "1.1"
    assert hits[0].item.doc_title == "Пресейл Дирекции ИБ" and hits[0].item.division == "Дирекция ИБ"


def test_upload_rejects_non_docx_and_cleans_up_corrupt_file(client, iso, monkeypatch):
    """Файл не .docx → 400; испорченный .docx → 400, и в папке загрузок от него ничего не остаётся."""
    from app import main

    monkeypatch.setattr(main, "settings", dataclasses.replace(iso.settings, admin_password=ADMIN_PASSWORD))
    uploads = iso.settings.uploads_dir

    wrong_type = upload(client, "Регламент.txt", b"1. plain text", ADMIN_PASSWORD)
    assert wrong_type.status_code == 400
    assert not uploads.exists() or not list(uploads.iterdir())

    corrupt = upload(client, "Битый регламент.docx", b"this is not a zip archive", ADMIN_PASSWORD)
    assert corrupt.status_code == 400
    assert not uploads.exists() or not list(uploads.iterdir())  # ни самого файла, ни временного *.tmp
    assert db.row("SELECT COUNT(*) AS n FROM documents")["n"] == 0
    assert "Traceback" not in corrupt.text and "zip" not in corrupt.text.lower()


# ---------------------------------------------------------------------- 7. chat_json: ошибки провайдера


def test_chat_json_http_error_does_not_leak_provider_body(iso, monkeypatch):
    """Ошибка HTTP от провайдера → LLMError без текста ответа провайдера; каждая попытка записана в журнал."""
    fake = install_http(monkeypatch, FakeResponse(
        status_code=500, text="secret internal detail", payload={"error": {"message": "secret internal detail"}},
    ))

    with pytest.raises(LLMError) as caught:
        chat_json("планирование", "system", "user", request_id="r_http")

    assert "secret" not in str(caught.value) and "internal detail" not in str(caught.value)
    assert "500" in str(caught.value)
    assert fake.calls and fake.calls[0]["url"] == "http://llm.invalid/v1/chat/completions"
    logged = llm_calls()
    assert len(logged) == len(fake.calls)
    assert all(row["ok"] == 0 and row["request_id"] == "r_http" and row["step"] == "планирование" for row in logged)


def test_chat_json_transport_error_does_not_leak_exception_text(iso, monkeypatch):
    """Сетевая ошибка → одна повторная попытка и LLMError без «сырого» текста исключения (адреса, хосты)."""
    fake = install_http(monkeypatch, httpx.ConnectError("[Errno 11001] getaddrinfo failed for secret-host.internal:8443"))

    with pytest.raises(LLMError) as caught:
        chat_json("ответ", "system", "user", request_id="r_net")

    message = str(caught.value)
    assert "secret-host" not in message and "getaddrinfo" not in message and "11001" not in message
    assert message.strip()
    assert len(fake.calls) == 3
    assert [(row["ok"], row["request_id"]) for row in llm_calls()] == [(0, "r_net")] * 3


def test_chat_json_retries_non_json_reply_with_doubled_max_tokens(iso, monkeypatch):
    """Первый ответ не JSON → вторая попытка уходит с удвоенным max_tokens; обе попытки записаны в журнал."""
    fake = install_http(
        monkeypatch,
        completion("Думаю, что ответ где-то в пункте 2.1, но мне не хватило места", prompt_tokens=100, completion_tokens=300),
        completion('{"action": "answer"}', prompt_tokens=100, completion_tokens=40),
    )

    result = chat_json("ответ", "system", "user", request_id="r_retry", max_tokens=300)

    assert result == {"action": "answer"}
    assert [call["json"]["max_tokens"] for call in fake.calls] == [300, 600]
    assert fake.calls[0]["json"]["messages"] == fake.calls[1]["json"]["messages"]
    logged = llm_calls()
    assert [(r["ok"], r["prompt_tokens"], r["completion_tokens"]) for r in logged] == [(0, 100, 300), (1, 100, 40)]
    assert all(r["request_id"] == "r_retry" and r["step"] == "ответ" and r["model"] == "test-model" for r in logged)


def test_chat_json_success_makes_single_logged_call(iso, monkeypatch):
    """Валидный JSON с первого раза → один запрос с исходным max_tokens и одна запись в журнале."""
    fake = install_http(monkeypatch, completion('{"action": "refuse"}'))

    assert chat_json("планирование", "system", "user", request_id="r_ok", max_tokens=250) == {"action": "refuse"}
    assert [call["json"]["max_tokens"] for call in fake.calls] == [250]
    assert [(r["ok"], r["prompt_tokens"], r["completion_tokens"]) for r in llm_calls()] == [(1, 11, 7)]


@pytest.mark.parametrize("payload", [
    {},
    {"choices": None},
    {"choices": []},
    {"choices": [{}]},
    {"choices": [None]},
    {"choices": [{"message": None}]},
    {"choices": [{"message": {"content": None}}]},
    {"choices": [{"message": {"content": '{"a": 1}'}}], "usage": "n/a"},
    ["не", "объект"],
    None,
], ids=["empty", "choices-null", "choices-empty", "no-message", "choice-null", "message-null", "content-null",
        "usage-string", "list", "null"])
def test_chat_json_malformed_payload_ends_in_llm_error(iso, monkeypatch, payload):
    """Неожиданная структура ответа провайдера заканчивается LLMError, а не AttributeError/KeyError/TypeError."""
    fake = install_http(monkeypatch, FakeResponse(payload=payload))

    with pytest.raises(LLMError):
        chat_json("проверка", "system", "user", request_id="r_bad")

    logged = llm_calls()
    assert len(logged) == len(fake.calls) == 3
    assert all(row["ok"] == 0 for row in logged)


def test_chat_json_non_json_http_body_ends_in_llm_error(iso, monkeypatch):
    """Провайдер вернул 200 с телом не в формате JSON (например, HTML прокси) → LLMError."""
    fake = install_http(monkeypatch, FakeResponse(text="<html>gateway</html>", json_error=ValueError("Expecting value")))

    with pytest.raises(LLMError):
        chat_json("проверка", "system", "user")

    assert len(llm_calls()) == len(fake.calls) == 3


# ---------------------------------------------------------------------- 8. суточный лимит токенов


def spend(prompt_tokens: int, completion_tokens: int, created_at: str | None = None) -> None:
    db.execute(
        "INSERT INTO llm_calls (request_id, step, model, prompt_tokens, completion_tokens, duration_ms, ok, created_at)"
        " VALUES ('r_old', 'ответ', 'test-model', ?, ?, 10, 1, ?)",
        (prompt_tokens, completion_tokens, created_at or db.now()),
    )


def test_daily_token_limit_stops_before_any_http_call(iso, monkeypatch):
    """Суточный лимит токенов исчерпан → LLMError ещё до обращения к провайдеру."""
    monkeypatch.setattr(llm, "settings", dataclasses.replace(iso.settings, daily_token_limit=1000))
    spend(700, 400)  # за сегодня уже 1100 токенов
    fake = install_http(monkeypatch, completion('{"action": "answer"}'))

    with pytest.raises(LLMError) as caught:
        chat_json("планирование", "system", "user", request_id="r_limit")

    assert fake.calls == []
    assert "лимит" in str(caught.value).lower()


def test_daily_token_limit_counts_only_today_and_zero_disables_it(iso, monkeypatch):
    """Лимит считает только сегодняшние токены; значение 0 отключает проверку."""
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    spend(900_000, 900_000, created_at=yesterday)
    spend(300, 200)  # сегодня 500 из 1000

    monkeypatch.setattr(llm, "settings", dataclasses.replace(iso.settings, daily_token_limit=1000))
    fake = install_http(monkeypatch, completion('{"action": "answer"}'))
    assert chat_json("планирование", "system", "user") == {"action": "answer"}
    assert len(fake.calls) == 1

    spend(5000, 5000)
    monkeypatch.setattr(llm, "settings", dataclasses.replace(iso.settings, daily_token_limit=0))
    assert chat_json("планирование", "system", "user") == {"action": "answer"}
    assert len(fake.calls) == 2


# ---------------------------------------------------------------------- 9. extract_json


@pytest.mark.parametrize("text", [
    '<think>Нужно вернуть {"action": "refuse"}?\nНет, вопрос по теме.</think>\n{"action": "answer", "n": 1}',
    'Вот ответ:\n```json\n{"action": "answer", "n": 1}\n```\nНадеюсь, помог.',
    '```\n{"action": "answer", "n": 1}\n```',
    'Ответ: {"action": "answer", "n": 1} — готово.',
    '<think>\nрассуждение\n</think>\nИтог:\n```json\n{\n  "action": "answer",\n  "n": 1\n}\n```',
], ids=["think", "json-fence-with-text", "bare-fence", "text-around", "think-and-fence"])
def test_extract_json_tolerates_wrapping(text):
    """extract_json достаёт объект из ответа с блоком <think>, ограждением ```json и текстом вокруг."""
    assert extract_json(text) == {"action": "answer", "n": 1}


def test_extract_json_tolerates_raw_newline_inside_string():
    """Неэкранированный перевод строки внутри строкового значения не ломает разбор."""
    text = '{"action": "answer", "text": "первая строка\nвторая строка"}'
    assert extract_json(text) == {"action": "answer", "text": "первая строка\nвторая строка"}
    assert extract_json(f"Ответ:\n{text}\nконец")["text"] == "первая строка\nвторая строка"


@pytest.mark.parametrize("text", ["", "просто текст без объекта", '{"action": ', "[1, 2, 3]", '"строка"'],
                         ids=["empty", "plain", "truncated", "array", "string"])
def test_extract_json_raises_llm_error_on_garbage(text):
    """То, что не является JSON-объектом, даёт LLMError, а не исключение разбора."""
    with pytest.raises(LLMError):
        extract_json(text)


# ---------------------------------------------------------------------- 10. эмбеддинги


class FakeEmbedModel:
    """Подмена fastembed.TextEmbedding: запоминает аргументы и отдаёт ненормированные векторы."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []

    def embed(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        return (np.array([3.0 * (n + 1), 4.0 * (n + 1), 0.0]) for n in range(len(texts)))


def make_embedder(model_name: str) -> tuple[Embedder, FakeEmbedModel]:
    embedder, model = Embedder(model_name), FakeEmbedModel()
    embedder._model = model  # модель «уже загружена»: настоящая fastembed не нужна
    return embedder, model


def test_embedder_uses_small_batches_and_normalizes():
    """Embedder.encode считает эмбеддинги пакетами по 8 (иначе не хватает памяти) и возвращает единичные векторы."""
    embedder, model = make_embedder("intfloat/multilingual-e5-small")

    vectors = embedder.encode([f"текст {n}" for n in range(20)], is_query=False)

    assert len(model.calls) == 1 and model.calls[0][1].get("batch_size") == 8
    assert vectors.shape == (20, 3) and vectors.dtype == np.float32
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-6)
    assert np.allclose(vectors[0], [0.6, 0.8, 0.0], atol=1e-6)


def test_embedder_prefixes_only_for_e5_models():
    """Префиксы «query: » / «passage: » добавляются только для моделей семейства e5."""
    e5, e5_model = make_embedder("intfloat/multilingual-e5-small")
    e5.encode(["срок назначения РП"], is_query=True)
    e5.encode(["2.1. Срок назначения"], is_query=False)
    assert [texts for texts, _ in e5_model.calls] == [["query: срок назначения РП"], ["passage: 2.1. Срок назначения"]]

    other, other_model = make_embedder("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
    other.encode(["срок назначения РП"], is_query=True)
    other.encode(["2.1. Срок назначения"], is_query=False)
    assert [texts for texts, _ in other_model.calls] == [["срок назначения РП"], ["2.1. Срок назначения"]]
    assert all(kwargs.get("batch_size") == 8 for _, kwargs in e5_model.calls + other_model.calls)
