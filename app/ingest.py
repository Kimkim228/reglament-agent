"""Индексация регламентов: .docx → нумерованные пункты с метаданными.

Единица индекса — нумерованный пункт (1.1, 2.3.1 …). Маркированные перечисления, абзацы «Важно:»
и таблицы приклеиваются к пункту, под которым стоят. Так цитата всегда указывает на конкретный пункт.

Запуск:  python -m app.ingest [папка_с_регламентами]
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import db
from .config import settings

MAX_CHUNK_CHARS = 2400

RE_CLAUSE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){1,4})\.?\s+(\S.*)$", re.S)
RE_SECTION = re.compile(r"^(\d{1,2})\.\s+(\S.*)$", re.S)


@dataclass
class Chunk:
    id: str
    section_no: str
    section_title: str
    clause_no: str
    text: str
    parent_lead: str = ""
    position: int = 0


@dataclass
class ParsedDocument:
    code: str
    title: str
    division: str
    filename: str
    chunks: list[Chunk] = field(default_factory=list)


# --------------------------------------------------------------------------- подразделения

@dataclass(frozen=True)
class Division:
    name: str
    short: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class DivisionRules:
    divisions: tuple[Division, ...]
    common: str
    raw: tuple[dict, ...]

    @property
    def names(self) -> list[str]:
        return [d.name for d in self.divisions]

    def is_specific(self, division: str) -> bool:
        return bool(division) and division != self.common

    def short(self, division: str) -> str:
        for d in self.divisions:
            if d.name == division:
                return d.short
        return division


def load_division_rules(path: Path | None = None) -> DivisionRules:
    data = yaml.safe_load(Path(path or settings.divisions_path).read_text(encoding="utf-8")) or {}
    raw = tuple(data.get("divisions") or [])
    divisions = tuple(
        Division(name=item["name"], short=item.get("short", item["name"]), aliases=tuple(a.lower() for a in item.get("aliases", [])))
        for item in raw
    )
    return DivisionRules(divisions=divisions, common=data.get("common_division", "Общие регламенты"), raw=raw)


def classify_document(filename: str, rules: DivisionRules, taken_codes: set[str]) -> tuple[str, str]:
    """Возвращает (подразделение, код документа) по названию файла."""
    # Имя приводится к словам через пробел: сокращения ловятся по границам слова при любой пунктуации
    name = " " + " ".join(re.findall(r"[0-9a-zа-яё]+", Path(filename).stem.lower())) + " "
    for item in rules.raw:
        if not any(m in name for m in item.get("match", [])):
            continue
        for doc_rule in item.get("documents", []):
            if any(m in name for m in doc_rule.get("match", [])) and doc_rule["code"] not in taken_codes:
                return item["name"], doc_rule["code"]
        return item["name"], _free_code(_ascii_prefix(item["name"]), taken_codes)
    return rules.common, _free_code("DOC", taken_codes)


def _ascii_prefix(name: str) -> str:
    table = str.maketrans("абвгдежзийклмнопрстуфхцчшщыэюя", "abvgdegziyklmnoprstufhccssyeua")
    letters = re.sub(r"[^a-z]", "", name.lower().translate(table))
    return (letters[:3] or "doc").upper()


def _free_code(prefix: str, taken: set[str]) -> str:
    if prefix not in taken:
        return prefix
    n = 2
    while f"{prefix}{n}" in taken:
        n += 1
    return f"{prefix}{n}"


# --------------------------------------------------------------------------- разбор docx

def _iter_blocks(path: Path):
    """Абзацы и таблицы документа в порядке следования: (вид, текст, это_элемент_списка)."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(str(path))
    body = document.element.body
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            text = _clean(paragraph.text)
            if not text:
                continue
            # Элемент перечисления задаётся либо нумерацией абзаца, либо стилем списка
            ppr = child.pPr
            style = (paragraph.style.name or "").lower() if paragraph.style is not None else ""
            is_list = (ppr is not None and ppr.numPr is not None) or style.startswith(("list", "спис", "маркир"))
            yield "p", text, is_list
        elif tag == "tbl":
            table = Table(child, document)
            lines = []
            for table_row in table.rows:
                cells = []
                for cell in table_row.cells:
                    cell_text = _clean(" ".join(p.text for p in cell.paragraphs))
                    if cell_text and (not cells or cells[-1] != cell_text):
                        cells.append(cell_text)
                if cells:
                    lines.append(" | ".join(cells))
            if lines:
                yield "tbl", "\n".join(lines), False


def _clean(text: str) -> str:
    text = text.replace("\xa0", " ").replace("​", "")
    return re.sub(r"[ \t]+", " ", text).strip()


def parse_docx(path: Path, division: str, code: str) -> ParsedDocument:
    title = Path(path).stem.replace("_", " ").strip()
    doc = ParsedDocument(code=code, title=title, division=division, filename=Path(path).name)

    section_no, section_title = "0", "Общие положения"
    current: Chunk | None = None
    leads: dict[str, str] = {}  # номер пункта → его первая строка (контекст для подпунктов)
    first_paragraph = True

    def flush() -> None:
        nonlocal current
        if current and current.text.strip():
            doc.chunks.extend(_split_long(current))
        current = None

    for kind, text, is_list in _iter_blocks(Path(path)):
        if kind == "tbl":
            if current is None:
                current = Chunk(id="", section_no=section_no, section_title=section_title, clause_no=section_no, text="")
            current.text = (current.text + "\n" + text).strip()
            continue

        if first_paragraph:
            first_paragraph = False
            # Первая строка — заголовок документа; в индекс как пункт не идёт.
            if not RE_SECTION.match(text) and not RE_CLAUSE.match(text) and len(text) < 200:
                continue

        # Абзац с собственным номером («20.3.2. …») — это пункт, даже если в Word он оформлен как элемент списка
        clause = RE_CLAUSE.match(text)
        section = None if (is_list or clause) else RE_SECTION.match(text)

        if clause:
            flush()
            number = clause.group(1)
            parent = number.rsplit(".", 1)[0]
            leads[number] = _lead(clause.group(2))
            current = Chunk(
                id="", section_no=section_no, section_title=section_title, clause_no=number,
                text=f"{number}. {clause.group(2)}",
                parent_lead=f"п. {parent}: {leads[parent]}" if parent.count(".") >= 1 and parent in leads else "",
            )
        elif section and len(text) < 200:
            flush()
            section_no, section_title = section.group(1), section.group(2).rstrip(".")
        else:
            if current is None:
                current = Chunk(id="", section_no=section_no, section_title=section_title, clause_no=section_no, text="")
            line = f"— {text}" if is_list else text
            current.text = (current.text + "\n" + line).strip()
    flush()

    seen: dict[str, int] = {}
    for position, chunk in enumerate(doc.chunks):
        base = f"{code}:{chunk.clause_no}"
        seen[base] = seen.get(base, 0) + 1
        chunk.id = base if seen[base] == 1 else f"{base}#{seen[base]}"
        chunk.position = position
    return doc


def _lead(text: str) -> str:
    first = text.split("\n", 1)[0].strip()
    return first if len(first) <= 160 else first[:157].rsplit(" ", 1)[0] + "…"


def _split_long(chunk: Chunk) -> list[Chunk]:
    """Очень длинный пункт режем по абзацам, сохраняя номер пункта у каждой части."""
    if len(chunk.text) <= MAX_CHUNK_CHARS:
        return [chunk]
    lines = chunk.text.split("\n")
    head = lines[0]
    parts: list[Chunk] = []
    buffer: list[str] = []
    size = 0
    for line in lines:
        if buffer and size + len(line) > MAX_CHUNK_CHARS:
            parts.append(_part(chunk, buffer, head, first=not parts))
            buffer, size = [], 0
        buffer.append(line)
        size += len(line) + 1
    if buffer:
        parts.append(_part(chunk, buffer, head, first=not parts))
    return parts


def _part(chunk: Chunk, lines: list[str], head: str, first: bool) -> Chunk:
    lead = chunk.parent_lead if first else f"п. {chunk.clause_no}: {_lead(head)} (продолжение)"
    return Chunk(id="", section_no=chunk.section_no, section_title=chunk.section_title,
                 clause_no=chunk.clause_no, text="\n".join(lines), parent_lead=lead)


# --------------------------------------------------------------------------- запись в базу

def ingest_file(path: Path, rules: DivisionRules | None = None) -> ParsedDocument:
    """Разбирает один документ и заменяет его пункты в базе (повторная загрузка = обновление)."""
    rules = rules or load_division_rules()
    path = Path(path)
    existing = db.row("SELECT id, code FROM documents WHERE filename = ?", (path.name,))
    taken = {r["code"] for r in db.rows("SELECT code FROM documents")}
    if existing:
        taken.discard(existing["code"])
    division, code = classify_document(path.name, rules, taken)
    parsed = parse_docx(path, division, code)

    with db.tx() as conn:
        if existing:
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (existing["id"],))
            conn.execute("UPDATE documents SET code=?, title=?, division=?, loaded_at=? WHERE id=?",
                         (code, parsed.title, division, db.now(), existing["id"]))
            doc_id = existing["id"]
        else:
            doc_id = conn.execute(
                "INSERT INTO documents (code, title, division, filename, loaded_at) VALUES (?,?,?,?,?)",
                (code, parsed.title, division, path.name, db.now()),
            ).lastrowid
        conn.executemany(
            "INSERT INTO chunks (id, doc_id, division, section_no, section_title, clause_no, parent_lead, text, position)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            [(c.id, doc_id, division, c.section_no, c.section_title, c.clause_no, c.parent_lead, c.text, c.position)
             for c in parsed.chunks],
        )
    return parsed


def ingest_dir(directory: Path | None = None) -> list[ParsedDocument]:
    directory = Path(directory or settings.regulations_dir)
    rules = load_division_rules()
    files = sorted(p for p in directory.glob("*.docx") if not p.name.startswith("~$"))
    return [ingest_file(p, rules) for p in files]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else settings.regulations_dir
    documents = ingest_dir(directory)
    if not documents:
        print(f"В папке {directory} нет файлов .docx")
        return
    for doc in documents:
        longest = max((len(c.text) for c in doc.chunks), default=0)
        print(f"{doc.code:5s} {doc.division:22s} пунктов: {len(doc.chunks):4d}  макс. длина: {longest:5d}  {doc.title}")
    print(f"Итого документов: {len(documents)}, пунктов: {sum(len(d.chunks) for d in documents)}")


if __name__ == "__main__":
    main()
