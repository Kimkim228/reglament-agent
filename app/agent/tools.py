"""Инструменты агента: поиск, чтение соседних пунктов, эскалация, а также подготовка контекста для модели."""
from __future__ import annotations

import logging
from functools import lru_cache

from .. import db
from ..config import settings
from ..glossary import load_glossary
from ..ingest import DivisionRules, load_division_rules
from ..retrieval import Item, SearchIndex, get_index, tokenize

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
    if item.kind == "faq":
        meta = item.meta or {}
        head = f"[{alias}] Разъяснение службы качества от {meta.get('date', '')}"
        if meta.get("related_label"):
            head += f" | к регламенту {meta['related_label']}"
        if item.division:
            head += f" | подразделение: {item.division}"
        body = item.text
        if meta.get("conflict_note"):
            body += f"\nВнимание: отмечено расхождение с регламентом — {meta['conflict_note']}"
        return f"{head}\n{body}"
    head = (f"[{alias}] «{item.doc_title}» | подразделение: {item.division} | "
            f"раздел {item.section_no}. {item.section_title} | п. {item.clause_no}")
    lead = f"\n(контекст: {item.parent_lead})" if item.parent_lead else ""
    return f"{head}{lead}\n{item.text}"


def search(queries: list[str], division: str | None, k: int | None = None) -> list[Item]:
    return [hit.item for hit in get_index().search(queries, division=division, k=k)]


def read_neighbors(key: str) -> list[Item]:
    return get_index().neighbors(key, radius=2)


@lru_cache(maxsize=1)
def rules() -> DivisionRules:
    return load_division_rules()


def division_terms(index: SearchIndex | None = None) -> str:
    """Сокращения из глоссария, которые встречаются в регламентах только одного подразделения.

    Вычисляется по текущему индексу, поэтому остаётся верным после загрузки новых документов.
    """
    index = index or get_index()
    division_rules = rules()
    counts: dict[str, dict[str, int]] = {}
    for item in index.items:
        if item.kind != "clause" or not division_rules.is_specific(item.division):
            continue
        tokens = set(tokenize(item.text))
        for term in load_glossary().terms:
            token = tokenize(term.abbr)
            if len(token) == 1 and token[0] in tokens:
                counts.setdefault(term.abbr, {}).setdefault(item.division, 0)
                counts[term.abbr][item.division] += 1
    unique: dict[str, list[str]] = {}
    for abbr, per_division in counts.items():
        if len(per_division) == 1:
            division, count = next(iter(per_division.items()))
            if count >= 3:
                unique.setdefault(division, []).append(abbr)
    if not unique:
        return "(нет)"
    return "\n".join(f"- {division}: {', '.join(sorted(terms))}" for division, terms in unique.items())


def create_ticket(conversation_id: str, question: str, context: str, reason: str, division: str, user_email: str) -> dict:
    """Инструмент «эскалация»: создаёт обращение и отправляет письмо в службу качества."""
    existing = db.row(
        "SELECT * FROM tickets WHERE conversation_id = ? AND question = ? AND status = 'open'",
        (conversation_id, question),
    )
    if existing:
        return {"id": existing["id"], "quality_email": settings.quality_email, "cc": existing["user_email"],
                "delivery": "повторно не отправлялось", "duplicate": True}
    ticket_id = db.execute(
        "INSERT INTO tickets (conversation_id, question, context, reason, division, user_email, status, created_at)"
        " VALUES (?,?,?,?,?,?, 'open', ?)",
        (conversation_id, question, context, reason, division, user_email, db.now()),
    )
    delivery = "demo"
    try:
        from ..mail.outbound import send_escalation

        delivery = send_escalation(ticket_id).get("delivery", "demo")
    except Exception as error:  # письмо не ушло — обращение всё равно сохранено
        log.exception("Не удалось отправить письмо по обращению %s", ticket_id)
        delivery = f"error:{error}"
    return {"id": ticket_id, "quality_email": settings.quality_email, "cc": user_email, "delivery": delivery}
