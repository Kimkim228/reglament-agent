"""Исходящая почта: письмо-эскалация в службу качества, сотрудник — в копии."""
from __future__ import annotations

import logging
import re
import smtplib
import ssl

import httpx
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid, parseaddr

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
        ("Сотрудник попросил передать вопрос в службу качества, хотя помощник дал ответ по регламенту — "
         "проверьте, пожалуйста, ответ или дополните его."
         if (ticket.get("reason") or "").strip() == "по запросу сотрудника" else
         "Сотрудник задал вопрос по регламентам, на который помощник не смог ответить сам."),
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


HTTP_TIMEOUT = 20
HTTP_URLS = {
    "brevo": "https://api.brevo.com/v3/smtp/email",
    "unisender": "https://goapi.unisender.ru/ru/transactional/api/v1/email/send.json",
}


def _deliver(message: EmailMessage, what: str) -> tuple[str, str]:
    """Отправляет письмо выбранным способом. Возвращает (delivery, message_id сервиса или "").

    delivery: smtp | http | demo | error:<текст>. Ошибка не бросается — письмо в любом случае сохраняется в базе.
    """
    try:
        if settings.mail_mode == "smtp" and settings.smtp_configured:
            _send(message)
            return "smtp", ""
        if settings.mail_mode == "http" and settings.http_mail_configured:
            return "http", _send_http(message)
    except Exception as error:  # сеть, авторизация, отказ сервиса — обращение при этом не теряется
        log.exception("Не удалось отправить письмо по %s", what)
        return f"error:{_one_line(str(error) or type(error).__name__, 150)}", ""
    if settings.mail_mode in ("smtp", "http"):
        log.warning("MAIL_MODE=%s, но отправка не настроена — письмо по %s только записано в базу", settings.mail_mode, what)
    return "demo", ""


def _send_http(message: EmailMessage) -> str:
    """Отправка через HTTP API почтового сервиса (Brevo или Unisender Go). Возвращает Message-ID, если сервис его сообщил.

    Стандартные заголовки цепочки (Message-ID, In-Reply-To) сервисы задать не дают — ответ службы качества
    всё равно привязывается к обращению по метке «#N]» в теме, а Brevo возвращает настоящий Message-ID письма.
    """
    name, sender = parseaddr(str(message["From"]))
    to = [addr for _, addr in getaddresses([str(message["To"] or "")]) if addr]
    cc = [addr for _, addr in getaddresses([str(message["Cc"] or "")]) if addr]
    reply_to = parseaddr(str(message["Reply-To"] or ""))[1] or sender
    subject, text = str(message["Subject"]), message.get_content()
    provider = settings.mail_http_provider
    url = settings.mail_http_url or HTTP_URLS[provider]
    if provider == "brevo":
        payload = {"sender": {"email": sender, "name": name or sender}, "to": [{"email": a} for a in to],
                   "replyTo": {"email": reply_to}, "subject": subject, "textContent": text}
        if cc:
            payload["cc"] = [{"email": a} for a in cc]
        response = httpx.post(url, json=payload, timeout=HTTP_TIMEOUT,
                              headers={"api-key": settings.mail_http_api_key, "accept": "application/json"})
        if response.status_code not in (200, 201, 202):
            raise RuntimeError(f"Brevo {response.status_code}: {response.text[:200]}")
        return str(response.json().get("messageId") or "")
    # Unisender Go: адреса копии передаются как получатели, заголовок CC — чтобы письмо выглядело как копия
    payload = {"message": {"recipients": [{"email": a} for a in to + cc], "from_email": sender, "from_name": name or sender,
                           "reply_to": reply_to, "subject": subject, "body": {"plaintext": text},
                           "track_links": 0, "track_read": 0}}
    if cc:
        payload["message"]["headers"] = {"CC": ", ".join(cc)}
    response = httpx.post(url, json=payload, timeout=HTTP_TIMEOUT,
                          headers={"X-API-KEY": settings.mail_http_api_key, "accept": "application/json"})
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code != 200 or data.get("status") != "success":
        raise RuntimeError(f"Unisender Go {response.status_code}: {response.text[:200]}")
    return ""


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


def send_answer_to_employee(ticket_id: int, answer: str, conflict: str = "", recipients: str = "") -> dict | None:
    """Письмо сотруднику с ответом службы качества — в той же цепочке, что и вопрос.

    Нужно, чтобы ответ дошёл, даже если сотрудник закрыл чат, а служба качества нажала «Ответить», а не «Ответить всем».
    Не отправляется, если у обращения нет почты сотрудника или он уже есть среди получателей ответа службы качества.
    Возвращает {"delivery", "email_id"} или None, если письмо не нужно.
    """
    ticket = db.row("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
    if ticket is None:
        return None
    to_addr = _bare_address(ticket["user_email"])
    if not to_addr:
        conversation = db.row("SELECT user_email FROM conversations WHERE id = ?", (ticket["conversation_id"],))
        to_addr = _bare_address((conversation or {}).get("user_email", ""))
    if not to_addr or to_addr.lower() in (recipients or "").lower():
        return None

    subject = f"Re: [Вопрос по регламентам #{ticket_id}] {_one_line(ticket['question'], SUBJECT_QUESTION_LIMIT)}"
    parts = ["Здравствуйте!", "Служба качества ответила на ваш вопрос:\n" + ticket["question"].strip(),
             "Ответ:\n" + answer.strip()]
    if conflict:
        parts.append(f"Обратите внимание: ответ расходится с регламентом. {conflict.strip()} "
                     "Приоритет у утверждённого регламента.")
    parts.append("Ответ также появился в чате помощника и сохранён в базе знаний: на такой вопрос помощник теперь "
                 "отвечает сам.")
    parts.append("—\n" + settings.bot_name)
    body = "\n\n".join(parts)
    message_id = make_msgid(idstring=f"answer{ticket_id}", domain=settings.bot_email.rpartition("@")[2] or None)

    message = EmailMessage()
    message["From"] = Address(display_name=settings.bot_name, addr_spec=settings.bot_email)
    message["To"] = to_addr
    message["Reply-To"] = settings.bot_email
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = message_id
    if ticket["message_id"]:
        message["In-Reply-To"] = ticket["message_id"]
        message["References"] = ticket["message_id"]
    message["X-Auto-Response-Suppress"] = "OOF, AutoReply"
    message.set_content(body)

    delivery, real_id = _deliver(message, f"ответу сотруднику, обращение #{ticket_id}")
    message_id = real_id or message_id
    email_id = db.execute(
        "INSERT INTO emails (ticket_id, direction, from_addr, to_addr, cc_addr, subject, body, message_id,"
        " in_reply_to, delivery, created_at) VALUES (?, 'out', ?, ?, '', ?, ?, ?, ?, ?, ?)",
        (ticket_id, f"{settings.bot_name} <{settings.bot_email}>", to_addr, subject, body, message_id,
         ticket["message_id"] or "", delivery, db.now()),
    )
    return {"delivery": delivery, "email_id": email_id}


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

    delivery, real_id = _deliver(message, f"обращению #{ticket_id}")
    message_id = real_id or message_id  # настоящий Message-ID от сервиса — чтобы ответ «Ответить всем» нашёл обращение

    with db.tx() as conn:
        email_id = conn.execute(
            "INSERT INTO emails (ticket_id, direction, from_addr, to_addr, cc_addr, subject, body, message_id,"
            " delivery, created_at) VALUES (?, 'out', ?, ?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, f"{settings.bot_name} <{settings.bot_email}>", to_addr, cc_addr, subject, body,
             message_id, delivery, db.now()),
        ).lastrowid
        conn.execute("UPDATE tickets SET message_id = ? WHERE id = ?", (message_id, ticket_id))
    return {"delivery": delivery, "message_id": message_id, "email_id": email_id}
