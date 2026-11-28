"""Входящая почта: ответы службы качества из почтового ящика бота.

Сотрудник службы качества отвечает из обычного почтового клиента. Бот сам забирает письмо по IMAP,
находит обращение по цепочке писем (или по метке #N] в теме), отбрасывает цитаты и подпись
и передаёт текст в learner, который решает, окончательный ли это ответ.
"""
from __future__ import annotations

import email
import html
import imaplib
import logging
import re
import sqlite3
import threading
import time
from email import policy
from email.utils import parseaddr

from .. import db
from ..config import settings
from . import learner

log = logging.getLogger(__name__)

IMAP_TIMEOUT = 30

RE_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
RE_SUBJECT_TAG = re.compile(r"#(\d+)\]")

# --- Признаки начала цитаты прошлых писем и подписи
RE_ORIGINAL = re.compile(
    r"^-{2,}\s*(original message|forwarded message|исходное сообщение|пересылаемое сообщение"
    r"|перенаправленное сообщение)\s*-{2,}$",
    re.I,
)
RE_HEADER_FROM = re.compile(r"^[*_]{0,2}(from|от)[*_]{0,2}\s*:", re.I)
RE_HEADER_NEXT = re.compile(r"^[*_]{0,2}(sent|date|to|cc|subject|отправлено|дата|кому|копия|тема)[*_]{0,2}\s*:", re.I)
RE_ON_WROTE = re.compile(r"^on\b.+\bwrote\s*:$", re.I)
# «27.11.2026 10:15, Имя пишет:», «… написал(а):», «пт, 27 нояб. 2026 г. в 10:15, Имя <адрес>:»
RE_ATTRIBUTION = re.compile(
    r"(?:^|\s)(?:wrote|пишет|написал|написала|написал\(а\))\s*:$|<\s*[^<>\s]+@[^<>\s]+\s*>\s*:$", re.I
)
RE_DATE_HINT = re.compile(r"\d{1,2}:\d{2}|\b(?:19|20)\d{2}\b")
RE_MOBILE_SIGNATURE = re.compile(r"^(отправлено (из|с)|sent from)\s", re.I)
SIGNATURE_SEPARATORS = ("-- ", "--")  # стандартный разделитель подписи; часть серверов срезает пробел в конце


def _is_attribution(line: str) -> bool:
    """Строка-шапка цитаты: «On … wrote:», «<дата> … пишет:», «<дата>, Имя <адрес>:»."""
    if RE_ON_WROTE.match(line):
        return True
    return bool(RE_ATTRIBUTION.search(line) and RE_DATE_HINT.search(line))


def _starts_quote(lines: list[str], i: int) -> bool:
    raw, line = lines[i], lines[i].strip()
    if line.startswith(">") or raw in SIGNATURE_SEPARATORS or RE_ORIGINAL.match(line) or _is_attribution(line):
        return True
    if RE_MOBILE_SIGNATURE.match(line) and len(line) <= 80:
        return True
    following = [text.strip() for text in lines[i + 1:i + 5] if text.strip()]
    # Блок заголовков Outlook: «От: …» и сразу за ним «Отправлено: … / Кому: … / Тема: …»
    if RE_HEADER_FROM.match(line) and any(RE_HEADER_NEXT.match(text) for text in following):
        return True
    # Почтовые клиенты переносят длинную шапку цитаты на вторую строку
    nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
    return bool(
        nxt and len(nxt) <= 100 and RE_DATE_HINT.search(line)
        and not _is_attribution(nxt) and _is_attribution(f"{line} {nxt}")
    )


def strip_quoted(body: str) -> str:
    """Убирает из письма цитату прошлых писем и подпись, оставляя только новый текст.

    Режем по первой строке, с которой начинается цитата: «>», «On … wrote:», «… пишет:» / «… написал(а):»,
    «-----Original Message-----», блок «От: … / From: …», «Отправлено из …», а также по разделителю
    подписи «-- ». Работаем осторожно: если после обрезки ничего не осталось или ответ вписан между
    цитатами, возвращаем исходный текст — лучше лишнее, чем потерянный ответ.
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    cut = next((i for i in range(len(lines)) if lines[i].strip() and _starts_quote(lines, i)), len(lines))

    tail = lines[cut:]
    first_quoted = next((n for n, line in enumerate(tail) if line.lstrip().startswith(">")), None)
    if first_quoted is not None:
        after = tail[first_quoted + 1:]
        signature = next((n for n, line in enumerate(after) if line in SIGNATURE_SEPARATORS), len(after))
        if any(line.strip() and not line.lstrip().startswith(">") for line in after[:signature]):
            return text.strip()  # ответ вписан между цитатами или идёт после них — ничего не режем

    kept = lines[:cut]
    while kept and (not kept[-1].strip() or set(kept[-1].strip()) <= set("_-=")):
        kept.pop()  # пустые строки и линии-разделители перед цитатой
    return "\n".join(kept).strip() or text.strip()


# ---------------------------------------------------------------------- разбор письма


def _message_ids(value: str) -> list[str]:
    """Идентификаторы писем из заголовка In-Reply-To / References."""
    value = (value or "").strip()
    found = RE_MESSAGE_ID.findall(value)
    if not found and value:
        found = [f"<{value.strip('<>')}>"]
    return found


def _match_ticket(subject: str, in_reply_to: str, references: str) -> dict | None:
    """Обращение, к которому относится письмо: по цепочке писем, иначе по метке #N] в теме."""
    thread_ids = _message_ids(in_reply_to) + _message_ids(references)[::-1]
    for message_id in dict.fromkeys(thread_ids):
        ticket = db.row("SELECT * FROM tickets WHERE message_id = ?", (message_id,)) or db.row(
            "SELECT t.* FROM tickets t JOIN emails e ON e.ticket_id = t.id WHERE e.message_id = ?", (message_id,)
        )
        if ticket:
            return ticket
    tag = RE_SUBJECT_TAG.search(subject or "")
    if tag:
        return db.row("SELECT * FROM tickets WHERE id = ?", (int(tag.group(1)),))
    return None


def _result(outcome: str, ticket_id: int | None, faq_id: int | None, email_id: int | None) -> dict:
    return {"outcome": outcome, "ticket_id": ticket_id, "faq_id": faq_id, "email_id": email_id}


def ingest_reply(from_addr: str, subject: str, body: str, message_id: str = "", in_reply_to: str = "",
                 references: str = "", delivery: str = "imap", recipients: str = "", visitor: str = "") -> dict:
    """Обрабатывает одно входящее письмо.

    Возвращает {"outcome": "learned" | "interim" | "ignored" | "unmatched", "ticket_id", "faq_id", "email_id"}.
    """
    message_id = (message_id or "").strip()
    if message_id:
        seen = db.row("SELECT id, ticket_id FROM emails WHERE message_id = ?", (message_id,))
        if seen:  # письмо уже обработано
            return _result("ignored", seen["ticket_id"], None, seen["id"])

    ticket = _match_ticket(subject, in_reply_to or "", references or "")
    ticket_id = ticket["id"] if ticket else None
    sender = parseaddr(from_addr or "")[1].strip().lower()

    if ticket is None:
        outcome = "unmatched"
    elif sender == settings.bot_email.lower():
        return _result("ignored", ticket_id, None, None)  # собственное письмо бота вернулось в ящик
    elif sender not in settings.allowed_quality_senders:
        outcome = "ignored"  # пишет не служба качества (например, сам сотрудник) — это лишь контекст переписки
    else:
        outcome = ""  # решит разбор ответа

    try:
        # Письмо записываем до разбора: ответ не потеряется при сбое, а повторная доставка отсечётся по message_id
        email_id = db.execute(
            "INSERT INTO emails (ticket_id, direction, from_addr, to_addr, subject, body, message_id, in_reply_to,"
            " delivery, outcome, created_at) VALUES (?, 'in', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, from_addr or "", settings.bot_email, subject or "", body or "", message_id,
             " ".join(_message_ids(in_reply_to)), delivery, outcome, db.now()),
        )
    except sqlite3.IntegrityError:  # то же письмо одновременно записал другой поток
        return _result("ignored", ticket_id, None, None)
    if outcome:
        return _result(outcome, ticket_id, None, email_id)

    learned = learner.learn_from_reply(ticket, strip_quoted(body), author=sender, recipients=recipients, visitor=visitor)
    db.execute("UPDATE emails SET outcome = ? WHERE id = ?", (learned["outcome"], email_id))
    return _result(learned["outcome"], ticket_id, learned.get("faq_id"), email_id)


# ---------------------------------------------------------------------- IMAP


def _html_to_text(markup: str) -> str:
    """Грубое преобразование HTML-письма в текст — на случай, когда текстовой части нет."""
    text = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", markup)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6]|blockquote)>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _part_text(part) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):  # неизвестная или испорченная кодировка
        return (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")


def _text_body(message) -> str:
    """Текст письма: часть text/plain, а если её нет — text/html без тегов."""
    plain = message.get_body(preferencelist=("plain",))
    if plain is not None:
        text = _part_text(plain)
        if text.strip():
            return text
    rich = message.get_body(preferencelist=("html",))
    return _html_to_text(_part_text(rich)) if rich is not None else ""


def _ingest_raw(raw: bytes) -> dict | None:
    message = email.message_from_bytes(raw, policy=policy.default)
    subject = str(message.get("Subject", ""))
    auto_submitted = str(message.get("Auto-Submitted", "no")).strip().lower()
    if auto_submitted and not auto_submitted.startswith("no"):
        log.info("Автоматическое письмо пропущено: %s", subject)  # автоответы об отсутствии, отчёты о доставке
        return None
    return ingest_reply(
        from_addr=str(message.get("From", "")),
        subject=subject,
        body=_text_body(message),
        message_id=str(message.get("Message-ID", "")),
        in_reply_to=str(message.get("In-Reply-To", "")),
        references=str(message.get("References", "")),
        delivery="imap",
        recipients=f"{message.get('To', '')} {message.get('Cc', '')}",
    )


_poll_lock = threading.Lock()


def _is_ours(client, number: bytes) -> bool:
    """Письмо относится к обращениям бота: метка «#N]» в теме или ответ на письмо бота."""
    _, fetched = client.fetch(number, "(BODY.PEEK[HEADER.FIELDS (SUBJECT IN-REPLY-TO REFERENCES)])")
    raw = next((part[1] for part in fetched if isinstance(part, tuple)), b"")
    headers = email.message_from_bytes(raw, policy=policy.default)
    subject = str(headers.get("Subject", "") or "")
    if RE_SUBJECT_TAG.search(subject) and "регламент" in subject.lower():
        return True
    linked = f"{headers.get('In-Reply-To', '')} {headers.get('References', '')}"
    ids = re.findall(r"<[^>]+>", linked)
    if not ids:
        return False
    marks = ",".join("?" * len(ids))
    return bool(db.row(f"SELECT 1 AS x FROM tickets WHERE message_id IN ({marks})", ids)
                or db.row(f"SELECT 1 AS x FROM emails WHERE direction = 'out' AND message_id IN ({marks})", ids))


def poll_once() -> int:
    """Забирает непрочитанные письма из ящика бота и обрабатывает их. Возвращает число обработанных."""
    if not settings.imap_configured:
        return 0
    with _poll_lock:
        processed = 0
        client = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=IMAP_TIMEOUT)
        try:
            client.login(settings.imap_user, settings.imap_password)
            client.select(settings.imap_folder)
            _, found = client.search(None, "UNSEEN")
            for number in (found[0] or b"").split():
                try:
                    # Сначала только заголовки и без отметки «прочитано»: ящик может быть общим или личным,
                    # и чужие письма бот не должен ни читать, ни помечать
                    if not _is_ours(client, number):
                        continue
                    _, fetched = client.fetch(number, "(BODY.PEEK[])")
                    raw = next(part[1] for part in fetched if isinstance(part, tuple))
                    try:
                        _ingest_raw(raw)
                        processed += 1
                    finally:
                        # Помечаем прочитанным и при ошибке разбора: иначе «плохое» письмо обрабатывалось бы вечно
                        client.store(number, "+FLAGS", "\\Seen")
                except (imaplib.IMAP4.abort, OSError):
                    raise  # соединение потеряно — остальные письма заберём при следующем опросе
                except Exception:
                    log.exception("Не удалось обработать письмо №%s", number.decode(errors="replace"))
        finally:
            try:
                client.logout()
            except Exception:
                log.debug("Ошибка при закрытии IMAP-соединения", exc_info=True)
        return processed


_poller: threading.Thread | None = None
_poller_lock = threading.Lock()


def _poll_loop() -> None:
    while True:
        try:
            count = poll_once()
            if count:
                log.info("Почта: обработано писем — %d", count)
        except Exception:
            log.exception("Ошибка опроса почты, повтор через %d с", settings.imap_poll_seconds)
        time.sleep(max(settings.imap_poll_seconds, 1))


def start_poller() -> None:
    """Запускает один фоновый поток опроса IMAP. Ничего не делает, если IMAP не настроен или поток уже есть."""
    global _poller
    if not settings.imap_configured:
        log.info("IMAP не настроен — фоновый опрос почты не запущен")
        return
    with _poller_lock:
        if _poller is not None and _poller.is_alive():
            return
        _poller = threading.Thread(target=_poll_loop, name="imap-poller", daemon=True)
        _poller.start()
        log.info("Запущен опрос почты %s каждые %d с", settings.imap_user, settings.imap_poll_seconds)
