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
RE_MUST = re.compile(r"обязател|обязан|должен быть|должны быть|должна быть|регламент\w*\s+требу|требуется", re.I)
# Норма со сроком («по пятницам до 14:00», «не позднее 2 рабочих дней») — тоже обязанность, хотя слова «должен» нет
RE_MUST_IN_QUOTE = re.compile(r"обязател|обязан|должен|должн|необходим|запрещ|только|не может|нельзя|не допуска|"
                              r"не позднее|не позже|не реже|не менее\s+чем\s+за|в течение|в срок|еженедельно|ежедневно|ежемесячно|"
                              r"до\s+\d{1,2}[:.]\d{2}|за\s+\d+\s+(рабоч|календ|дн|недел|час|месяц)", re.I)
# Для вопроса «обязательно ли …» ответить «да / обязан / должен» можно, только если в цитате прямо сказано об обязанности
RE_STRICT_MUST = re.compile(r"обязател|обязан|должен|должн|необходим|запрещ|нельзя|не допуска|требуется", re.I)
RE_SAYS_MUST = re.compile(r"^\s*да\b|обязател|обязан|должен|должн|необходим|требуется", re.I)
RE_ABSENT = re.compile(r"не указан|не описан|не предусмотрен|не установлен|не содерж|не определ|не оговорен|"
                       r"не прописан|не раскрыт|не уточн|не закреплен|не регулир|"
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
            if item.kind == "faq" and (getattr(item, "meta", None) or {}).get("conflict_note"):
                # Регламент главнее разъяснения: разъяснение, расходящееся с пунктом, источником ответа не бывает
                problems.append(
                    f"Утверждение {number}: разъяснение {alias} расходится с регламентом и не может быть источником. "
                    "Отвечай по пункту регламента, а расхождение укажи в caveat."
                )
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
        rule = _unsupported(text, quotes) or _foreign_roles(text, " ".join(s.text for s in sources) + " " + quotes)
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


RE_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
STOP_LEMMAS = frozenset(
    "это быть мочь весь свой который такой если когда также только после перед через между можно нужно надо "
    "должный сотрудник вопрос ответ работа проект компания делать сделать какой каждый случай время день "
    # слова о том, где и как написано, — не допущения, а ссылка на источник
    "регламент документ раздел пункт подпункт описать описывать написать указать указывать говориться найти "
    "ссылка почитать прочитать посмотреть расшифровать расшифровка означать значить называться определение "
    # общие глаголы и слова вопроса, не несущие факта (числа стережёт отдельная проверка)
    "длиться длительность происходить проводиться провести заниматься отвечать ответственный участвовать "
    "разрешить разрешать запросить получить начать начинать сколько срок порядок правило процесс случиться".split()
)


def foreign_terms(text: str, question: str, quotes: str, fragments_text: str, allowed: set[str]) -> list[str]:
    """Слова утверждения, взятые из вопроса, которых нет ни в цитатах, ни в показанных пунктах.

    Так в ответ просачиваются допущения сотрудника: «такси», «по ГК», «КС-2». Слова регламентов,
    названия подразделений и термины глоссария (allowed) не считаются.
    """
    from .textnorm import lemmas

    in_sources = set(lemmas(quotes)) | set(lemmas(fragments_text)) | allowed
    stems = {w[:5] for w in in_sources if len(w) >= 5}  # однокоренные: «длиться» — «длительность»
    asked = set(lemmas(question))
    found = []
    for word in dict.fromkeys(lemmas(text)):
        if len(word) < 4 or word not in asked or word in in_sources or word in STOP_LEMMAS:
            continue
        if len(word) >= 5 and word[:5] in stems:
            continue
        found.append(word)
    return found


def foreign_numbers(text: str, quotes: str) -> list[str]:
    """Числа утверждения, которых нет в цитатах (срок «10 дней», форма «КС-2»)."""
    in_quotes = set(RE_NUMBER.findall(quotes))
    return [n for n in dict.fromkeys(RE_NUMBER.findall(text)) if n not in in_quotes]


def cited_divisions(statements: list[Statement]) -> list[str]:
    return list(dict.fromkeys(s.division for s in statements if s.division))


# Слова из названий должностей: должность из чужого регламента («Руководитель отдела управления проектами
# и технологической компетенцией» в ответе по Технической дирекции) — это выдумка, даже если пункт про то же
ROLE_LEMMAS = {"координатор", "архитектор", "администратор", "директор", "компетенция", "аккаунт"}


def _foreign_roles(text: str, sources_text: str) -> str:
    """Замечание, если в утверждении есть слово из названия должности, которого нет в пункте и в расшифровке его сокращений."""
    from .glossary import load_glossary
    from .textnorm import lemmas

    named = {w for w in lemmas(text) if w in ROLE_LEMMAS}
    if not named:
        return ""
    known = set(lemmas(sources_text))
    for term in load_glossary().matched(sources_text):  # «ПА» в пункте = «Пресейл-архитектор» в ответе
        known.update(lemmas(f"{term.abbr} {term.full}"))
    missing = sorted(w for w in named if w not in known)
    if not missing:
        return ""
    return (f"в утверждении есть должность или роль ({', '.join(missing)}), которой нет в процитированном пункте. "
            "Называй роль так, как она названа в пункте этого подразделения.")
