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

    mine = {"X-Visitor-Id": "v_" + "a1" * 12}
    stranger = {"X-Visitor-Id": "v_" + "b2" * 12}
    first = [json.loads(line) for line in
             client.post("/api/chat", json={"message": "Можно ли привлекать самозанятых?", "user_email": "user@example.test"},
                         headers=mine).text.splitlines() if line][-1]
    escalated = client.post("/api/escalate", json={"conversation_id": first["conversation_id"]}, headers=mine).json()
    assert escalated["kind"] == "escalated" and escalated["ticket"]["cc"] == "user@example.test"
    ticket_id = escalated["ticket"]["id"]

    mail = client.get("/api/demo-mail", headers=mine).json()
    outgoing = [e for e in mail["emails"] if e["ticket_id"] == ticket_id and e["direction"] == "out"]
    assert outgoing and "user@example.test" in outgoing[0]["cc_addr"]
    assert f"#{ticket_id}]" in outgoing[0]["subject"]
    assert [t for t in mail["tickets"] if t["id"] == ticket_id][0]["mine"] is True

    # Другой браузер видит обращение со скрытым адресом и ответить за службу качества не может
    seen = client.get("/api/demo-mail", headers=stranger).json()
    assert [t for t in seen["tickets"] if t["id"] == ticket_id][0] == {
        **[t for t in mail["tickets"] if t["id"] == ticket_id][0], "user_email": "u***@example.test", "mine": False}
    assert all("user@example.test" not in json.dumps(e, ensure_ascii=False) for e in seen["emails"])
    body = {"ticket_id": ticket_id, "body": "Нет, самозанятых привлекать нельзя: только юридические лица."}
    assert client.post("/api/demo-mail/reply", json=body, headers=stranger).status_code == 403
    assert client.post("/api/demo-mail/reply", json=body).status_code == 403

    reply = client.post("/api/demo-mail/reply", json=body, headers=mine).json()
    assert reply["outcome"] == "learned" and reply["faq_id"]

    ticket = db.row("SELECT status FROM tickets WHERE id = ?", (ticket_id,))
    assert ticket["status"] == "answered"
    updates = client.get(f"/api/conversations/{first['conversation_id']}/updates?after=0").json()["messages"]
    assert updates[-1]["kind"] == "quality_reply"

    from app.retrieval import get_index
    hits = get_index().search(["можно ли привлекать самозанятых"], division=None, k=5, visitor=mine["X-Visitor-Id"])
    assert any(h.item.kind == "faq" for h in hits)  # разъяснение сразу находится поиском — в этом браузере
    others = get_index().search(["можно ли привлекать самозанятых"], division=None, k=5, visitor=stranger["X-Visitor-Id"])
    assert not any(h.item.kind == "faq" for h in others)  # остальным ответ с демо-почты не виден
    assert not any(h.item.kind == "faq" for h in get_index().search(["можно ли привлекать самозанятых"], k=5))

    # Новый диалог в том же браузере видит разъяснение: повторный вопрос в сценарии проверки работает
    _, state = loop.memory.load(None, visitor=mine["X-Visitor-Id"])
    assert any(getattr(i, "kind", "") == "faq" for i in loop._search(["можно ли привлекать самозанятых"], state))


def test_client_limits_keep_service_working(client, monkeypatch):
    """Один посетитель не выбирает общие пределы: лишние адреса почты отбрасываются, вопросы за сутки ограничены."""
    import dataclasses
    from app import main
    monkeypatch.setattr(main, "settings", dataclasses.replace(main.settings, emails_per_client_day=2,
                                                              chat_per_client_day=3, chat_rate_per_minute=0))
    main._client_emails.clear()
    main._day_hits.clear()

    class Fake:
        def __init__(self, ip):
            self.headers = {"x-forwarded-for": ip}
            self.client = None

    one, two = Fake("203.0.113.9"), Fake("203.0.113.10")
    assert main._email_for(one, "a@example.test") == "a@example.test"
    assert main._email_for(one, "b@example.test") == "b@example.test"
    assert main._email_for(one, "c@example.test") == ""          # третий чужой адрес — без копии
    assert main._email_for(one, "a@example.test") == "a@example.test"  # свой адрес по-прежнему работает
    assert main._email_for(two, "c@example.test") == "c@example.test"  # у другого посетителя свой счёт

    codes = [client.post("/api/chat", json={"message": "123"}, headers={"x-forwarded-for": "203.0.113.11"}).status_code
             for _ in range(4)]
    assert codes[3] == 429 and 429 not in codes[:3]
    main._client_emails.clear()
    main._day_hits.clear()


def test_ticket_mail_limit_per_client(monkeypatch, client):
    import dataclasses
    from app.agent import tools
    monkeypatch.setattr(tools, "settings", dataclasses.replace(tools.settings, mail_mode="smtp", tickets_per_client_hour=1))
    sent = []
    import app.mail.outbound as outbound
    monkeypatch.setattr(outbound, "send_escalation", lambda ticket_id: sent.append(ticket_id) or {"delivery": "smtp"})
    tools._client_mail.clear()
    first = tools.create_ticket("c_lim1", "Первый вопрос про смету", "", "нет", "", "", client="k1")
    second = tools.create_ticket("c_lim2", "Второй вопрос про приёмку", "", "нет", "", "", client="k1")
    other = tools.create_ticket("c_lim3", "Третий вопрос про подрядчиков", "", "нет", "", "", client="k2")
    assert first["delivery"] == "smtp" and other["delivery"] == "smtp"
    assert second["delivery"].startswith("limit:") and db.row("SELECT 1 AS x FROM tickets WHERE id = ?", (second["id"],))
    assert sent == [first["id"], other["id"]]
    tools._client_mail.clear()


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
