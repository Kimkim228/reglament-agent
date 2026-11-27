# Внутренние контракты модулей

Документ фиксирует интерфейсы между частями системы. Код синхронный: FastAPI выполняет
обработчики в пуле потоков, фоновый опрос почты идёт в отдельном потоке.

## Общие модули (готовы)

- `app/config.py` — `settings` (все параметры из `.env`).
- `app/db.py` — SQLite. `db.rows(sql, params)`, `db.row(...)`, `db.execute(...) -> lastrowid`, `db.tx()`, `db.now()`, `db.dumps/loads`.
  Таблицы: `documents`, `chunks`, `faq`, `conversations`, `messages`, `tickets`, `emails`, `llm_calls`, `queries`, `embeddings` — схема в начале файла.
- `app/llm.py` — `chat_json(step, system, user, request_id="", max_tokens=900) -> dict`, бросает `LLMError`.
- `app/retrieval.py` — `get_index()`; `index.search(queries: list[str], division: str | None, k) -> list[Hit]`;
  `Hit.item` — `Item(key, kind='clause'|'faq', division, doc_title, clause_no, section_title, text, label, meta)`;
  `index.rebuild()` — перестроить после добавления разъяснения или документа.
- `app/ingest.py` — `load_division_rules()` (`.names`, `.common`, `.is_specific(d)`, `.short(d)`).

## Агент

`app/agent/loop.py`

```python
def run(conversation_id: str | None, message: str, user_email: str = "") -> Iterator[dict]
```

Генератор событий. Промежуточные: `{"type": "step", "text": "Ищу в регламентах…"}`.
Последнее событие — результат:

```json
{
  "type": "result",
  "conversation_id": "c_ab12…",
  "message_id": 17,
  "kind": "answer | clarify | escalated | refused | error",
  "text": "ответ простым текстом (для мессенджера)",
  "statements": [
    {"text": "…", "division": "ДБРЦТ",
     "sources": [{"key": "DBR:1.5", "kind": "clause | faq", "label": "«Проектная деятельность ДБРЦТ», п. 1.5",
                  "doc_title": "…", "clause_no": "1.5", "division": "ДБРЦТ", "quote": "дословная цитата", "text": "полный текст пункта"}]}
  ],
  "caveat": "оговорка или пустая строка",
  "see_also": ["название регламента, на который ссылается пункт"],
  "options": ["варианты ответа на уточняющий вопрос"],
  "ticket": {"id": 3, "quality_email": "…", "cc": "…", "delivery": "smtp | demo"},
  "can_escalate": true,
  "usage": {"llm_calls": 3, "prompt_tokens": 5200, "completion_tokens": 410, "llm_ms": 4100, "cost_rub": 0.21, "duration_ms": 4300},
  "trace": [{"step": "планирование", "detail": "…"}]
}
```

`def escalate(conversation_id: str, user_email: str = "", reason: str = "по запросу пользователя") -> dict` —
эскалация последнего вопроса по кнопке; возвращает такой же объект результата с `kind = "escalated"`.

## Почта

`app/mail/outbound.py`

```python
def send_escalation(ticket_id: int) -> dict   # {"delivery": "smtp"|"demo"|"error:…", "message_id": "<…>", "email_id": 12}
```

Письмо в службу качества (`settings.quality_email`), пользователь (`tickets.user_email`) в копии.
Письмо всегда сохраняется в `emails` (direction=`out`), `tickets.message_id` заполняется.
`settings.mail_mode == "smtp"` — реальная отправка; `"demo"` — только запись в базу.

`app/mail/inbound.py`

```python
def ingest_reply(from_addr: str, subject: str, body: str, message_id: str = "", in_reply_to: str = "",
                 references: str = "", delivery: str = "imap") -> dict
# {"outcome": "learned"|"interim"|"ignored"|"unmatched", "ticket_id": 3 | None, "faq_id": 5 | None, "email_id": 13}
def start_poller() -> None   # фоновый поток опроса IMAP; ничего не делает, если IMAP не настроен
def poll_once() -> int       # обработать новые письма, вернуть их число
```

`app/mail/learner.py`

```python
def learn_from_reply(ticket: dict, reply_text: str, author: str) -> dict
# {"outcome": "learned"|"interim", "faq_id": int | None, "answer": str, "conflict_note": str}
```

При `learned`: запись в `faq`, `tickets.status='answered'`, `index.rebuild()`, в диалог добавляется сообщение
`messages(role='assistant', kind='quality_reply')` с ответом службы качества.

## HTTP API (`app/main.py`)

| Метод | Путь | Тело / параметры | Ответ |
|---|---|---|---|
| POST | `/api/chat` | `{conversation_id?, message, user_email?}` | поток NDJSON: события агента, последнее — результат |
| POST | `/api/escalate` | `{conversation_id, user_email?}` | объект результата |
| GET | `/api/conversations/{id}/updates?after=<message_id>` | — | `{"messages": [{id, role, kind, content, payload, created_at}]}` |
| GET | `/api/info` | — | `{quality_email, mail_mode, demo_mail, model, embed_model, divisions: [..], documents: [{title, division, clauses}]}` |
| GET | `/api/analytics` | — | см. ниже |
| GET | `/api/demo-mail` | — | `{enabled, quality_email, emails: [...], tickets: [...]}` |
| POST | `/api/demo-mail/reply` | `{ticket_id, body, from_addr?}` | `{outcome, faq_id, ticket_id}` |
| POST | `/api/admin/upload` | multipart `file`, заголовок `X-Admin-Password` | `{title, division, clauses}` |

`/api/analytics`:

```json
{
  "totals": {"queries": 0, "answer": 0, "clarify": 0, "escalated": 0, "refused": 0, "error": 0,
             "tickets_open": 0, "tickets_answered": 0, "faq": 0},
  "unanswered": [{"question": "…", "count": 2, "last_at": "…", "status": "open | answered"}],
  "repeated": [{"question": "…", "count": 3}],
  "top_documents": [{"title": "…", "count": 12}],
  "top_sections": [{"doc_title": "…", "section": "1. …", "count": 5}],
  "cost": {"requests": 0, "avg_llm_calls": 0, "avg_prompt_tokens": 0, "avg_completion_tokens": 0, "avg_cost_rub": 0,
           "avg_duration_ms": 0, "by_step": [{"step": "ответ", "calls": 0, "prompt_tokens": 0, "completion_tokens": 0}]},
  "recent": [{"created_at": "…", "question": "…", "outcome": "answer", "division": "…", "steps": 3, "duration_ms": 4200}]
}
```

`/api/demo-mail`: `emails[]` — `{id, ticket_id, direction: "out"|"in", from_addr, to_addr, cc_addr, subject, body, delivery, outcome, created_at}`,
`tickets[]` — `{id, question, status, user_email, created_at, answered_at}`.
