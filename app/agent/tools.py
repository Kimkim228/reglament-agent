"""Инструменты агента: поиск, чтение соседних пунктов, эскалация, а также подготовка контекста для модели."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from .. import db
from ..config import settings
from ..glossary import _has_abbr, load_glossary
from ..textnorm import lemmas
from ..ingest import DivisionRules, load_division_rules
from ..retrieval import Item, get_index

log = logging.getLogger(__name__)


class Fragments:
    """Реестр фрагментов, показанных модели в рамках одного запроса: F1, F2 … → пункт.

    Модель может цитировать только то, что есть в реестре, — это проверяет verify.check_statements.
    """

    def __init__(self) -> None:
        self.by_alias: dict[str, Item] = {}
        self._alias_of: dict[str, str] = {}

    def add(self, items: list[Item]) -> list[str]:
        added = []
        for item in items:
            if item.key in self._alias_of:
                continue
            alias = f"F{len(self.by_alias) + 1}"
            self.by_alias[alias] = item
            self._alias_of[item.key] = alias
            added.append(alias)
        return added

    def __len__(self) -> int:
        return len(self.by_alias)

    def render(self) -> str:
        if not self.by_alias:
            return "(поиск ничего не нашёл)"
        return "\n\n".join(_render(alias, item) for alias, item in self.by_alias.items())

    def divisions(self, rules: DivisionRules) -> list[str]:
        return list(dict.fromkeys(i.division for i in self.by_alias.values() if rules.is_specific(i.division)))


def _render(alias: str, item: Item) -> str:
    if item.kind == "glossary":
        return f"[{alias}] Глоссарий сокращений (утверждён заказчиком)\n{item.text}"
    if item.kind == "faq":
        meta = item.meta or {}
        head = f"[{alias}] Разъяснение службы качества от {meta.get('date', '')}"
        if meta.get("related_label"):
            head += f" | к регламенту {meta['related_label']}"
        if item.division:
            head += f" | подразделение: {item.division}"
        body = item.text
        if meta.get("conflict_note"):
            body += (f"\nВНИМАНИЕ: это разъяснение расходится с регламентом — {meta['conflict_note']}. "
                     "Регламент главнее: не используй это разъяснение как источник, отвечай по пункту регламента.")
        return f"{head}\n{body}"
    head = (f"[{alias}] «{item.doc_title}» | подразделение: {item.division} | "
            f"раздел {item.section_no}. {item.section_title} | п. {item.clause_no}")
    lead = f"\n(контекст: {item.parent_lead})" if item.parent_lead else ""
    return f"{head}{lead}\n{item.text}"


def glossary_items(text: str) -> list[Item]:
    """Записи официального глоссария для терминов, названных в вопросе: «что такое ТКП», «кто такой проджект»."""
    found = []
    for term in load_glossary().matched(text):
        if term.abbr == term.full:  # разговорные синонимы без сокращения — не часть глоссария заказчика
            continue
        found.append(Item(key=f"GLOSS:{term.abbr}", kind="glossary", division="", doc_code="GLOSS",
                          doc_title="Глоссарий сокращений", section_no="", section_title="", clause_no="",
                          parent_lead="", text=f"{term.abbr} — {term.full}"))
    return found[:4]


def glossary_block(items: list[Item]) -> str:
    """Сокращения, которые встречаются в показанных модели фрагментах, с официальной расшифровкой."""
    text = "\n".join(i.text for i in items)
    text_lemmas = lemmas(text)
    lines = [f"{t.abbr} — {t.full}" for t in load_glossary().terms
             if t.abbr != t.full and _has_abbr(text, text_lemmas, t)]
    return "\n".join(lines) if lines else "(сокращений нет)"


def search(queries: list[str], division: str | None, k: int | None = None, visitor: str = "") -> list[Item]:
    return [hit.item for hit in get_index().search(queries, division=division, k=k, visitor=visitor)]


def get_item(key: str) -> Item | None:
    return get_index().get(key)


def get_neighbors(key: str, radius: int = 1) -> list[Item]:
    return get_index().neighbors(key, radius=radius)


def read_neighbors(key: str) -> list[Item]:
    return get_index().neighbors(key, radius=2)


@lru_cache(maxsize=1)
def rules() -> DivisionRules:
    return load_division_rules()


DUPLICATE_STOP = {"какой", "кто", "что", "сколько", "можно", "нужно", "надо", "если", "когда", "как", "где", "почему",
                  "ли", "это", "этот", "весь", "мой", "наш", "быть", "который", "проект", "регламент", "срок"}


def _open_duplicate(conversation_id: str, question: str, division: str = "") -> dict | None:
    """Открытое обращение того же диалога с тем же вопросом и подразделением. Модель каждый раз переформулирует
    вопрос, поэтому сравниваются значимые слова; служебные слова и другое подразделение — уже другой вопрос."""
    words = {w for w in lemmas(question) if len(w) > 2 and w not in DUPLICATE_STOP}
    for ticket in db.rows("SELECT * FROM tickets WHERE conversation_id = ? AND status = 'open' ORDER BY id DESC",
                          (conversation_id,)):
        if ticket["question"] == question:
            return ticket
        if (ticket["division"] or "") != (division or ""):
            continue
        other = {w for w in lemmas(ticket["question"]) if len(w) > 2 and w not in DUPLICATE_STOP}
        if words and other and len(words & other) / len(words | other) >= 0.75:
            return ticket
    return None


_client_mail: dict[str, list[float]] = {}
_client_mail_lock = threading.Lock()


def _client_over_limit(client: str) -> bool:
    """Посетитель уже отправил TICKETS_PER_CLIENT_HOUR писем за час. Иначе засчитывает ещё одно письмо."""
    limit = settings.tickets_per_client_hour
    if not client or limit <= 0:
        return False
    now = time.monotonic()
    with _client_mail_lock:
        hits = [t for t in _client_mail.get(client, []) if now - t < 3600]
        if len(hits) >= limit:
            _client_mail[client] = hits
            return True
        hits.append(now)
        _client_mail[client] = hits
        if len(_client_mail) > 5000:
            for key in [k for k, v in _client_mail.items() if not v or now - v[-1] > 3600]:
                _client_mail.pop(key, None)
    return False


def create_ticket(conversation_id: str, question: str, context: str, reason: str, division: str, user_email: str,
                  client: str = "") -> dict:
    """Инструмент «эскалация»: создаёт обращение и отправляет письмо в службу качества.

    client — обезличенный ключ посетителя: один посетитель не может выбрать часовой предел писем за всех.
    """
    existing = _open_duplicate(conversation_id, question, division)
    if existing:
        return {"id": existing["id"], "quality_email": settings.quality_email, "cc": existing["user_email"],
                "delivery": "повторно не отправлялось", "duplicate": True}
    ticket_id = db.execute(
        "INSERT INTO tickets (conversation_id, question, context, reason, division, user_email, status, created_at)"
        " VALUES (?,?,?,?,?,?, 'open', ?)",
        (conversation_id, question, context, reason, division, user_email, db.now()),
    )
    # Публичный стенд не должен превращаться в рассылку: сверх часового лимита обращение сохраняется без письма
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    recent = (db.row("SELECT COUNT(*) AS n FROM tickets WHERE created_at >= ?", (hour_ago,)) or {"n": 0})["n"]
    if settings.mail_mode in ("smtp", "http") and settings.max_tickets_per_hour and recent > settings.max_tickets_per_hour:
        log.warning("Обращение %s сохранено без письма: превышен лимит %d писем в час", ticket_id, settings.max_tickets_per_hour)
        return {"id": ticket_id, "quality_email": settings.quality_email, "cc": user_email,
                "delivery": "limit:превышен общий предел писем в час"}
    if settings.mail_mode in ("smtp", "http") and _client_over_limit(client):
        log.warning("Обращение %s сохранено без письма: посетитель превысил предел %d писем в час",
                    ticket_id, settings.tickets_per_client_hour)
        return {"id": ticket_id, "quality_email": settings.quality_email, "cc": user_email,
                "delivery": "limit:превышен предел писем в час с одного адреса"}
    delivery = "demo"
    try:
        from ..mail.outbound import send_escalation

        delivery = send_escalation(ticket_id).get("delivery", "demo")
    except Exception as error:  # письмо не ушло — обращение всё равно сохранено
        log.exception("Не удалось отправить письмо по обращению %s", ticket_id)
        delivery = f"error:{error}"
    return {"id": ticket_id, "quality_email": settings.quality_email, "cc": user_email, "delivery": delivery}
