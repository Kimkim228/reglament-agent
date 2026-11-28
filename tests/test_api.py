"""HTTP-слой: приложение запускается, отдаёт интерфейс и соблюдает контракты, на которые опирается фронтенд."""
import json

import pytest
from fastapi.testclient import TestClient

from app import db
from app.agent import loop


@pytest.fixture(scope="module")
def client(indexed):
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


def test_app_starts_and_serves_pages(client):
    assert client.get("/api/health").json()["ok"] is True
    assert "<html" in client.get("/").text.lower()
    assert client.get("/analytics.html").status_code == 200
    assert client.get("/demo-mail.html").status_code == 200
    assert "Disallow" in client.get("/robots.txt").text


def test_info_lists_documents_and_divisions(client):
    info = client.get("/api/info").json()
    assert {d["division"] for d in info["documents"]} == {"ДБРЦТ", "Техническая дирекция"}
    assert "Дирекция ИБ" in info["divisions"]
    assert info["demo_mail"] is True


def test_chat_streams_steps_then_single_result(client, monkeypatch):
    def fake(step, system, user, request_id="", max_tokens=0, extra=None):
        return {"action": "refuse", "reason": "не по теме"}

    monkeypatch.setattr(loop.llm, "chat_json", fake)
    response = client.post("/api/chat", json={"message": "какая у меня премия?"})
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    assert [e["type"] for e in events] == ["step", "result"]
    result = events[-1]
    assert result["kind"] == "refused" and result["conversation_id"] and isinstance(result["message_id"], int)

    updates = client.get(f"/api/conversations/{result['conversation_id']}/updates?after=0").json()["messages"]
    assert [m["role"] for m in updates] == ["user", "assistant"]
    assert updates[1]["payload"]["text"] == result["text"]  # по payload интерфейс восстанавливает диалог


def test_chat_returns_error_result_when_model_fails(client, monkeypatch):
    def broken(*args, **kwargs):
        raise loop.LLMError("нет связи")

    monkeypatch.setattr(loop.llm, "chat_json", broken)
    events = [json.loads(line) for line in client.post("/api/chat", json={"message": "вопрос"}).text.splitlines() if line]
    assert events[-1]["type"] == "result" and events[-1]["kind"] == "error"


def test_unknown_conversation_is_404(client):
    assert client.get("/api/conversations/c_missing/updates").status_code == 404
    assert client.post("/api/escalate", json={"conversation_id": "c_missing"}).status_code == 404


def test_empty_message_is_rejected(client):
    assert client.post("/api/chat", json={"message": ""}).status_code == 422


def test_escalation_and_demo_reply_teach_the_agent(client, monkeypatch):
    """Полный цикл без модели: вопрос → эскалация → ответ службы качества → разъяснение в базе и в чате."""
    def broken(*args, **kwargs):
        raise loop.LLMError("модель недоступна")

    monkeypatch.setattr(loop.llm, "chat_json", broken)
    import app.mail.learner as learner
    monkeypatch.setattr(learner, "chat_json", broken)

    first = [json.loads(line) for line in
             client.post("/api/chat", json={"message": "Можно ли привлекать самозанятых?", "user_email": "user@example.test"}
                         ).text.splitlines() if line][-1]
    escalated = client.post("/api/escalate", json={"conversation_id": first["conversation_id"]}).json()
    assert escalated["kind"] == "escalated" and escalated["ticket"]["cc"] == "user@example.test"
    ticket_id = escalated["ticket"]["id"]

    mail = client.get("/api/demo-mail").json()
    outgoing = [e for e in mail["emails"] if e["ticket_id"] == ticket_id and e["direction"] == "out"]
    assert outgoing and "user@example.test" in outgoing[0]["cc_addr"]
    assert f"#{ticket_id}]" in outgoing[0]["subject"]

    reply = client.post("/api/demo-mail/reply",
                        json={"ticket_id": ticket_id, "body": "Нет, самозанятых привлекать нельзя: только юридические лица."}).json()
    assert reply["outcome"] == "learned" and reply["faq_id"]

    ticket = db.row("SELECT status FROM tickets WHERE id = ?", (ticket_id,))
    assert ticket["status"] == "answered"
    updates = client.get(f"/api/conversations/{first['conversation_id']}/updates?after=0").json()["messages"]
    assert updates[-1]["kind"] == "quality_reply"

    from app.retrieval import get_index
    hits = get_index().search(["можно ли привлекать самозанятых"], division=None, k=5)
    assert any(h.item.kind == "faq" for h in hits)  # разъяснение сразу находится поиском


def test_upload_requires_admin_password(client):
    response = client.post("/api/admin/upload", files={"file": ("x.docx", b"data")})
    assert response.status_code == 403


def test_chat_rate_limit_per_ip(client, monkeypatch):
    import dataclasses
    from app import main
    monkeypatch.setattr(main, "settings", dataclasses.replace(main.settings, chat_rate_per_minute=2))
    main._rate_hits.clear()
    headers = {"x-forwarded-for": "203.0.113.7"}
    codes = [client.post("/api/chat", json={"conversation_id": None, "message": "123", "user_email": ""},
                         headers=headers).status_code for _ in range(3)]
    assert codes[2] == 429 and 429 not in codes[:2]
    other = client.post("/api/chat", json={"conversation_id": None, "message": "123", "user_email": ""},
                        headers={"x-forwarded-for": "203.0.113.8"})
    assert other.status_code != 429
    main._rate_hits.clear()
