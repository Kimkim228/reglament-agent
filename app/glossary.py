"""Глоссарий: расширение запроса синонимами и сокращениями.

Сотрудники спрашивают «другими словами» (проджект, PM, допник). Регламенты написаны
сокращениями (РП, ДС). Глоссарий связывает одно с другим ещё до обращения к модели.
Расшифровки и синонимы сопоставляются по леммам, поэтому падеж и число не мешают.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from .config import settings
from .textnorm import lemmas, words

RE_CYRILLIC = re.compile(r"[А-ЯЁа-яё]")


@dataclass(frozen=True)
class Term:
    abbr: str
    full: str
    synonyms: tuple[str, ...]
    # Леммы расшифровки и синонимов; сокращение проверяется отдельно
    phrases: tuple[tuple[str, ...], ...] = field(default=(), compare=False)

    @property
    def strict_abbr(self) -> bool:
        """Короткие кириллические сокращения (ПО, АМ, ТП) совпадают с обычными словами,
        поэтому узнаются только написанные заглавными буквами."""
        return len(self.abbr) <= 3 and bool(RE_CYRILLIC.search(self.abbr))


@dataclass(frozen=True)
class Glossary:
    terms: tuple[Term, ...]

    def matched(self, text: str) -> list[Term]:
        text_lemmas = lemmas(text)
        text_words = words(text)
        found = []
        for term in self.terms:
            if _has_abbr(text, text_lemmas, term) or any(
                    _contains(text_lemmas, p) or _contains(text_words, p) for p in term.phrases):
                found.append(term)
        return found

    def expand(self, query: str) -> str:
        """Добавляет к запросу сокращение и расшифровку для каждого узнанного термина."""
        text_lemmas = lemmas(query)
        additions: list[str] = []
        for term in self.matched(query):
            if not _has_abbr(query, text_lemmas, term):
                additions.append(term.abbr)
            if not _contains(text_lemmas, tuple(lemmas(term.full))):
                additions.append(term.full)
        if not additions:
            return query
        return f"{query} {' '.join(dict.fromkeys(additions))}"

    def prompt_block(self) -> str:
        """Компактный список «сокращение — расшифровка (синонимы)» для подсказки модели."""
        lines = []
        for term in self.terms:
            extra = f" (в вопросах: {', '.join(term.synonyms[:4])})" if term.synonyms else ""
            lines.append(f"{term.abbr} — {term.full}{extra}")
        return "\n".join(lines)


def _has_abbr(text: str, text_lemmas: list[str], term: Term) -> bool:
    if term.strict_abbr:
        return re.search(rf"(?<![А-ЯЁа-яёA-Za-z0-9]){re.escape(term.abbr)}(?![А-ЯЁа-яёA-Za-z0-9])", text) is not None
    return _contains(text_lemmas, tuple(lemmas(term.abbr)))


def _contains(sequence: list[str], phrase: tuple[str, ...]) -> bool:
    size = len(phrase)
    if not size or size > len(sequence):
        return False
    first = phrase[0]
    return any(sequence[i] == first and tuple(sequence[i:i + size]) == phrase for i in range(len(sequence) - size + 1))


@lru_cache(maxsize=4)
def load_glossary(path: str | None = None) -> Glossary:
    source = Path(path or settings.glossary_path)
    if not source.exists():
        return Glossary(terms=())
    data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    terms = []
    for item in data.get("terms", []):
        full = str(item["full"])
        synonyms = tuple(str(s).lower() for s in (item.get("synonyms") or []))
        # Расшифровку берём до скобки: «Hardware (оборудование)» → «Hardware»
        variants = [full.split("(")[0], *synonyms]
        # и леммы, и словоформы: морфология лемматизирует «допник» и «допника» по-разному
        phrases = tuple(dict.fromkeys(t for v in variants for t in (tuple(lemmas(v)), tuple(words(v))) if t))
        terms.append(Term(abbr=str(item["abbr"]), full=full, synonyms=synonyms, phrases=phrases))
    return Glossary(terms=tuple(terms))
