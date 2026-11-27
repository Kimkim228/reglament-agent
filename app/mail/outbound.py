"""Исходящая почта: письмо-эскалация в службу качества, сотрудник — в копии."""
from __future__ import annotations

import logging
import re
import smtplib
import ssl
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

from .. import db
from ..config import settings

log = logging.getLogger(__name__)

SUBJECT_QUESTION_LIMIT = 80
SMTP_TIMEOUT = 20


def _one_line(text: str, limit: int) -> str:
    """Текст одной строкой, обрезанный до limit символов."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _bare_address(value: str) -> str:
    """Адрес без имени; пустая строка, если адреса в строке нет."""
    address = parseaddr(value or "")[1].strip()
    return address if "@" in address else ""


def _build_body(ticket: dict, cc_addr: str) -> str:
    parts = [
        "Здравствуйте!",
        "Сотрудник задал вопрос по регламентам, на который помощник не смог ответить сам.",
        f"Вопрос:\n{ticket['question'].strip()}",
    ]
    context = (ticket.get("context") or "").strip()
    if context:
        parts.append(f"Контекст диалога:\n{context}")
    details = []
    if (ticket.get("reason") or "").strip():
        details.append(f"Причина обращения: {ticket['reason'].strip()}")
    if (ticket.get("division") or "").strip():
        details.append(f"Подразделение: {ticket['division'].strip()}")
    if cc_addr:
        details.append(f"Сотрудник: {cc_addr}")
    if details:
        parts.append("\n".join(details))
    if cc_addr:
        parts.append(
            "Пожалуйста, ответьте на это письмо кнопкой «Ответить всем»: сотрудник получит ответ, "
            "а помощник добавит его в базу знаний и на такие вопросы будет отвечать сам."
        )
    else:
        parts.append(
            "Пожалуйста, ответьте на это письмо: помощник передаст ответ сотруднику, "
            "добавит его в базу знаний и на такие вопросы будет отвечать сам."
        )
    parts.append(f"— {settings.bot_name}")
    return "\n\n".join(parts) + "\n"


def _send(message: EmailMessage) -> None:
    """Отправка через SMTP: SSL-соединение либо STARTTLS — по настройке SMTP_SSL."""
    context = ssl.create_default_context()
    if settings.smtp_ssl:
        client = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT, context=context)
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT)
    with client:
        if not settings.smtp_ssl:
            client.starttls(context=context)
        client.login(settings.smtp_user, settings.smtp_password)
        client.send_message(message)


def send_escalation(ticket_id: int) -> dict:
    """Отправляет вопрос обращения в службу качества и сохраняет письмо в журнале почты.

    Возвращает {"delivery": "smtp" | "demo" | "error:…", "message_id": "<…>", "email_id": int}.
    Ошибка доставки не бросается: письмо всё равно сохраняется, причина — в поле delivery.
    """
    ticket = db.row("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
    if ticket is None:
        raise ValueError(f"Обращение #{ticket_id} не найдено")

    to_addr = settings.quality_email
    cc_addr = _bare_address(ticket["user_email"])
    subject = f"[Вопрос по регламентам #{ticket_id}] {_one_line(ticket['question'], SUBJECT_QUESTION_LIMIT)}"
    body = _build_body(ticket, cc_addr)
    message_id = make_msgid(idstring=f"ticket{ticket_id}", domain=settings.bot_email.rpartition("@")[2] or None)

    message = EmailMessage()
    message["From"] = Address(display_name=settings.bot_name, addr_spec=settings.bot_email)
    message["To"] = to_addr
    if cc_addr:
        message["Cc"] = cc_addr
    message["Reply-To"] = settings.bot_email
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = message_id
    message["X-Auto-Response-Suppress"] = "OOF, AutoReply"  # просим не присылать автоответы об отсутствии
    message.set_content(body)

    delivery = "demo"
    if settings.mail_mode == "smtp" and settings.smtp_configured:
        try:
            _send(message)
            delivery = "smtp"
        except Exception as error:  # сеть, авторизация, отказ сервера — обращение при этом не теряется
            log.exception("Не удалось отправить письмо по обращению #%s", ticket_id)
            delivery = f"error:{_one_line(str(error) or type(error).__name__, 150)}"
    elif settings.mail_mode == "smtp":
        log.warning("MAIL_MODE=smtp, но SMTP не настроен — письмо по обращению #%s только записано в базу", ticket_id)

    with db.tx() as conn:
        email_id = conn.execute(
            "INSERT INTO emails (ticket_id, direction, from_addr, to_addr, cc_addr, subject, body, message_id,"
            " delivery, created_at) VALUES (?, 'out', ?, ?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, f"{settings.bot_name} <{settings.bot_email}>", to_addr, cc_addr, subject, body,
             message_id, delivery, db.now()),
        ).lastrowid
        conn.execute("UPDATE tickets SET message_id = ? WHERE id = ?", (message_id, ticket_id))
    return {"delivery": delivery, "message_id": message_id, "email_id": email_id}
