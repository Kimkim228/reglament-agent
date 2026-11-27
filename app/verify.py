"""Проверки ответа перед показом пользователю.

1. Цитаты (код): каждая цитата-доказательство дословно присутствует в указанном пункте.
2. Подразделение (код): нормы разных подразделений не смешиваются в одном утверждении.
3. Смысл (модель): утверждение следует из своих цитат — короткий отдельный вызов.

Первые две проверки детерминированы и не зависят от модели: ответ без подтверждённого источника
пользователю не показывается.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

RE_ALNUM = re.compile(r"[^a-zа-я0-9]+")
# Признаки, по которым утверждение заведомо не подтверждено цитатой (модель обойти их не может)
RE_LAW = re.compile(r"закон|законодат|кодекс|\bФЗ\b|\bГК\b|\bТК\b|ГОСТ|\bISO\b|постановлени", re.I)
RE_MUST = re.compile(r"обязател|обязан", re.I)
RE_MUST_IN_QUOTE = re.compile(r"обязател|обязан|должен|должн|необходим|запрещ|только|не может|нельзя|не допуска", re.I)
RE_ABSENT = re.compile(r"не указан|не описан|не предусмотрен|не установлен|не содерж|не определ|не оговорен|"
                       r"нет информац|нет сведени|отсутству|не регламентир", re.I)
RE_FRAGMENT_ID = re.compile(r"\bF\d+\b|фрагмент", re.I)
RE_ELLIPSIS = re.compile(r"\s*(?:\.{3,}|…|\[\.\.\.\]|\[…\])\s*")
MIN_QUOTE_CHARS = 12


def normalize(text: str) -> str:
    """Оставляет только буквы и цифры: сравнение не зависит от пробелов, кавычек, тире и регистра."""
    return RE_ALNUM.sub("", text.lower().replace("ё", "е"))


def quote_in_text(quote: str, text: str) -> bool:
    """Цитата есть в тексте дословно. Многоточие внутри цитаты означает пропуск: части ищутся по порядку."""
    haystack = normalize(text)
    parts = [normalize(p) for p in RE_ELLIPSIS.split(quote)]
    parts = [p for p in parts if p]
    if not parts:
        return False
    if sum(len(p) for p in parts) < MIN_QUOTE_CHARS and "".join(parts) != haystack:
        return False
    cursor = 0
    for part in parts:
        found = haystack.find(part, cursor)
        if found < 0:
            return False
        cursor = found + len(part)
    return True


@dataclass
class Source:
    alias: str          # F1, F2 … — номер фрагмента, показанного модели
    key: str            # идентификатор пункта в базе
    quote: str
    division: str
    kind: str
    text: str
    label: str
    doc_title: str = ""
    clause_no: str = ""


@dataclass
class Statement:
    text: str
    sources: list[Source] = field(default_factory=list)
    division: str = ""


@dataclass
class Check:
    statements: list[Statement]
    problems: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems and bool(self.statements)


def check_statements(raw_statements: list, registry: dict, specific_divisions: set[str]) -> Check:
    """Сверяет утверждения модели с показанными ей фрагментами.

    registry — {"F1": Item, …}: только эти фрагменты модель видела и может цитировать.
    Возвращает очищенные утверждения и список замечаний для повторной генерации.
    """
    statements: list[Statement] = []
    problems: list[str] = []
    if not isinstance(raw_statements, list) or not raw_statements:
        return Check([], ["В ответе нет ни одного утверждения с источником."])

    for number, raw in enumerate(raw_statements, start=1):
        if not isinstance(raw, dict):
            problems.append(f"Утверждение {number}: неверный формат.")
            continue
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        sources: list[Source] = []
        for raw_source in raw.get("sources") or []:
            if not isinstance(raw_source, dict):
                continue
            alias = str(raw_source.get("id") or "").strip().strip("[]").upper()
            quote = str(raw_source.get("quote") or "").strip()
            item = registry.get(alias)
            if item is None:
                problems.append(f"Утверждение {number}: источник {alias or '(не указан)'} не входит в показанные фрагменты.")
                continue
            if not quote_in_text(quote, item.text):
                problems.append(
                    f"Утверждение {number}: цитата не найдена дословно во фрагменте {alias}. "
                    "Цитата должна быть точной копией части текста фрагмента."
                )
                continue
            sources.append(Source(alias=alias, key=item.key, quote=quote, division=item.division, kind=item.kind,
                                  text=item.text, label=item.label, doc_title=item.doc_title, clause_no=item.clause_no))
        if not sources:
            problems.append(f"Утверждение {number} не подтверждено ни одной проверенной цитатой.")
            continue
        quotes = " ".join(s.quote for s in sources)
        rule = _unsupported(text, quotes)
        if rule:
            problems.append(f"Утверждение {number}: {rule}")
            continue
        cited = {s.division for s in sources if s.division in specific_divisions}
        if len(cited) > 1:
            problems.append(
                f"Утверждение {number} смешивает нормы разных подразделений ({', '.join(sorted(cited))}). "
                "Сформулируй отдельное утверждение для каждого подразделения."
            )
            continue
        statements.append(Statement(text=text, sources=sources, division=next(iter(cited), "")))
    return Check(statements, problems)


def _unsupported(text: str, quotes: str) -> str:
    """Детерминированные признаки неподтверждённого утверждения. Пустая строка — замечаний нет."""
    if RE_FRAGMENT_ID.search(text):
        return "в тексте утверждения есть служебные метки (F1, «фрагмент») — пиши только суть."
    if RE_LAW.search(text) and not RE_LAW.search(quotes):
        return ("норма названа законом или внешним требованием, а в цитате об этом ничего нет. "
                "Норму регламента законом не называй; о требованиях закона в регламентах не сказано — это в caveat.")
    if RE_MUST.search(text) and not RE_MUST_IN_QUOTE.search(quotes):
        return "сказано «обязательно/обязан», а в цитате обязательности нет (это пример или возможность)."
    if RE_ABSENT.search(text) and not RE_ABSENT.search(quotes):
        return "утверждение говорит об отсутствии сведений в регламенте — это пиши только в caveat, а не в утверждении."
    return ""


def cited_divisions(statements: list[Statement]) -> list[str]:
    return list(dict.fromkeys(s.division for s in statements if s.division))
