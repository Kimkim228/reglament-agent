"""SQLite: схема и тонкая обёртка. Одна база на всё — документы, диалоги, обращения, журнал."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    division TEXT NOT NULL,
    filename TEXT NOT NULL,
    loaded_at TEXT NOT NULL
);

-- Пункты регламентов: единица поиска и цитирования
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    division TEXT NOT NULL,
    section_no TEXT NOT NULL,
    section_title TEXT NOT NULL,
    clause_no TEXT NOT NULL,
    parent_lead TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    position INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id, position);

-- Разъяснения службы качества («частые вопросы»), полученные из почтовой переписки
CREATE TABLE IF NOT EXISTS faq (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    division TEXT NOT NULL DEFAULT '',
    related_chunk_id TEXT,
    conflict_note TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    ticket_id INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    visitor TEXT NOT NULL DEFAULT '',  -- '' — для всех; иначе ответ с «Демо-почты», виден только этому браузеру
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    user_email TEXT NOT NULL DEFAULT '',
    visitor TEXT NOT NULL DEFAULT '',  -- случайный идентификатор браузера (localStorage), не IP
    state TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,            -- user | assistant
    kind TEXT NOT NULL DEFAULT '', -- answer | clarify | escalated | refused | quality_reply | error
    content TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, id);

-- Обращения в службу качества
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    question TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    division TEXT NOT NULL DEFAULT '',
    user_email TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',  -- open | answered
    message_id TEXT NOT NULL DEFAULT '',
    faq_id INTEGER,
    created_at TEXT NOT NULL,
    answered_at TEXT
);

-- Вся почта бота: исходящие письма и входящие ответы
CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER,
    direction TEXT NOT NULL,       -- out | in
    from_addr TEXT NOT NULL,
    to_addr TEXT NOT NULL,
    cc_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    in_reply_to TEXT NOT NULL DEFAULT '',
    delivery TEXT NOT NULL DEFAULT '',  -- smtp | demo | imap | error:<текст>
    outcome TEXT NOT NULL DEFAULT '',   -- для входящих: learned | interim | ignored | unmatched
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_emails_msgid ON emails(message_id) WHERE message_id != '';

-- Журнал вызовов модели: токены по шагам агента
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL DEFAULT '',
    step TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_req ON llm_calls(request_id);

-- Журнал запросов пользователей: основа аналитики для службы качества
CREATE TABLE IF NOT EXISTS queries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    question TEXT NOT NULL,
    standalone TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL,          -- answer | clarify | escalated | refused | error
    division TEXT NOT NULL DEFAULT '',
    cited TEXT NOT NULL DEFAULT '[]',
    steps INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS embeddings (
    chunk_key TEXT NOT NULL,
    model TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (chunk_key, model)
);
"""

# Столбцы, добавленные после первого выпуска: в базе действующего стенда их нужно дописать
MIGRATIONS = (
    ("faq", "visitor", "TEXT NOT NULL DEFAULT ''"),
    ("conversations", "visitor", "TEXT NOT NULL DEFAULT ''"),
)

_local = threading.local()
_init_lock = threading.Lock()
_initialized: set[str] = set()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Соединение на поток. SQLite в режиме WAL: читатели не блокируют писателя."""
    db_path = Path(path or settings.db_path)
    key = str(db_path)
    cache: dict[str, sqlite3.Connection] = getattr(_local, "connections", None) or {}
    _local.connections = cache
    conn = cache.get(key)
    if conn is None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        cache[key] = conn
    with _init_lock:
        if key not in _initialized:
            conn.executescript(SCHEMA)
            for table, column, kind in MIGRATIONS:
                if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            conn.commit()
            _initialized.add(key)
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def rows(sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in connect().execute(sql, params).fetchall()]


def row(sql: str, params: tuple | list = ()) -> dict[str, Any] | None:
    found = connect().execute(sql, params).fetchone()
    return dict(found) if found else None


def execute(sql: str, params: tuple | list = ()) -> int:
    with tx() as conn:
        cursor = conn.execute(sql, params)
        return cursor.lastrowid or 0


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def loads(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default
