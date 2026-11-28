"""Память агента: состояние диалога и история сообщений.

Краткосрочная память — состояние диалога (подразделение, число уточнений, текущий вопрос).
Долгосрочная — база разъяснений службы качества (таблица faq) и журнал запросов.
"""
from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field

from .. import db


@dataclass
class State:
    divisions: list[str] = field(default_factory=list)   # подразделения, о которых идёт речь
    all_divisions: bool = False                          # сотрудник не знает подразделение — показываем все варианты
    question: str = ""                                   # текущий вопрос в самостоятельной формулировке
    clarify_count: int = 0                               # сколько уточнений уже задано по текущему вопросу
    clarifications: list[dict] = field(default_factory=list)  # [{"q": вопрос агента, "a": ответ сотрудника}]
    awaiting_clarification: bool = False
    options: list[str] = field(default_factory=list)       # кнопки последнего уточнения: «2» = вторая кнопка
    escalated_message: str = ""                            # сообщение сотрудника, по которому открыто обращение
    escalated_ticket: int = 0


def new_conversation_id() -> str:
    return "c_" + secrets.token_hex(8)


def load(conversation_id: str | None, user_email: str = "") -> tuple[str, State]:
    if conversation_id:
        found = db.row("SELECT state FROM conversations WHERE id = ?", (conversation_id,))
        if found:
            if user_email:
                db.execute("UPDATE conversations SET user_email = ? WHERE id = ?", (user_email, conversation_id))
            data = db.loads(found["state"], {}) or {}
            known = {k: v for k, v in data.items() if k in State.__dataclass_fields__}
            return conversation_id, State(**known)
    conversation_id = conversation_id or new_conversation_id()
    stamp = db.now()
    db.execute(
        "INSERT OR IGNORE INTO conversations (id, user_email, state, created_at, updated_at) VALUES (?,?,?,?,?)",
        (conversation_id, user_email, "{}", stamp, stamp),
    )
    return conversation_id, State()


def save(conversation_id: str, state: State) -> None:
    db.execute("UPDATE conversations SET state = ?, updated_at = ? WHERE id = ?",
               (db.dumps(asdict(state)), db.now(), conversation_id))


def user_email(conversation_id: str) -> str:
    found = db.row("SELECT user_email FROM conversations WHERE id = ?", (conversation_id,))
    return (found or {}).get("user_email", "")


def add_message(conversation_id: str, role: str, content: str, kind: str = "", payload: dict | None = None) -> int:
    return db.execute(
        "INSERT INTO messages (conversation_id, role, kind, content, payload, created_at) VALUES (?,?,?,?,?,?)",
        (conversation_id, role, kind, content, db.dumps(payload or {}), db.now()),
    )


def history(conversation_id: str, limit: int = 6, max_chars: int = 400) -> str:
    """Последние сообщения диалога в компактном виде — для планировщика."""
    found = db.rows(
        "SELECT role, kind, content FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?",
        (conversation_id, limit),
    )
    if not found:
        return "(диалог только начался)"
    lines = []
    for message in reversed(found):
        who = "Сотрудник" if message["role"] == "user" else {
            "clarify": "Помощник (уточняющий вопрос)",
            "escalated": "Помощник (передал вопрос в службу качества)",
            "quality_reply": "Служба качества",
        }.get(message["kind"], "Помощник")
        text = message["content"].strip().replace("\n", " ")
        if len(text) > max_chars:
            text = text[:max_chars].rsplit(" ", 1)[0] + "…"
        lines.append(f"{who}: {text}")
    return "\n".join(lines)
