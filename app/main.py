"""HTTP API и раздача веб-интерфейса. Описание контрактов — docs/CONTRACTS.md."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Iterator

import time

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, llm
from .agent import loop as agent
from .config import ROOT, settings
from .ingest import ingest_dir, ingest_file, load_division_rules
from .retrieval import get_index

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

WEB_DIR = ROOT / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.connect()
    if not db.row("SELECT 1 AS x FROM documents LIMIT 1"):
        for directory in (settings.regulations_dir, settings.uploads_dir):
            if directory.exists():
                try:
                    log.info("Проиндексировано документов из %s: %d", directory, len(ingest_dir(directory)))
                except Exception:  # один битый файл не должен мешать запуску
                    log.exception("Ошибка индексации папки %s", directory)
    get_index()
    try:
        from .mail.inbound import start_poller

        start_poller()
    except Exception:
        log.exception("Почтовый опрос не запущен")
    yield


app = FastAPI(title="Помощник по регламентам", lifespan=lifespan)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = Field(default=None, max_length=64)
    user_email: str = Field(default="", max_length=254)


class EscalateRequest(BaseModel):
    conversation_id: str = Field(max_length=64)
    user_email: str = Field(default="", max_length=254)


class DemoReply(BaseModel):
    ticket_id: int
    body: str = Field(min_length=1, max_length=8000)
    from_addr: str = ""


RE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _email(value: str) -> str:
    value = (value or "").strip()
    return value if RE_EMAIL.match(value) else ""


# --------------------------------------------------------------------------- чат

RATE_WINDOW_SECONDS = 60
_rate_hits: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")  # стенд за Caddy: настоящий адрес — первый в списке
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")


RE_VISITOR = re.compile(r"^v_[0-9a-f]{16,40}$")
_CLIENT_SALT = secrets.token_hex(16)  # ключ посетителя нельзя связать с IP: соль живёт только в памяти процесса
_day_hits: dict[str, tuple[str, int]] = {}
_client_emails: dict[str, dict[str, float]] = {}
EMAIL_WINDOW_SECONDS = 24 * 3600


def _visitor(request: Request) -> str:
    """Случайный идентификатор браузера из localStorage (заголовок X-Visitor-Id). Нигде не показывается."""
    value = (request.headers.get("x-visitor-id") or "").strip().lower()
    return value if RE_VISITOR.match(value) else ""


def _is_internal(request: Request) -> bool:
    return (not request.headers.get("x-forwarded-for") and request.client is not None
            and request.client.host in ("127.0.0.1", "::1"))


def _client_key(request: Request) -> str:
    """Обезличенный ключ посетителя для пределов. Для служебных вызовов изнутри сервера — пусто (без пределов)."""
    if _is_internal(request):
        return ""
    return hashlib.sha256((_CLIENT_SALT + _client_ip(request)).encode()).hexdigest()[:16]


def _email_for(request: Request, value: str) -> str:
    """Адрес «Ваша почта». С одного адреса посетителя — не больше EMAILS_PER_CLIENT_DAY разных адресов в сутки:
    стенд не должен рассылать письма на чужие адреса. Сверх предела вопрос обрабатывается, но без копии на почту."""
    email = _email(value)
    limit, client = settings.emails_per_client_day, _client_key(request)
    if not email or limit <= 0 or not client:
        return email
    now = time.monotonic()
    used = {e: t for e, t in _client_emails.get(client, {}).items() if now - t < EMAIL_WINDOW_SECONDS}
    key = email.lower()
    if key not in used and len(used) >= limit:
        log.warning("Посетитель превысил предел %d адресов почты в сутки — адрес не используется", limit)
        _client_emails[client] = used
        return ""
    used[key] = now
    _client_emails[client] = used
    if len(_client_emails) > 5000:
        for k in [k for k, v in _client_emails.items() if not v or now - max(v.values()) > EMAIL_WINDOW_SECONDS]:
            _client_emails.pop(k, None)
    return email


def _check_daily(request: Request) -> None:
    """Не больше CHAT_PER_CLIENT_DAY вопросов в сутки с одного адреса: суточный предел токенов общий для всех."""
    limit, client = settings.chat_per_client_day, _client_key(request)
    if limit <= 0 or not client:
        return
    day = time.strftime("%Y-%m-%d", time.gmtime())
    seen_day, count = _day_hits.get(client, (day, 0))
    if seen_day != day:
        count = 0
    if count >= limit:
        raise HTTPException(429, "На сегодня с вашего адреса задано слишком много вопросов. Попробуйте завтра.")
    _day_hits[client] = (day, count + 1)
    if len(_day_hits) > 20000:
        for k in [k for k, v in _day_hits.items() if v[0] != day]:
            _day_hits.pop(k, None)


def _check_rate(request: Request) -> None:
    limit = settings.chat_rate_per_minute
    if limit <= 0:
        return
    if _is_internal(request):
        return  # служебные вызовы изнутри сервера (проверочные прогоны); внешние запросы идут через прокси
    now = time.monotonic()
    key = _client_ip(request)
    hits = [t for t in _rate_hits.get(key, []) if now - t < RATE_WINDOW_SECONDS]
    if len(hits) >= limit:
        raise HTTPException(429, "Слишком много вопросов подряд — подождите минуту и спросите снова.")
    hits.append(now)
    _rate_hits[key] = hits
    if len(_rate_hits) > 5000:  # память не растёт бесконечно
        for k in [k for k, v in _rate_hits.items() if not v or now - v[-1] > RATE_WINDOW_SECONDS]:
            _rate_hits.pop(k, None)


@app.post("/api/chat")
def chat(request: ChatRequest, http: Request) -> StreamingResponse:
    _check_rate(http)
    _check_daily(http)
    email, visitor, client = _email_for(http, request.user_email), _visitor(http), _client_key(http)

    def stream() -> Iterator[bytes]:
        for event in agent.run(request.conversation_id, request.message, email, visitor=visitor, client=client):
            yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")

    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/escalate")
def escalate(request: EscalateRequest, http: Request) -> dict:
    if not db.row("SELECT 1 AS x FROM conversations WHERE id = ?", (request.conversation_id,)):
        raise HTTPException(404, "Диалог не найден")
    _check_rate(http)
    return agent.escalate(request.conversation_id, _email_for(http, request.user_email),
                          visitor=_visitor(http), client=_client_key(http))


@app.get("/api/conversations/{conversation_id}/updates")
def updates(conversation_id: str, after: int = 0) -> dict:
    if not db.row("SELECT 1 AS x FROM conversations WHERE id = ?", (conversation_id,)):
        raise HTTPException(404, "Диалог не найден")
    messages = db.rows(
        "SELECT id, role, kind, content, payload, created_at FROM messages"
        " WHERE conversation_id = ? AND id > ? ORDER BY id",
        (conversation_id, after),
    )
    for message in messages:
        message["payload"] = db.loads(message["payload"], {})
    return {"messages": messages}


@app.get("/api/info")
def info() -> dict:
    documents = db.rows(
        "SELECT d.title, d.division, COUNT(c.id) AS clauses FROM documents d LEFT JOIN chunks c ON c.doc_id = d.id"
        " GROUP BY d.id ORDER BY d.division, d.title"
    )
    return {
        "quality_email": settings.quality_email,
        "mail_mode": settings.mail_mode,
        "demo_mail": settings.demo_mail_enabled,
        "model": settings.llm_model,
        "embed_model": settings.embed_model if get_index().vectors is not None else "",
        "divisions": load_division_rules().names,
        "documents": documents,
        "faq": (db.row("SELECT COUNT(*) AS n FROM faq WHERE active = 1") or {}).get("n", 0),
    }


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "llm": settings.llm_configured, "items": len(get_index().items)}


# --------------------------------------------------------------------------- аналитика

@app.get("/api/analytics")
def analytics() -> dict:
    totals = {key: 0 for key in ("queries", "answer", "clarify", "escalated", "refused", "error")}
    for found in db.rows("SELECT outcome, COUNT(*) AS n FROM queries GROUP BY outcome"):
        totals[found["outcome"]] = found["n"]
        totals["queries"] += found["n"]
    tickets = {r["status"]: r["n"] for r in db.rows("SELECT status, COUNT(*) AS n FROM tickets GROUP BY status")}
    totals["tickets_open"] = tickets.get("open", 0)
    totals["tickets_answered"] = tickets.get("answered", 0)
    totals["faq"] = (db.row("SELECT COUNT(*) AS n FROM faq WHERE active = 1") or {}).get("n", 0)

    unanswered = db.rows(
        "SELECT question, COUNT(*) AS count, MAX(created_at) AS last_at,"
        " CASE WHEN SUM(status = 'open') > 0 THEN 'open' ELSE 'answered' END AS status"
        " FROM tickets GROUP BY lower(question) ORDER BY count DESC, last_at DESC LIMIT 30"
    )
    repeated = db.rows(
        "SELECT MIN(standalone) AS question, COUNT(*) AS count FROM queries"
        " WHERE standalone != '' AND outcome IN ('answer', 'escalated')"
        " GROUP BY lower(standalone) HAVING COUNT(*) > 1 ORDER BY count DESC LIMIT 20"
    )

    document_hits: dict[str, int] = {}
    section_hits: dict[tuple[str, str], int] = {}
    chunk_meta = {
        r["id"]: r for r in db.rows(
            "SELECT c.id, c.section_no, c.section_title, d.title FROM chunks c JOIN documents d ON d.id = c.doc_id")
    }
    for found in db.rows("SELECT cited FROM queries WHERE outcome = 'answer'"):
        for key in set(db.loads(found["cited"], []) or []):
            meta = chunk_meta.get(key)
            if not meta:
                title, section = "Разъяснения службы качества", "—"
            else:
                title, section = meta["title"], f"{meta['section_no']}. {meta['section_title']}"
            document_hits[title] = document_hits.get(title, 0) + 1
            section_hits[(title, section)] = section_hits.get((title, section), 0) + 1

    per_request = db.row(
        "SELECT COUNT(*) AS requests, AVG(calls) AS calls, AVG(p) AS p, AVG(c) AS c FROM ("
        " SELECT request_id, COUNT(*) AS calls, SUM(prompt_tokens) AS p, SUM(completion_tokens) AS c"
        " FROM llm_calls WHERE request_id LIKE 'r_%' GROUP BY request_id)"
    ) or {}
    avg_p, avg_c = per_request.get("p") or 0, per_request.get("c") or 0
    duration = db.row("SELECT AVG(duration_ms) AS ms FROM queries WHERE steps > 0") or {}
    cost = {
        "requests": per_request.get("requests") or 0,
        "avg_llm_calls": round(per_request.get("calls") or 0, 2),
        "avg_prompt_tokens": round(avg_p),
        "avg_completion_tokens": round(avg_c),
        "avg_cost_rub": llm.cost_rub(avg_p, avg_c),
        "avg_duration_ms": round(duration.get("ms") or 0),
        "by_step": db.rows(
            "SELECT step, COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens"
            " FROM llm_calls GROUP BY step ORDER BY SUM(prompt_tokens) DESC"),
    }

    return {
        "totals": totals,
        "unanswered": unanswered,
        "repeated": repeated,
        "top_documents": [{"title": t, "count": n} for t, n in sorted(document_hits.items(), key=lambda x: -x[1])[:10]],
        "top_sections": [{"doc_title": k[0], "section": k[1], "count": n}
                         for k, n in sorted(section_hits.items(), key=lambda x: -x[1])[:10]],
        "cost": cost,
        "recent": db.rows("SELECT created_at, question, outcome, division, steps, duration_ms FROM queries"
                          " ORDER BY id DESC LIMIT 30"),
    }


# --------------------------------------------------------------------------- демо-почта

RE_ANY_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _mask_emails(text: str) -> str:
    """Чужие адреса на публичной странице скрываются: «ivan.petrov@mail.ru» → «i***@mail.ru». Адреса бота и
    службы качества остаются: они и так указаны в описании стенда."""
    public = settings.allowed_quality_senders | {settings.bot_email.lower()}

    def hide(match: re.Match) -> str:
        address = match.group(0)
        if address.lower() in public:
            return address
        local, _, domain = address.partition("@")
        return f"{local[:1]}***@{domain}"

    return RE_ANY_EMAIL.sub(hide, text or "")


def _ticket_owners(ticket_ids: list[int]) -> dict[int, str]:
    """{обращение: браузер, в котором начат диалог}."""
    if not ticket_ids:
        return {}
    marks = ",".join("?" * len(ticket_ids))
    return {r["id"]: r["visitor"] or "" for r in db.rows(
        f"SELECT t.id, c.visitor FROM tickets t LEFT JOIN conversations c ON c.id = t.conversation_id"
        f" WHERE t.id IN ({marks})", ticket_ids)}


@app.get("/api/demo-mail")
def demo_mail(http: Request) -> dict:
    """Имитация почтового клиента службы качества. Обращения из этого браузера показываются полностью, и на них
    можно ответить; чужие — только для просмотра, со скрытыми адресами сотрудников."""
    if not settings.demo_mail_enabled:
        return {"enabled": False, "quality_email": settings.quality_email, "emails": [], "tickets": []}
    visitor = _visitor(http)
    emails = db.rows("SELECT id, ticket_id, direction, from_addr, to_addr, cc_addr, subject, body, delivery, outcome,"
                     " created_at FROM emails WHERE ticket_id IS NOT NULL ORDER BY id DESC LIMIT 200")
    tickets = db.rows("SELECT id, question, status, user_email, created_at, answered_at FROM tickets"
                      " ORDER BY id DESC LIMIT 100")
    owners = _ticket_owners(sorted({t["id"] for t in tickets} | {e["ticket_id"] for e in emails}))
    mine = {tid for tid, owner in owners.items() if visitor and owner == visitor}
    for ticket in tickets:
        ticket["mine"] = ticket["id"] in mine
        if not ticket["mine"]:
            ticket["user_email"] = _mask_emails(ticket["user_email"])
    for item in emails:
        if item["ticket_id"] not in mine:
            for key in ("from_addr", "to_addr", "cc_addr", "subject", "body"):
                item[key] = _mask_emails(item[key])
    return {"enabled": True, "quality_email": settings.quality_email, "emails": emails, "tickets": tickets}


@app.post("/api/demo-mail/reply")
def demo_mail_reply(reply: DemoReply, http: Request) -> dict:
    """Имитация ответа из почтового клиента: письмо проходит тот же обработчик, что и пришедшее по IMAP.

    Ответить можно только на обращение, созданное в этом же браузере, и разъяснение видно только этому браузеру:
    посетитель публичного стенда не может ни ответить за службу качества на чужой вопрос, ни подменить ответы бота
    для остальных. Ответы настоящей службы качества по почте видны всем, как и раньше.
    """
    if not settings.demo_mail_enabled:
        raise HTTPException(403, "Демо-почта отключена")
    ticket = db.row("SELECT * FROM tickets WHERE id = ?", (reply.ticket_id,))
    if not ticket:
        raise HTTPException(404, "Обращение не найдено")
    visitor = _visitor(http)
    if not visitor or _ticket_owners([ticket["id"]]).get(ticket["id"]) != visitor:
        raise HTTPException(403, "На демо-почте можно ответить только на обращение, созданное в этом браузере. "
                                 "Задайте вопрос в чате этого браузера — обращение появится здесь.")
    if ticket["status"] != "open":
        raise HTTPException(409, "По этому обращению ответ уже получен")
    from .mail.inbound import ingest_reply

    question = ticket["question"]
    outcome = ingest_reply(
        from_addr=settings.quality_email,
        subject=f"Re: [Вопрос по регламентам #{ticket['id']}] {question[:80]}",
        body=reply.body,
        in_reply_to=ticket["message_id"],
        delivery="demo",
        visitor=visitor,
    )
    conflict = ""
    if outcome.get("faq_id"):
        conflict = (db.row("SELECT conflict_note FROM faq WHERE id = ?", (outcome["faq_id"],)) or {}).get("conflict_note", "")
    return {"outcome": outcome.get("outcome"), "faq_id": outcome.get("faq_id"), "ticket_id": ticket["id"],
            "conflict_note": conflict}


# --------------------------------------------------------------------------- загрузка документов

@app.post("/api/admin/upload")
def upload(file: UploadFile = File(...), x_admin_password: str = Header(default="")) -> dict:
    """Добавление или обновление регламента без правки кода. Доступ — по паролю администратора."""
    if not settings.admin_password or x_admin_password != settings.admin_password:
        raise HTTPException(403, "Неверный пароль администратора")
    name = Path(file.filename or "").name
    if not name.lower().endswith(".docx"):
        raise HTTPException(400, "Поддерживаются только файлы .docx")
    # Папка регламентов в контейнере подключена только для чтения, поэтому загрузки лежат в томе данных
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    temporary = settings.uploads_dir / (name + ".tmp")
    with temporary.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    target = settings.uploads_dir / name
    try:
        temporary.replace(target)
        parsed = ingest_file(target)
    except Exception:
        log.exception("Не удалось разобрать загруженный файл %s", name)
        target.unlink(missing_ok=True)
        raise HTTPException(400, "Не удалось разобрать документ") from None
    get_index().rebuild()
    return {"title": parsed.title, "division": parsed.division, "clauses": len(parsed.chunks)}


# --------------------------------------------------------------------------- статика

@app.exception_handler(Exception)
async def unhandled(_, error: Exception) -> JSONResponse:
    log.exception("Необработанная ошибка: %s", error)
    return JSONResponse({"detail": "Внутренняя ошибка сервера"}, status_code=500)


@app.get("/robots.txt", response_model=None)
def robots() -> FileResponse:
    path = WEB_DIR / "robots.txt"
    if not path.exists():
        raise HTTPException(404, "not found")
    return FileResponse(path, media_type="text/plain")


@app.middleware("http")
async def no_stale_pages(request, call_next):
    """Страницы, стили и скрипт всегда перепроверяются: после обновления стенда браузер не смешивает старое и новое."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
