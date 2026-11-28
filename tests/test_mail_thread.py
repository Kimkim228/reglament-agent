"""Почтовая цепочка: эскалация → ответ службы качества → разъяснение в базе знаний.

Без сети и без настоящей модели: база — временный файл SQLite, модель и поисковый индекс подменены.
"""
from __future__ import annotations

import dataclasses
import sys
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.config import settings as real_settings  # noqa: E402
from app.llm import LLMError  # noqa: E402
from app.mail import inbound, learner, outbound  # noqa: E402
from app.mail.inbound import ingest_reply, strip_quoted  # noqa: E402
from app.retrieval import Hit, Item  # noqa: E402

QUALITY = "quality@corp.test"
EXPERT = "expert@corp.test"
BOT = "bot@corp.test"
USER = "ivanov@corp.test"
QUESTION = "Можно ли перенести срок сдачи отчёта по проекту?"

FINAL_VERDICT = {
    "final": True,
    "question": "Можно ли перенести срок сдачи отчёта по проекту?",
    "answer": "Да, по служебной записке на имя руководителя подразделения.",
    "related": "F1",
    "conflict": None,
}
INTERIM_VERDICT = {"final": False, "question": QUESTION, "answer": "Уточним и вернёмся.", "related": None, "conflict": None}


class FakeIndex:
    """Подмена поискового индекса: один пункт регламента и одно старое разъяснение."""

    def __init__(self) -> None:
        self.clause = Item(
            key="DBR:1.5", kind="clause", division="ДБРЦТ", doc_code="DBR", doc_title="Проектная деятельность ДБРЦТ",
            section_no="1", section_title="Общие положения", clause_no="1.5", parent_lead="",
            text="Отчёт по проекту сдаётся не позднее 5 рабочих дней после завершения этапа.",
        )
        self.old_faq = Item(
            key="FAQ:7", kind="faq", division="", doc_code="FAQ", doc_title="Разъяснения службы качества",
            section_no="", section_title="", clause_no="7", parent_lead="", text="Вопрос: …\nОтвет службы качества: …",
        )
        self.searches: list[tuple] = []
        self.rebuilds = 0

    def search(self, queries, division=None, k=None):
        self.searches.append((queries, division, k))
        return [Hit(item=self.old_faq, score=2.0), Hit(item=self.clause, score=1.0)]

    def rebuild(self) -> None:
        self.rebuilds += 1


class FakeLLM:
    """Подмена chat_json: возвращает заранее заданный вердикт и запоминает вызовы."""

    def __init__(self) -> None:
        self.verdict: dict = dict(FINAL_VERDICT)
        self.error: Exception | None = None
        self.calls: list[dict] = []

    def __call__(self, step, system, user, request_id="", max_tokens=900):
        self.calls.append({"step": step, "system": system, "user": user, "request_id": request_id, "max_tokens": max_tokens})
        if self.error:
            raise self.error
        return dict(self.verdict)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Изолированное окружение: своя база во временном каталоге, почта в демо-режиме, без SMTP и IMAP."""
    test_settings = dataclasses.replace(
        real_settings, var_dir=tmp_path, mail_mode="demo", quality_email=QUALITY, quality_senders=[EXPERT],
        bot_email=BOT, bot_name="Помощник по регламентам", smtp_host="", imap_host="",
    )
    for module in (db, inbound, outbound):
        monkeypatch.setattr(module, "settings", test_settings)
    index, llm = FakeIndex(), FakeLLM()
    monkeypatch.setattr(learner, "get_index", lambda: index)
    monkeypatch.setattr(learner, "chat_json", llm)
    yield SimpleNamespace(settings=test_settings, index=index, llm=llm)
    connection = db._local.connections.pop(str(test_settings.db_path), None)
    if connection is not None:
        connection.close()


def make_ticket(question: str = QUESTION, user_email: str = USER, conversation_id: str = "c_test") -> int:
    now = db.now()
    db.execute(
        "INSERT OR IGNORE INTO conversations (id, user_email, created_at, updated_at) VALUES (?, ?, ?, ?)",
        (conversation_id, user_email, now, now),
    )
    return db.execute(
        "INSERT INTO tickets (conversation_id, question, context, reason, division, user_email, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (conversation_id, question, "Сотрудник: у нас сдвинулся этап.", "в регламентах нет ответа", "ДБРЦТ", user_email, now),
    )


def ticket_row(ticket_id: int) -> dict:
    return db.row("SELECT * FROM tickets WHERE id = ?", (ticket_id,))


# ---------------------------------------------------------------------- strip_quoted


def test_strip_quoted_gmail():
    body = (
        "Добрый день!\r\n\r\nДа, срок можно перенести по служебной записке.\r\n\r\n"
        "On Fri, Nov 27, 2026 at 10:15 AM Помощник по регламентам <bot@corp.test> wrote:\r\n\r\n"
        "> Здравствуйте!\r\n>\r\n> Вопрос:\r\n> Можно ли перенести срок сдачи отчёта?\r\n"
    )
    assert strip_quoted(body) == "Добрый день!\n\nДа, срок можно перенести по служебной записке."


def test_strip_quoted_gmail_russian_wrapped_header():
    body = (
        "Да, срок можно перенести.\n\n"
        "пт, 27 нояб. 2026 г. в 10:15, Помощник по регламентам <\nbot@corp.test>:\n\n"
        "> Здравствуйте!\n> Вопрос: можно ли перенести срок?\n"
    )
    assert strip_quoted(body) == "Да, срок можно перенести."


def test_strip_quoted_russian_attribution_lines():
    assert strip_quoted("Да, можно.\n\n27.11.2026 10:15, Помощник по регламентам пишет:\n> Вопрос") == "Да, можно."
    apple = "Да, можно.\n\n27 нояб. 2026 г., в 10:15, Помощник <bot@corp.test> написал(а):\n\nВопрос: можно ли?"
    assert strip_quoted(apple) == "Да, можно."


def test_strip_quoted_outlook_russian():
    body = (
        "Коллеги, добрый день.\n\nДа, можно: достаточно служебной записки.\n\nС уважением,\nАнна Петрова\n\n"
        "________________________________\n"
        "От: Помощник по регламентам <bot@corp.test>\n"
        "Отправлено: 27 ноября 2026 г. 10:15\n"
        "Кому: Служба качества <quality@corp.test>\n"
        "Копия: ivanov@corp.test\n"
        "Тема: [Вопрос по регламентам #1] Можно ли перенести срок?\n\n"
        "Здравствуйте!\n\nВопрос:\nМожно ли перенести срок сдачи отчёта?\n"
    )
    assert strip_quoted(body) == (
        "Коллеги, добрый день.\n\nДа, можно: достаточно служебной записки.\n\nС уважением,\nАнна Петрова"
    )


def test_strip_quoted_original_message_signature_and_mobile():
    original = "Уточним у юристов и вернёмся.\n\n-----Исходное сообщение-----\nFrom: bot@corp.test\nВопрос: …"
    assert strip_quoted(original) == "Уточним у юристов и вернёмся."
    assert strip_quoted("Да, можно.\n-- \nАнна Петрова\nтел. 123-45-67") == "Да, можно."
    mobile = "Да, можно.\n\nОтправлено из мобильной Почты Mail.ru\n\n> Вопрос: можно ли?"
    assert strip_quoted(mobile) == "Да, можно."


def test_strip_quoted_is_conservative():
    # Ничего не осталось после обрезки — возвращаем исходный текст
    assert strip_quoted("> Можно ли перенести срок?\n> Спасибо") == "> Можно ли перенести срок?\n> Спасибо"
    # Ответ вписан между цитатами — не режем
    inline = "Отвечаю ниже.\n\n> Можно ли перенести срок?\nДа, можно.\n\n> А на сколько?\nДо 10 рабочих дней."
    assert strip_quoted(inline) == inline
    # Подпись под цитатой ответом не считается
    signed = "Да, можно.\n\n27.11.2026 10:15, Помощник по регламентам пишет:\n> Вопрос\n\n-- \nАнна"
    assert strip_quoted(signed) == "Да, можно."
    # Обычный текст, похожий на шапку цитаты, остаётся на месте
    plain = "В пункте 3.2 регламент пишет:\nсрок — 5 дней.\nОт: руководителя нужна виза до 18:00."
    assert strip_quoted(plain) == plain


# ---------------------------------------------------------------------- исходящее письмо


def test_send_escalation_demo_stores_email(env):
    ticket_id = make_ticket(question="Можно ли перенести\nсрок сдачи отчёта по проекту? " + "Очень длинное уточнение. " * 10)
    result = outbound.send_escalation(ticket_id)

    assert result["delivery"] == "demo"
    assert result["message_id"].startswith("<") and result["message_id"].endswith("@corp.test>")
    assert ticket_row(ticket_id)["message_id"] == result["message_id"]

    stored = db.row("SELECT * FROM emails WHERE id = ?", (result["email_id"],))
    assert stored["direction"] == "out" and stored["ticket_id"] == ticket_id
    assert stored["to_addr"] == QUALITY and stored["cc_addr"] == USER
    assert stored["message_id"] == result["message_id"] and stored["delivery"] == "demo"
    assert stored["subject"].startswith(f"[Вопрос по регламентам #{ticket_id}] Можно ли перенести срок")
    assert "\n" not in stored["subject"] and len(stored["subject"]) < 120
    assert "Можно ли перенести" in stored["body"] and "у нас сдвинулся этап" in stored["body"]
    assert "в регламентах нет ответа" in stored["body"] and "ДБРЦТ" in stored["body"]
    assert "«Ответить всем»" in stored["body"]


def test_send_escalation_smtp_headers_and_failure(env, monkeypatch):
    sent: list[EmailMessage] = []

    class FakeSMTP:
        def __init__(self, host, port, **kwargs):
            assert (host, port, kwargs["timeout"]) == ("smtp.corp.test", 465, 20)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def login(self, user, password):
            assert (user, password) == (BOT, "secret")

        def send_message(self, message):
            sent.append(message)

    smtp_settings = dataclasses.replace(
        env.settings, mail_mode="smtp", smtp_host="smtp.corp.test", smtp_port=465, smtp_user=BOT,
        smtp_password="secret", smtp_ssl=True,
    )
    monkeypatch.setattr(outbound, "settings", smtp_settings)
    monkeypatch.setattr(outbound.smtplib, "SMTP_SSL", FakeSMTP)

    ticket_id = make_ticket()
    result = outbound.send_escalation(ticket_id)
    assert result["delivery"] == "smtp"
    message = sent[0]
    assert message["To"] == QUALITY and message["Cc"] == USER and message["Reply-To"] == BOT
    assert message["From"].addresses[0].addr_spec == BOT
    assert message["From"].addresses[0].display_name == "Помощник по регламентам"
    assert message["Message-ID"] == result["message_id"]
    assert QUESTION in message.get_content()
    assert b"\xd0" not in bytes(message).split(b"\n\n")[0]  # заголовки закодированы, без «сырой» кириллицы

    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(outbound.smtplib, "SMTP_SSL", refuse)
    failed = outbound.send_escalation(make_ticket())
    assert failed["delivery"] == "error:connection refused"
    stored = db.row("SELECT * FROM emails WHERE id = ?", (failed["email_id"],))
    assert stored["direction"] == "out" and stored["delivery"].startswith("error:")


# ---------------------------------------------------------------------- входящие письма


def test_match_by_in_reply_to(env):
    make_ticket(question="Другой вопрос", conversation_id="c_other")
    ticket_id = make_ticket()
    sent = outbound.send_escalation(ticket_id)

    result = ingest_reply(QUALITY, "Re: без метки в теме", "Да, можно.", message_id="<r1@mail>", in_reply_to=sent["message_id"])
    assert result["outcome"] == "learned" and result["ticket_id"] == ticket_id

    # Следующее письмо цепочки ссылается уже на ответ службы качества, а не на письмо бота
    follow_up = ingest_reply(
        USER, "Re: без метки в теме", "Спасибо!", message_id="<r2@mail>", references=f"{sent['message_id']} <r1@mail>"
    )
    assert follow_up["ticket_id"] == ticket_id


def test_match_by_subject_tag(env):
    make_ticket(question="Другой вопрос", conversation_id="c_other")
    ticket_id = make_ticket()

    result = ingest_reply(
        f"Служба качества <{QUALITY}>", f"RE: [Вопрос по регламентам #{ticket_id}] Можно ли перенести срок", "Да, можно.",
        message_id="<r1@mail>", in_reply_to="<unknown@elsewhere>",
    )
    assert result["outcome"] == "learned" and result["ticket_id"] == ticket_id


def test_unmatched_email_is_stored(env):
    make_ticket()
    result = ingest_reply(QUALITY, "Поздравляем с праздником", "Текст рассылки", message_id="<promo@mail>")

    assert result == {"outcome": "unmatched", "ticket_id": None, "faq_id": None, "email_id": result["email_id"]}
    stored = db.row("SELECT * FROM emails WHERE id = ?", (result["email_id"],))
    assert stored["direction"] == "in" and stored["outcome"] == "unmatched" and stored["ticket_id"] is None
    assert env.llm.calls == []


def test_sender_not_in_allowlist_is_ignored(env):
    ticket_id = make_ticket()
    subject = f"Re: [Вопрос по регламентам #{ticket_id}] Можно ли перенести срок"

    result = ingest_reply(f"Иван Иванов <{USER}>", subject, "Коллеги, вопрос срочный!", message_id="<u1@mail>")
    assert result["outcome"] == "ignored" and result["ticket_id"] == ticket_id and result["faq_id"] is None
    stored = db.row("SELECT * FROM emails WHERE id = ?", (result["email_id"],))
    assert stored["outcome"] == "ignored" and stored["ticket_id"] == ticket_id

    own = ingest_reply(f"Помощник <{BOT.upper()}>", subject, "Письмо самого бота", message_id="<b1@mail>")
    assert own["outcome"] == "ignored"

    assert env.llm.calls == []
    assert ticket_row(ticket_id)["status"] == "open"
    assert db.row("SELECT COUNT(*) AS n FROM faq")["n"] == 0


def test_extra_quality_sender_is_allowed(env):
    ticket_id = make_ticket()
    result = ingest_reply(f"Анна Петрова <{EXPERT.upper()}>", f"Re: [Вопрос по регламентам #{ticket_id}]", "Да, можно.")
    assert result["outcome"] == "learned"
    assert db.row("SELECT author FROM faq WHERE id = ?", (result["faq_id"],))["author"] == EXPERT


def test_interim_reply_keeps_ticket_open(env):
    ticket_id = make_ticket()
    env.llm.verdict = dict(INTERIM_VERDICT)

    result = ingest_reply(QUALITY, f"Re: [Вопрос по регламентам #{ticket_id}]", "Уточним у юристов и вернёмся.", message_id="<i1@mail>")
    assert result["outcome"] == "interim" and result["faq_id"] is None and result["ticket_id"] == ticket_id
    assert db.row("SELECT outcome FROM emails WHERE id = ?", (result["email_id"],))["outcome"] == "interim"

    ticket = ticket_row(ticket_id)
    assert ticket["status"] == "open" and ticket["answered_at"] is None and ticket["faq_id"] is None
    assert db.row("SELECT COUNT(*) AS n FROM faq")["n"] == 0
    assert db.rows("SELECT id FROM messages WHERE kind = 'quality_reply'") == []
    assert env.index.rebuilds == 0

    # Позже приходит ответ по существу — обращение закрывается
    env.llm.verdict = dict(FINAL_VERDICT)
    final = ingest_reply(QUALITY, f"Re: [Вопрос по регламентам #{ticket_id}]", "Да, можно.", message_id="<i2@mail>")
    assert final["outcome"] == "learned" and ticket_row(ticket_id)["status"] == "answered"


def test_final_reply_creates_faq_and_closes_ticket(env):
    ticket_id = make_ticket()
    sent = outbound.send_escalation(ticket_id)
    body = (
        "Добрый день!\n\nДа, срок можно перенести по служебной записке на имя руководителя.\n\n"
        "пт, 27 нояб. 2026 г. в 10:15, Помощник по регламентам <bot@corp.test>:\n"
        "> Здравствуйте!\n> Сотрудник задал вопрос по регламентам\n"
    )

    result = ingest_reply(
        f"Служба качества <{QUALITY}>", "Re: вопрос", body, message_id="<a1@mail>", in_reply_to=sent["message_id"]
    )
    assert result["outcome"] == "learned" and result["ticket_id"] == ticket_id

    faq = db.row("SELECT * FROM faq WHERE id = ?", (result["faq_id"],))
    assert faq["question"] == FINAL_VERDICT["question"] and faq["answer"] == FINAL_VERDICT["answer"]
    assert faq["related_chunk_id"] == "DBR:1.5" and faq["division"] == "ДБРЦТ"
    assert faq["author"] == QUALITY and faq["ticket_id"] == ticket_id and faq["active"] == 1
    assert faq["conflict_note"] == ""

    ticket = ticket_row(ticket_id)
    assert ticket["status"] == "answered" and ticket["answered_at"] and ticket["faq_id"] == faq["id"]

    message = db.row("SELECT * FROM messages WHERE conversation_id = 'c_test' AND kind = 'quality_reply'")
    assert message["role"] == "assistant"
    assert message["content"].startswith("Служба качества ответила на ваш вопрос")
    assert FINAL_VERDICT["answer"] in message["content"] and "базу знаний" in message["content"]
    assert db.loads(message["payload"]) == {
        "ticket_id": ticket_id, "faq_id": faq["id"], "answer": FINAL_VERDICT["answer"],
        "related_label": "«Проектная деятельность ДБРЦТ», п. 1.5", "conflict_note": "",
    }

    stored = db.row("SELECT * FROM emails WHERE id = ?", (result["email_id"],))
    assert stored["direction"] == "in" and stored["outcome"] == "learned" and stored["delivery"] == "imap"
    assert env.index.rebuilds == 1
    assert env.index.searches[0][1:] == ("ДБРЦТ", 5)

    # Один вызов модели; в запросе — очищенный ответ и только пункты регламентов
    assert len(env.llm.calls) == 1
    call = env.llm.calls[0]
    assert call["step"] == "почта" and call["request_id"] == f"ticket-{ticket_id}" and call["max_tokens"] == 700
    assert "по служебной записке" in call["user"] and "Сотрудник задал вопрос по регламентам" not in call["user"]
    assert "[F1] «Проектная деятельность ДБРЦТ», п. 1.5" in call["user"] and "[F2]" not in call["user"]


def test_conflict_with_regulation_is_recorded(env):
    ticket_id = make_ticket()
    conflict = "Регламент требует сдать отчёт за 5 рабочих дней, ответ разрешает 15."
    env.llm.verdict = {**FINAL_VERDICT, "final": "true", "related": "[F1]", "conflict": conflict}

    result = ingest_reply(QUALITY, f"Re: [Вопрос по регламентам #{ticket_id}]", "Сдавайте в течение 15 дней.")
    assert result["outcome"] == "learned"
    assert db.row("SELECT conflict_note FROM faq WHERE id = ?", (result["faq_id"],))["conflict_note"] == conflict
    message = db.row("SELECT * FROM messages WHERE kind = 'quality_reply'")
    assert conflict in message["content"] and db.loads(message["payload"])["conflict_note"] == conflict


def test_duplicate_message_id_is_ignored(env):
    ticket_id = make_ticket()
    args = (QUALITY, f"Re: [Вопрос по регламентам #{ticket_id}]", "Да, можно.")

    first = ingest_reply(*args, message_id="<same@mail>")
    second = ingest_reply(*args, message_id="<same@mail>")

    assert first["outcome"] == "learned"
    assert second["outcome"] == "ignored" and second["faq_id"] is None and second["email_id"] == first["email_id"]
    assert db.row("SELECT COUNT(*) AS n FROM faq")["n"] == 1
    assert db.row("SELECT COUNT(*) AS n FROM emails WHERE direction = 'in'")["n"] == 1
    assert len(env.llm.calls) == 1


def test_llm_failure_keeps_the_answer(env):
    ticket_id = make_ticket()
    env.llm.error = LLMError("провайдер недоступен")

    result = ingest_reply(QUALITY, f"Re: [Вопрос по регламентам #{ticket_id}]", "Да, можно.\n-- \nАнна")
    assert result["outcome"] == "learned"
    faq = db.row("SELECT * FROM faq WHERE id = ?", (result["faq_id"],))
    assert faq["question"] == QUESTION and faq["answer"] == "Да, можно."
    assert faq["related_chunk_id"] == "DBR:1.5" and faq["conflict_note"] == ""
    assert ticket_row(ticket_id)["status"] == "answered"


# ---------------------------------------------------------------------- IMAP


def test_poll_once_reads_mailbox(env, monkeypatch):
    ticket_id = make_ticket()
    sent = outbound.send_escalation(ticket_id)

    answer = EmailMessage()
    answer["From"] = f"Анна Петрова <{QUALITY}>"
    answer["To"] = BOT
    answer["Subject"] = f"Re: [Вопрос по регламентам #{ticket_id}] Можно ли перенести срок сдачи отчёта по проекту?"
    answer["Message-ID"] = "<answer-1@mail.corp.test>"
    answer["In-Reply-To"] = sent["message_id"]
    answer.set_content("Да, можно.\n\nOn Fri, Nov 27, 2026 at 10:15 AM Bot <bot@corp.test> wrote:\n> Вопрос\n")

    thanks = EmailMessage()  # сотрудник благодарит письмом без текстовой части
    thanks["From"] = USER
    thanks["Subject"] = answer["Subject"]
    thanks["Message-ID"] = "<thanks-1@mail.corp.test>"
    thanks["References"] = f"{sent['message_id']} <answer-1@mail.corp.test>"
    thanks.set_content("<html><body><p>Спасибо,&nbsp;коллеги!</p><p>Иван</p></body></html>", subtype="html")

    personal = EmailMessage()  # личное письмо в том же ящике: бот не должен ни читать, ни помечать его
    personal["From"] = "friend@example.test"
    personal["Subject"] = "Встреча в субботу"
    personal["Message-ID"] = "<personal-1@example.test>"
    personal.set_content("Привет! Увидимся в субботу?")

    mailbox = {b"1": bytes(answer), b"2": bytes(thanks), b"3": bytes(personal)}

    class FakeIMAP:
        last = None

        def __init__(self, host, port, **kwargs):
            self.seen, self.closed = [], False
            FakeIMAP.last = self

        def login(self, user, password):
            return "OK", [b""]

        def select(self, folder):
            return "OK", [b"2"]

        def search(self, charset, criterion):
            assert criterion == "UNSEEN"
            return "OK", [b"1 2 3"]

        def fetch(self, number, parts):
            assert "PEEK" in parts  # бот никогда не читает письмо так, чтобы оно стало прочитанным
            self.fetched = getattr(self, "fetched", []) + [(number, "HEADER" in parts)]
            return "OK", [(number + b" (RFC822 {1}", mailbox[number]), b")"]

        def store(self, number, command, flags):
            self.seen.append((number, command, flags))
            return "OK", [b""]

        def logout(self):
            self.closed = True

    imap_settings = dataclasses.replace(env.settings, imap_host="imap.corp.test", imap_user=BOT, imap_password="secret")
    monkeypatch.setattr(inbound, "settings", imap_settings)
    monkeypatch.setattr(inbound.imaplib, "IMAP4_SSL", FakeIMAP)

    assert inbound.poll_once() == 2
    assert FakeIMAP.last.closed
    assert FakeIMAP.last.seen == [(b"1", "+FLAGS", "\\Seen"), (b"2", "+FLAGS", "\\Seen")]
    assert (b"3", False) not in FakeIMAP.last.fetched  # у личного письма прочитаны только заголовки

    emails = db.rows("SELECT * FROM emails WHERE direction = 'in' ORDER BY id")
    assert [e["outcome"] for e in emails] == ["learned", "ignored"]
    assert emails[0]["from_addr"] == f"Анна Петрова <{QUALITY}>" and emails[0]["ticket_id"] == ticket_id
    assert emails[0]["subject"].startswith("Re: [Вопрос по регламентам #")
    assert emails[1]["body"] == "Спасибо, коллеги!\nИван" and emails[1]["ticket_id"] == ticket_id
    assert ticket_row(ticket_id)["status"] == "answered"
    assert "On Fri" not in env.llm.calls[0]["user"]


def test_poller_is_noop_without_imap(env):
    assert inbound.poll_once() == 0
    inbound.start_poller()
    assert inbound._poller is None


def test_employee_gets_answer_by_email(env):
    ticket_id = make_ticket()
    sent = outbound.send_escalation(ticket_id)
    ingest_reply(QUALITY, "Re: вопрос", "Да, срок можно перенести.", message_id="<e1@mail>", in_reply_to=sent["message_id"])
    mail = db.row("SELECT * FROM emails WHERE direction = 'out' AND to_addr = ?", (USER,))
    assert mail is not None and mail["ticket_id"] == ticket_id and mail["delivery"] == "demo"
    assert mail["subject"].startswith(f"Re: [Вопрос по регламентам #{ticket_id}]")
    assert mail["in_reply_to"] == sent["message_id"] and FINAL_VERDICT["answer"] in mail["body"]


def test_no_duplicate_email_when_quality_replied_to_all(env):
    ticket_id = make_ticket()
    sent = outbound.send_escalation(ticket_id)
    ingest_reply(QUALITY, "Re: вопрос", "Да.", message_id="<e2@mail>", in_reply_to=sent["message_id"],
                 recipients=f"{BOT}, {USER}")
    assert db.row("SELECT id FROM emails WHERE direction = 'out' AND to_addr = ?", (USER,)) is None


def test_no_email_without_employee_address(env):
    ticket_id = make_ticket(user_email="", conversation_id="c_noemail")
    sent = outbound.send_escalation(ticket_id)
    ingest_reply(QUALITY, "Re: вопрос", "Да.", message_id="<e3@mail>", in_reply_to=sent["message_id"])
    assert db.row("SELECT COUNT(*) AS n FROM emails WHERE direction = 'out'")["n"] == 1  # только письмо в службу качества


class FakeResponse:
    def __init__(self, status, data):
        self.status_code, self._data = status, data
        self.headers = {"content-type": "application/json"}
        self.text = str(data)

    def json(self):
        return self._data


def test_send_escalation_via_brevo_http(env, monkeypatch):
    calls = []

    def fake_post(url, json, timeout, headers):
        calls.append((url, json, headers))
        return FakeResponse(201, {"messageId": "<real-id@smtp-relay.brevo.com>"})

    monkeypatch.setattr(outbound, "settings", dataclasses.replace(
        env.settings, mail_mode="http", mail_http_provider="brevo", mail_http_api_key="key-123", mail_http_url=""))
    monkeypatch.setattr(outbound.httpx, "post", fake_post)
    ticket_id = make_ticket()
    result = outbound.send_escalation(ticket_id)
    url, payload, headers = calls[0]
    assert url == "https://api.brevo.com/v3/smtp/email" and headers["api-key"] == "key-123"
    assert payload["sender"]["email"] == BOT and payload["to"] == [{"email": QUALITY}] and payload["cc"] == [{"email": USER}]
    assert payload["replyTo"] == {"email": BOT} and QUESTION in payload["textContent"]
    assert f"#{ticket_id}]" in payload["subject"]
    assert result["delivery"] == "http" and result["message_id"] == "<real-id@smtp-relay.brevo.com>"
    assert ticket_row(ticket_id)["message_id"] == "<real-id@smtp-relay.brevo.com>"  # ответ «всем» найдёт обращение


def test_send_escalation_via_unisender_http_and_failure(env, monkeypatch):
    calls = []
    monkeypatch.setattr(outbound, "settings", dataclasses.replace(
        env.settings, mail_mode="http", mail_http_provider="unisender", mail_http_api_key="key-9", mail_http_url=""))
    monkeypatch.setattr(outbound.httpx, "post",
                        lambda url, json, timeout, headers: calls.append((url, json, headers)) or
                        FakeResponse(200, {"status": "success", "job_id": "j1"}))
    result = outbound.send_escalation(make_ticket())
    url, payload, headers = calls[0]
    assert url.startswith("https://goapi.unisender.ru/") and headers["X-API-KEY"] == "key-9"
    message = payload["message"]
    assert {r["email"] for r in message["recipients"]} == {QUALITY, USER} and message["from_email"] == BOT
    assert result["delivery"] == "http"

    monkeypatch.setattr(outbound.httpx, "post",
                        lambda url, json, timeout, headers: FakeResponse(400, {"status": "error", "message": "bad key"}))
    failed = outbound.send_escalation(make_ticket())
    assert failed["delivery"].startswith("error:Unisender Go 400")
