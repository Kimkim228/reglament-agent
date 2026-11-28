"""Цикл агента: планирование → поиск → ответ → проверки → (уточнение | ответ | эскалация | отказ).

Агент ограничен по числу шагов модели, сам выбирает инструмент на каждом шаге и помнит состояние диалога.
Типичный путь — три вызова модели: планирование поиска, ответ, проверка смысла.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any, Iterator

from .. import db, llm
from ..config import settings
from ..glossary import load_glossary
from ..llm import LLMError
from ..textnorm import lemmas
from ..verify import (RE_MUST_IN_QUOTE, RE_SAYS_MUST, RE_STRICT_MUST, Source, Statement, check_statements,
                      cited_divisions, foreign_numbers, foreign_terms)
from . import memory, prompts, tools
from .memory import State

log = logging.getLogger(__name__)

DONT_KNOW = "Не знаю"
REFUSE_TEXT = ("Этот вопрос не относится к базе регламентов компании, поэтому ответить на него я не могу. "
               "Обратитесь, пожалуйста, к своему руководителю.")
GREET_TEXT = ("Здравствуйте! Я отвечаю на вопросы по регламентам компании: пресейл, расчёт трудозатрат, проектная "
              "деятельность, подрядчики, приёмка, отчётность. Задайте вопрос — и, если можно, назовите подразделение.")
RE_DONT_KNOW = re.compile(r"не\s+знаю|не\s+уверен|все\s+вариант|любо[ей]|без\s+разницы|не\s+важно|неважно", re.I)
# Вопрос сразу про все подразделения: сравнение, «где быстрее», «везде ли»
RE_ALL_DIVISIONS = re.compile(r"в\s+как(ом|их)\s+(из\s+)?(подразделени|дирекци)|во\s+всех|для\s+всех|"
                              r"по\s+всем|всех\s+подразделени|в\s+каждом\s+подразделени|"
                              r"по\s+всем\s+подразделени|везде|сравни|чем\s+отлича|разниц[аы]\s+между|во\s+всех\s+тр[её]х", re.I)
RE_DEFINITION = re.compile(r"^\s*(что\s+(такое|значит|означает)|кто\s+так(ой|ая|ие)|расшифр|как\s+расшифр|"
                           r"что\s+за\s+сокращени|что\s+это\s+за)", re.I)
RE_THANKS = re.compile(r"^\W*(спасибо|благодар|понял|понятно|ок\b|окей|ясно|пока\b|до свидания)", re.I)
THANKS_TEXT = "Пожалуйста! Если появятся ещё вопросы по регламентам — пишите."
TASK_TEXT = ("Я не выполняю задания вроде писем, текстов или расчётов — только отвечаю на вопросы по регламентам компании. "
             "Если в вашей задаче есть вопрос о том, как по регламенту положено действовать, задайте его — отвечу со ссылкой "
             "на пункт.")
PERSONAL_TEXT = ("Вопросы о личных выплатах, отпуске и условиях работы не относятся к регламентам проектной деятельности. "
                 "Обратитесь, пожалуйста, к своему руководителю или в HR.")


# --------------------------------------------------------------------------- публичный интерфейс

def run(conversation_id: str | None, message: str, user_email: str = "", visitor: str = "",
        client: str = "") -> Iterator[dict]:
    """Обрабатывает сообщение сотрудника. Отдаёт события шагов и последним — результат (см. docs/CONTRACTS.md)."""
    started = time.monotonic()
    request_id = "r_" + secrets.token_hex(6)
    message = (message or "").strip()
    conversation_id, state = memory.load(conversation_id, (user_email or "").strip(), visitor, client)
    # Ответ на уточнение номером варианта («2», «2.») — это текст соответствующей кнопки
    number = re.fullmatch(r"\s*(\d)\s*[.)]?\s*", message)
    if number and state.awaiting_clarification and 1 <= int(number.group(1)) <= len(state.options):
        message = state.options[int(number.group(1)) - 1]
    email = (user_email or "").strip() or memory.user_email(conversation_id)
    history = memory.history(conversation_id)
    memory.add_message(conversation_id, "user", message)
    trace: list[dict] = []

    divisions_before = list(state.divisions)
    repeat_of = _normalized(message) == state.escalated_message and state.escalated_ticket
    open_ticket = db.row("SELECT id FROM tickets WHERE id = ? AND status = 'open'", (state.escalated_ticket,)) \
        if repeat_of else None
    if open_ticket:  # тот же вопрос, обращение ещё открыто — второе не создаём и модель не вызываем
        result = _result("escalated", f"Этот вопрос уже передан в службу качества ({settings.quality_email}), "
                                      f"обращение №{open_ticket['id']}. Как только придёт ответ, он появится в этом чате.",
                         ticket={"id": open_ticket["id"], "quality_email": settings.quality_email, "duplicate": True})
        yield _finish(result, request_id, conversation_id, state, message, trace, started)
        return
    try:
        result = yield from _process(request_id, conversation_id, state, message, history, email, trace)
        # Поиск по всем подразделениям (когда в прежнем ответа нет) не должен стирать подразделение диалога:
        # если вопрос всё равно ушёл в службу качества, следующий вопрос снова идёт по прежнему подразделению
        if result.get("kind") == "escalated" and divisions_before and not state.divisions and not state.all_divisions:
            state.divisions = divisions_before
    except LLMError as error:
        log.warning("Ошибка модели: %s", error)
        result = _result("error", "Языковая модель сейчас недоступна. Попробуйте ещё раз через минуту или обратитесь "
                                  f"в службу качества: {settings.quality_email}.")
    except Exception:
        log.exception("Сбой агента")
        result = _result("error", "Произошла внутренняя ошибка. Попробуйте ещё раз или обратитесь в службу качества: "
                                  f"{settings.quality_email}.")

    yield _finish(result, request_id, conversation_id, state, message, trace, started)


def escalate(conversation_id: str, user_email: str = "", reason: str = "по запросу сотрудника", visitor: str = "",
             client: str = "") -> dict:
    """Эскалация последнего вопроса по кнопке «Спросить службу качества»."""
    started = time.monotonic()
    request_id = "r_" + secrets.token_hex(6)
    conversation_id, state = memory.load(conversation_id, (user_email or "").strip(), visitor, client)
    email = (user_email or "").strip() or memory.user_email(conversation_id)
    question = state.question
    if not question:
        last = db.row("SELECT content FROM messages WHERE conversation_id = ? AND role = 'user' ORDER BY id DESC LIMIT 1",
                      (conversation_id,))
        question = (last or {}).get("content", "")
    trace: list[dict] = []
    last_kind = (db.row("SELECT kind FROM messages WHERE conversation_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                        (conversation_id,)) or {}).get("kind", "")
    if not question or not last_kind:
        result = _result("error", "Сначала задайте вопрос — тогда я смогу передать его в службу качества.")
    elif last_kind == "refused":
        result = _result("refused", REFUSE_TEXT)
    else:
        result = _escalate(conversation_id, state, question, reason, email, trace)
    return _finish(result, request_id, conversation_id, state, question, trace, started, log_query=bool(question))


# --------------------------------------------------------------------------- основной процесс

def _process(request_id: str, conversation_id: str, state: State, message: str, history: str,
             email: str, trace: list[dict]) -> Iterator[dict]:
    rules = tools.rules()
    was_awaiting = state.awaiting_clarification

    if not re.search(r"[A-Za-zА-Яа-яЁё]{2}", message):
        return _result("refused", "Задайте, пожалуйста, вопрос словами — например: «В какой срок назначают руководителя "
                                  "проекта в ДБРЦТ?»")

    # ---- Шаг 1. Планирование: что спрашивают, о каком подразделении, как искать
    yield _step("Разбираю вопрос…")
    plan = llm.chat_json(
        "планирование",
        prompts.PLANNER_SYSTEM.format(
            divisions="\n".join(f"- {d.name} (говорят также: {', '.join(d.aliases[:4])})" for d in rules.divisions),
            glossary=load_glossary().prompt_block(),
        ),
        prompts.PLANNER_USER.format(
            known_division=_division_text(state) or "не установлено",
            history=history,
            message=message,
        ),
        request_id=request_id, max_tokens=500,
    )
    action = str(plan.get("action") or "search").lower()
    trace.append({"step": "планирование", "detail": f"{action}: {plan.get('reason') or ''}".strip()})

    # Модель может «угадать» подразделение или решить, что сотрудник его не знает. Оба вывода принимаются
    # только с подтверждением в словах самого сотрудника — иначе правило «спросить подразделение» обходится.
    in_text = _divisions_in_text(message, rules)
    confirmed = {*in_text, *state.divisions}
    planned = _resolve_divisions(plan.get("divisions"), rules)
    # Опечатки и английский («тех дирекцыя», «Tech Directorate») код не узнает сам: тогда модель обязана
    # привести дословные слова сотрудника, и они должны действительно быть в сообщении
    quote = re.sub(r"\s+", " ", str(plan.get("division_quote") or "")).strip().strip("«»\"'").lower()
    quoted = len(quote) >= 2 and quote in re.sub(r"\s+", " ", message).lower()
    if quoted:
        confirmed.update(planned)
    named = [d for d in planned if d in confirmed]
    # Подразделение названо в ЭТОМ сообщении, а не повторено моделью из прошлой темы диалога
    named_now = bool(in_text) or (quoted and bool(planned))
    if not named and (was_awaiting or in_text):
        named = in_text
    says_dont_know = bool(RE_DONT_KNOW.search(message)) or (len(in_text) < 2 and bool(RE_ALL_DIVISIONS.search(message)))
    dont_know = says_dont_know and (was_awaiting or plan.get("user_does_not_know_division") is True
                                    or bool(RE_ALL_DIVISIONS.search(message)))
    # Сообщение считается ответом на уточняющий вопрос, если в нём подразделение, «не знаю» или оно совсем короткое
    bare_division = bool(in_text) and len(message.split()) <= 4 and bool(state.question)
    if bare_division and not was_awaiting:
        was_awaiting = True  # «Техническая дирекция» после ответа = тот же вопрос для другого подразделения
        trace.append({"step": "подразделение", "detail": "сотрудник назвал подразделение — повторяю прошлый вопрос для него"})
    # Короткое продолжение («а для ИБ?», «а если не успею?») — тот же вопрос с новым условием
    followup = (not was_awaiting and bool(state.question) and
                (len(message.split()) <= 6 or re.match(r"^\s*(а|и|но|ну)\s", message, re.I) is not None))
    is_reply = was_awaiting and (bool(named) or dont_know or len(message.split()) <= 3)
    if action in ("greet", "refuse") and not is_reply:
        state.awaiting_clarification = False
        if action == "greet":
            return _result("refused", THANKS_TEXT if (RE_THANKS.search(message) and history_has_answer(history))
                           else GREET_TEXT)
        kind = str(plan.get("refuse_kind") or "").lower()
        return _result("refused", TASK_TEXT if kind == "task" else PERSONAL_TEXT if kind == "personal" else REFUSE_TEXT)

    if RE_LIST_DOCS.search(message):
        trace.append({"step": "список регламентов", "detail": "ответ из перечня загруженных документов"})
        return _documents_answer()

    # «Расшифруй РТЗ», «что такое ТКП» — ответ по официальному глоссарию заказчика, без лишних шагов
    glossary_answer = _glossary_answer(message)
    if glossary_answer and not was_awaiting:
        trace.append({"step": "глоссарий", "detail": "термин найден в глоссарии заказчика"})
        return glossary_answer

    previous_question = state.question
    fallback = f"{state.question} (уточнение сотрудника: {message})" if was_awaiting and state.question else message
    question = str(plan.get("question") or fallback).strip()
    if was_awaiting:
        if state.clarifications:
            state.clarifications[-1]["a"] = message
        state.awaiting_clarification = False
    else:  # новый вопрос: счётчик уточнений начинается заново, подразделение из диалога сохраняется
        state.clarify_count = 0
        state.clarifications = []
    state.question = question

    # Подразделение, названное в одном из прошлых вопросов диалога: применяем, но перепроверяем без фильтра,
    # если по нему ничего не нашлось
    inherited = not was_awaiting and not named_now and len(state.divisions) == 1
    if named:
        state.divisions, state.all_divisions = named, False
    elif dont_know and not state.divisions:
        state.divisions, state.all_divisions = [], True
    if inherited:
        trace.append({"step": "подразделение", "detail": f"из предыдущего вопроса диалога: {state.divisions[0]}"})

    # ---- Шаг 2. Инструмент «поиск»
    original = ([previous_question, fallback] if (was_awaiting and previous_question)
                else [message, f"{previous_question} {message}"] if (followup and previous_question) else [])
    queries = _unique([question, *original, *[str(q) for q in (plan.get("queries") or []) if q]])[:5]
    yield _step("Ищу в регламентах…")
    fragments = tools.Fragments()
    found = _search(queries, state)
    fragments.add(found)
    for item in [i for i in found if i.kind == "clause"][:2]:
        fragments.add(tools.get_neighbors(item.key, 1))
    fragments.add(tools.glossary_items(f"{message} {question}"))
    trace.append({"step": "поиск", "detail": f"запросов: {len(queries)}, фрагментов: {len(fragments)}"
                                              + (f", фильтр: {state.divisions[0]}" if len(state.divisions) == 1 else "")})

    # ---- Шаг 3. Ответ с проверками; модель может запросить ещё поиск или чтение соседних пунктов
    feedback = ""
    read_more = regenerated = leak_regenerated = meaning_regenerated = dropped = False
    obligation_regenerated = division_regenerated = False
    searches = 0
    nudged = False

    def widen() -> bool:
        """Подразделение взято из прошлого вопроса и ответа по нему нет — ищем заново по всем подразделениям."""
        nonlocal inherited, fragments, feedback
        if not inherited:
            return False
        inherited = False
        state.divisions = []
        fragments = tools.Fragments()
        fragments.add(_search(queries, state))
        feedback = ""
        trace.append({"step": "поиск без фильтра", "detail": f"по прежнему подразделению ответа нет; фрагментов: {len(fragments)}"})
        return True

    specific = {d for d in rules.names}
    full_question = _question_with_clarifications(question, state)

    for _ in range(max(1, settings.max_agent_steps)):
        yield _step("Формулирую ответ…" if not feedback else "Исправляю ответ по замечаниям проверки…")
        out = llm.chat_json(
            "ответ",
            prompts.ANSWER_SYSTEM.format(division_rule=_division_rule(state, fragments, rules),
                                         clarify_rule=_clarify_rule(state)),
            prompts.ANSWER_USER.format(question=full_question, fragments=fragments.render(), feedback=feedback,
                                       glossary=tools.glossary_block(list(fragments.by_alias.values()))),
            request_id=request_id, max_tokens=1200,
        )
        action = str(out.get("action") or "").lower()

        if action == "search" and searches >= 2:
            # Поиск исчерпан: даём модели ответить по найденному вместо того, чтобы сдаться
            feedback = ("\nПовторный поиск больше недоступен. Ответь по имеющимся фрагментам, задай уточняющий вопрос "
                        "или верни \"escalate\".")
            trace.append({"step": "повторный поиск", "detail": "лимит поиска исчерпан — ответ по найденному"})
            continue

        if action == "search":
            searches += 1
            more = _unique([str(q) for q in (out.get("queries") or []) if q])[:3]
            added = fragments.add(_search(more, state)) if more else []
            trace.append({"step": "повторный поиск", "detail": f"{'; '.join(more)} → новых фрагментов: {len(added)}"})
            yield _step("Уточняю поиск…")
            continue

        if action == "read" and not read_more:
            read_more = True
            item = fragments.by_alias.get(str(out.get("id") or "").strip("[]").upper())
            added = fragments.add(tools.read_neighbors(item.key)) if item else []
            trace.append({"step": "чтение соседних пунктов", "detail": f"{item.label if item else '—'} → добавлено: {len(added)}"})
            yield _step("Читаю соседние пункты…")
            continue

        if action == "clarify":
            text = str(out.get("question") or "").strip()
            if (state.divisions or state.all_divisions) and re.search(r"подразделени|дирекци", text, re.I) \
                    and "division_asked" not in feedback:
                feedback = ("\nПодразделение уже известно (или сотрудник просит все варианты) — не спрашивай его снова. "
                            "Ответь по фрагментам, показав нормы подразделений отдельно. division_asked")
                trace.append({"step": "уточнение", "detail": "повторный вопрос о подразделении заменён ответом"})
                continue
            if text and state.clarify_count < settings.max_clarifications:
                options = [str(o).strip() for o in (out.get("options") or []) if str(o).strip()][:5]
                trace.append({"step": "уточнение", "detail": text})
                return _clarify(state, text, options)
            return _escalate(conversation_id, state, question,
                             "После уточнений не удалось однозначно определить ответ.", email, trace)

        if action == "answer":
            check = check_statements(out.get("statements"), fragments.by_alias, specific)
            if check.problems and not regenerated:
                regenerated = True
                feedback = prompts.FEEDBACK_BLOCK.format(problems="\n".join(f"- {p}" for p in check.problems))
                trace.append({"step": "проверка цитат", "detail": f"замечаний: {len(check.problems)} — перегенерация"})
                continue
            statements = check.statements
            # Допущения из вопроса и чужие числа: слово или число есть в вопросе/утверждении, но не в пункте
            leaked = _leaked_terms(statements, full_question, fragments, rules)
            if leaked and not leak_regenerated:
                leak_regenerated = True
                feedback = prompts.FEEDBACK_BLOCK.format(problems="\n".join(f"- {p}" for p in leaked.values()))
                trace.append({"step": "проверка допущений", "detail": f"слова не из регламента: {len(leaked)} — перегенерация"})
                continue
            if leaked:
                dropped = True
                statements = [s for n, s in enumerate(statements, start=1) if n not in leaked]
            if not statements:
                if widen():
                    yield _step("Ищу по всем подразделениям…")
                    continue
                return _escalate(conversation_id, state, question,
                                 "Ответ не удалось подтвердить дословными цитатами из регламентов.", email, trace)
            if check.problems:  # часть утверждений не подтвердилась и после перегенерации — они не показываются
                dropped = True
            trace.append({"step": "проверка цитат", "detail": f"подтверждено утверждений: {len(statements)}"
                                                                + (", часть отброшена" if check.problems else "")})

            # Правило подразделения: норма конкретного подразделения не выдаётся, пока подразделение не установлено
            if not state.divisions and not state.all_divisions:
                cited = cited_divisions(statements)
                top = [i.division for i in list(fragments.by_alias.values())[:4] if rules.is_specific(i.division)]
                candidates = _unique([*top, *cited])
                if RE_DEFINITION.search(message):  # «что такое ТКП» — подразделение на определение не влияет
                    candidates = cited
                if cited and len(candidates) > 1:
                    if state.clarify_count < settings.max_clarifications:
                        trace.append({"step": "проверка подразделения",
                                      "detail": "подразделение не названо, нормы различаются — уточняю"})
                        return _clarify(state, "Уточните, пожалуйста, о каком подразделении идёт речь: "
                                               "в регламентах разных подразделений порядок отличается.",
                                        [*candidates, DONT_KNOW])
                    if len(cited) < 2:
                        return _escalate(conversation_id, state, question,
                                         "Подразделение не удалось установить после уточнений.", email, trace)
                elif cited:
                    trace.append({"step": "проверка подразделения",
                                  "detail": f"тема есть только в регламентах: {cited[0]}"})

            if settings.verify_with_llm:
                yield _step("Проверяю ответ по цитатам…")
                caveat_text = _clean_caveat(out.get("caveat"))
                failed, caveat_ok = _verify_meaning(full_question, statements, caveat_text, fragments, request_id, trace)
                if not caveat_ok:
                    out["caveat"] = SAFE_CAVEAT
                if failed and not meaning_regenerated:
                    meaning_regenerated = True
                    feedback = prompts.FEEDBACK_BLOCK.format(problems="\n".join(f"- {p}" for p in failed.values()))
                    continue
                if failed:
                    dropped = True
                    statements = [s for n, s in enumerate(statements, start=1) if n not in failed]
                    if not statements:
                        return _escalate(conversation_id, state, question,
                                         "Ответ не прошёл проверку на соответствие регламентам.", email, trace)

            if RE_ASKS_OBLIGATION.search(message) or RE_ASKS_OBLIGATION.search(question):
                # «Да, обязан» — только если в самой цитате сказано об обязанности; перечень требований — не обязанность
                claims = [n for n, s in enumerate(statements, start=1)
                          if RE_SAYS_MUST.search(s.text) and not RE_STRICT_MUST.search(" ".join(x.quote for x in s.sources))]
                if claims and not obligation_regenerated:
                    obligation_regenerated = True
                    feedback = prompts.FEEDBACK_BLOCK.format(problems="\n".join(
                        f"- Утверждение {n}: в цитате нет слов об обязанности — не отвечай «да», «обязательно», «должен». "
                        "Перескажи, что именно сказано в пункте (например, что это пункт перечня), без вывода об обязательности."
                        for n in claims))
                    trace.append({"step": "проверка обязательности", "detail": f"«да, обязан» без обязанности в цитате: {len(claims)} — перегенерация"})
                    continue
                if claims:
                    dropped = True
                    statements = [s for n, s in enumerate(statements, start=1) if n not in claims]
                    if not statements:
                        return _escalate(conversation_id, state, question,
                                         "Ответ не удалось подтвердить: в регламенте не сказано об обязательности.", email, trace)
                quotes = " ".join(src.quote for s in statements for src in s.sources)
                if not RE_STRICT_MUST.search(quotes):
                    out["caveat"] = f"{NOT_MANDATORY_NOTE} {_clean_caveat(out.get('caveat'))}".strip()
            # Сравнение или «не знаю»: если пункты пропущенного подразделения есть среди найденных — просим ответить и по нему
            expected = state.divisions if len(state.divisions) > 1 else (rules.names if state.all_divisions else [])
            covered = {s.division for s in statements if s.division}
            available = {i.division for i in fragments.by_alias.values() if getattr(i, "kind", "") == "clause"}
            lacking = [d for d in expected if d not in covered and d in available]
            if covered and lacking and not division_regenerated:
                division_regenerated = True
                feedback = prompts.FEEDBACK_BLOCK.format(problems=
                    f"- Ответ нужен по каждому подразделению отдельно. Во фрагментах есть пункты подразделения "
                    f"{', '.join(lacking)} — добавь отдельное утверждение по нему со своей цитатой (если пункт отвечает на вопрос).")
                trace.append({"step": "проверка подразделений", "detail": f"нет ответа по: {', '.join(lacking)} — перегенерация"})
                continue
            return _answer(statements, out, state, dropped, fragments)

        if action == "escalate":
            if widen():
                yield _step("Ищу по всем подразделениям…")
                continue
            return _escalate(conversation_id, state, question, str(out.get("reason") or "В регламентах нет ответа."),
                             email, trace)

        trace.append({"step": "ответ", "detail": f"неожиданное действие модели: {action or '—'}"})
        if nudged:
            break
        nudged = True
        feedback = ("\nВерни одно из действий: \"answer\", \"clarify\", \"search\", \"read\" или \"escalate\" — "
                    "строго в формате JSON из инструкции.")

    return _escalate(conversation_id, state, question, "Не удалось получить подтверждённый ответ за отведённое число шагов.",
                     email, trace)


# --------------------------------------------------------------------------- шаги и инструменты

def _search(queries: list[str], state: State) -> list:
    return _with_conflicting_clauses(_search_raw(queries, state))


def _with_conflicting_clauses(found: list) -> list:
    """К разъяснению, которое расходится с регламентом, добавляется сам пункт регламента: ответ строится по нему."""
    extra = []
    keys = {getattr(i, "key", "") for i in found}
    for item in found:
        meta = getattr(item, "meta", None) or {}
        related = meta.get("related_chunk_id") or ""
        if getattr(item, "kind", "") == "faq" and meta.get("conflict_note") and related and related not in keys:
            clause = tools.get_item(related)
            if clause is not None:
                extra.append(clause)
                keys.add(related)
    return found + extra


def conflict_caveat(fragments, statements=None) -> str:
    """Пометка о расхождении разъяснения службы качества с регламентом — только если ответ опирается на спорный пункт."""
    cited = {src.key for s in (statements or []) for src in s.sources}
    notes = []
    for item in fragments.by_alias.values():
        meta = getattr(item, "meta", None) or {}
        if getattr(item, "kind", "") == "faq" and meta.get("conflict_note") and meta.get("related_chunk_id") in cited:
            where = f" с пунктом {meta['related_label']}" if meta.get("related_label") else " с регламентом"
            note = re.sub(r"\s*(?:во?\s+)?(?:фрагмент\w*\s+)?\[?\b[FfФ]\d+\b\]?", "", meta["conflict_note"]).strip().rstrip(".")
            note = note[:1].lower() + note[1:]
            notes.append(f"Разъяснение службы качества №{item.clause_no} расходится{where}: {note}. "
                         "Приоритет у утверждённого регламента, поэтому ответ дан по регламенту.")
    return " ".join(dict.fromkeys(notes))


# Название подразделения в запросе при включённом фильтре только мешает: поиск по словам находит пункты, где это
# название упомянуто, и вытесняет пункт по сути вопроса («срок сметы в Дирекции ИБ» → не п. 11.1, а п. 2.1)
RE_DIVISION_WORDS = re.compile(
    r"(?<![а-яёa-z])(в\s+|для\s+|по\s+)?(подразделени\w*\s+)?(техническ\w*\s+дирекц\w*|тех\.?\s*дирекц\w*|"
    r"техдирекц\w*|дбрцт|дбр|дирекц\w*\s+(по\s+)?(иб|информационн\w*\s+безопасност\w*)|диб|уиб)(?![а-яёa-z])", re.I)


def _without_division(query: str) -> str:
    cleaned = RE_DIVISION_WORDS.sub(" ", query)
    cleaned = re.sub(r"\(\s*\)", " ", cleaned)
    cleaned = re.sub(r"\s+([?,.])", lambda m: m.group(1), re.sub(r"\s{2,}", " ", cleaned)).strip()
    return cleaned if len(cleaned.split()) >= 2 else query


def _search_raw(queries: list[str], state: State) -> list:
    k = settings.search_top_k
    if state.divisions or state.all_divisions:
        queries = _unique([_without_division(q) for q in queries])
    if len(state.divisions) == 1:
        return tools.search(queries, state.divisions[0], k, state.visitor)
    # Комплексный проект или «не знаю подразделение»: фрагменты добираются по каждому подразделению отдельно,
    # чтобы норма каждого гарантированно попала к модели
    targets = state.divisions if len(state.divisions) > 1 else (tools.rules().names if state.all_divisions else [])
    if targets:
        per_division = max(5, k // 2)
        found = []
        for division in targets:
            found.extend(tools.search(queries, division, per_division, state.visitor))
        return found
    return tools.search(queries, None, k, state.visitor)


def _leaked_terms(statements: list[Statement], question: str, fragments, rules) -> dict[int, str]:
    """{номер утверждения: замечание} для утверждений с допущениями из вопроса или числами не из цитат."""
    shown = "\n".join(i.text for i in fragments.by_alias.values())
    allowed: set[str] = set()
    for division in rules.divisions:
        for name in (division.name, division.short, *division.aliases):
            allowed.update(lemmas(name))
    for term in load_glossary().terms:
        allowed.update(lemmas(f"{term.abbr} {term.full} {' '.join(term.synonyms)}"))
    for item in fragments.by_alias.values():
        allowed.update(lemmas(f"{item.doc_title} {item.section_title} {item.parent_lead}"))
    problems: dict[int, str] = {}
    for number, statement in enumerate(statements, start=1):
        quotes = " ".join(s.quote for s in statement.sources)
        refs = " ".join(f"{s.clause_no} {'.'.join(s.clause_no.split('.')[:1])} {'.'.join(s.clause_no.split('.')[:2])}"
                        for s in statement.sources)
        words = foreign_terms(statement.text, question, quotes, shown, allowed)
        numbers = foreign_numbers(statement.text, f"{quotes} {refs}")
        if words or numbers:
            what = ", ".join([*(f"«{w}»" for w in words), *(f"«{n}»" for n in numbers)])
            problems[number] = (f"Утверждение {number} содержит слова или числа не из цитаты ({what}) — похоже на допущение "
                                "из вопроса. Не удаляй утверждение: перепиши его словами самого пункта, без этих слов.")
    return problems


SAFE_CAVEAT = "Если нужна информация сверх приведённых пунктов, нажмите «Спросить службу качества»."


def _verify_extra() -> dict | None:
    if not settings.verify_extra_body:
        return None
    try:
        import json

        return json.loads(settings.verify_extra_body)
    except ValueError:
        return None


# Оговорка — главный источник оставшихся выдумок: модель пишет «в регламенте этого нет», не заметив соседний пункт,
# и советует обратиться к несуществующим документам или людям. Такие предложения убираются кодом.
RE_CAVEAT_ABSENCE = re.compile(r"не\s+(указ|описыва|описан|прописан|содерж|определ|оговор|предусм|регламентир|"
                               r"установл|уточня|раскры|конкретизир|детализир|приводит|приведен|упомина|говорит|"
                               r"да[её]т\s+(ответ|информ|сведен)|освещ|рассматрива|затрагива)|"
                               r"нет\s+(указаний|информаци|сведений|данных|конкретн|описани|норм)|отсутству|"
                               r"(регламент\w*|пункт\w*)[^.]{0,40}(?<![а-яё])нет(?![а-яё])|"
                               r"(?<![а-яё])нет(?![а-яё])[^.]{0,40}(регламент|пункт)", re.I)
RE_CAVEAT_REFERRAL = re.compile(r"уточн|обрати|следует|рекоменду|советуем|у\s+руководител|в\s+соответствующ|"
                                r"в\s+друг\w+\s+(регламент|документ)|внутренн\w+\s+(регламент|документ|процедур)|"
                                r"друг\w+\s+(раздел|пункт|норм|положени|документ)|регулиру\w+\s+(друг|отдельн)|"
                                r"отдельн\w+\s+(документ|регламент|процедур|положени|приказ)", re.I)
# Сокращения, после которых точка не конец предложения: «(п. 8.4)», «т. д.», «см. п. 3»
RE_NOT_SENTENCE_END = re.compile(r"(?<![а-яёa-z])(пп|п|ст|см|т\.\s?д|т\.\s?п|т\.\s?е|т|др|прим|разд|гл|рис|табл)\.\s+", re.I)
RE_CAVEAT_KEEP = re.compile(r"служб\w*\s+качества|закон|предположени|в\s+вопросе|не\s+названо\s+обязательным|"
                            r"в\s+найденных\s+пунктах", re.I)
NEUTRAL_CAVEAT = "Если нужна информация сверх приведённых пунктов, нажмите «Спросить службу качества»."


def _clean_caveat(value) -> str:
    """Оговорка без служебных слов и без неподтверждаемых утверждений об отсутствии и непрошеных советов."""
    text = "" if value in (None, "null", "None") else str(value).strip()
    text = re.sub(r"\s*\(?\b[FfФ]\d+\b\)?", "", text)
    text = re.sub(r"(предоставленных|найденных|приведённых|приведенных|имеющихся|показанных)\s+фрагмент\w*",
                  "регламентах", text, flags=re.I)
    text = re.sub(r"фрагмент\w*", "регламентах", text, flags=re.I)
    text = re.sub(r"\s{2,}", " ", text).strip()
    if not text:
        return ""
    kept, removed = [], False
    protected = RE_NOT_SENTENCE_END.sub(lambda m: re.sub(r"\s+", "§", m.group(0).rstrip()) + "§", text)
    for sentence in (part.replace("§", " ") for part in re.split(r"(?<=[.!?…])\s+", protected)):
        risky = RE_CAVEAT_ABSENCE.search(sentence) or RE_CAVEAT_REFERRAL.search(sentence)
        if risky and not RE_CAVEAT_KEEP.search(sentence):
            removed = True
            continue
        kept.append(sentence)
    if removed and NEUTRAL_CAVEAT not in kept:
        kept.append(NEUTRAL_CAVEAT)
    return " ".join(kept).strip()


def _verify_meaning(question: str, statements: list[Statement], caveat: str, fragments, request_id: str,
                    trace: list[dict]) -> tuple[dict[int, str], bool]:
    """Проверка смысла моделью: {номер утверждения: замечание} для непрошедших и признак, что оговорка допустима."""
    blocks = []
    for number, statement in enumerate(statements, start=1):
        quotes = "\n".join(f"  — [{s.label}; подразделение: {s.division or 'общее'}] «{s.quote}»\n"
                           f"    Полный текст пункта: {s.text[:1200]}"
                           for s in statement.sources)
        blocks.append(f"Утверждение {number}: {statement.text}\nЦитаты:\n{quotes}")
    if caveat:
        blocks.append(f"Оговорка: {caveat}")
    try:
        out = llm.chat_json("проверка", prompts.VERIFY_SYSTEM,
                            prompts.VERIFY_USER.format(question=question, statements="\n\n".join(blocks),
                                                       glossary=tools.glossary_block(
                                                           [*list(fragments.by_alias.values())])),
                            request_id=request_id, max_tokens=900, extra=_verify_extra())
    except LLMError as error:
        log.warning("Проверка смысла не выполнена: %s", error)
        trace.append({"step": "проверка смысла", "detail": "не выполнена: модель недоступна; цитаты проверены кодом"})
        return {}, not caveat
    results = out.get("results")
    if not isinstance(results, list) or not results:
        trace.append({"step": "проверка смысла", "detail": "не выполнена: модель вернула пустой результат; цитаты проверены кодом"})
        return {}, not caveat
    failed: dict[int, str] = {}
    caveat_ok = True
    for entry in results:
        if not isinstance(entry, dict):
            continue
        ok = entry.get("ok")
        if ok is True or str(ok).strip().lower() in ("true", "да", "1", "yes"):
            continue
        if "оговор" in str(entry.get("n", "")).lower():
            caveat_ok = False
            trace.append({"step": "проверка оговорки", "detail": f"заменена: {entry.get('problem') or 'неподтверждённые сведения'}"})
            continue
        try:
            number = int(entry.get("n"))
        except (TypeError, ValueError):
            continue
        if 1 <= number <= len(statements):
            failed[number] = (f"Утверждение {number} («{statements[number - 1].text[:120]}») не следует из цитат: "
                              f"{entry.get('problem') or 'есть неподтверждённые факты'}")
    trace.append({"step": "проверка смысла",
                  "detail": "все утверждения следуют из цитат" if not failed else f"не прошли: {len(failed)}"})
    return failed, caveat_ok


def _clarify(state: State, text: str, options: list[str]) -> dict:
    state.clarify_count += 1
    state.awaiting_clarification = True
    state.clarifications.append({"q": text, "a": ""})
    state.options = list(options)
    return _result("clarify", text, options=options)


RE_LIST_DOCS = re.compile(r"как(ие|ой)\s+регламент\w*\s+(есть|существу|имеются|загружен|доступн|в\s+баз)|"
                          r"как(ие|ой)\s+(вообще\s+|у\s+(тебя|вас)\s+)?(есть\s+)?регламент\w*"
                          r"(\s+(вообще|у\s+(тебя|вас)|в\s+базе))*\s*(есть|существуют|имеются|загружены|доступны)?\s*\??\s*$|"
                          r"^\s*какие\s+(есть\s+)?регламенты\s*\??\s*$|список\s+регламент|какие\s+документы\s+(есть|загружен)|"
                          r"по\s+каким\s+регламентам", re.I)
RE_ASKS_OBLIGATION = re.compile(r"(обязательн|обязан)\w*[^.!?]*\?|(должн\w*|нужно|надо|требуется)\s+ли(?![а-яё])", re.I)
NOT_MANDATORY_NOTE = "В приведённых пунктах это не названо обязательным требованием."


def _documents_answer() -> dict:
    found = db.rows("SELECT d.title, d.division, COUNT(c.id) AS n FROM documents d LEFT JOIN chunks c ON c.doc_id = d.id"
                    " GROUP BY d.id ORDER BY d.division, d.title")
    lines = ["В базе помощника такие регламенты:"] + [f"— «{r['title']}» ({r['division']}, пунктов: {r['n']})" for r in found]
    lines.append("Задайте вопрос по любому из них — отвечу со ссылкой на пункт. Других регламентов в базе нет.")
    return _result("answer", "\n".join(lines))


def history_has_answer(history: str) -> bool:
    return "Помощник" in history


def _glossary_answer(message: str) -> dict | None:
    """Определение сокращения из глоссария заказчика, если вопрос — именно о расшифровке одного термина."""
    if not RE_DEFINITION.search(message) or len(message.split()) > 8:
        return None
    items = tools.glossary_items(message)
    if len(items) != 1:
        return None
    item = items[0]
    abbr, full = item.text.split(" — ", 1)
    statement = Statement(text=f"{abbr} — {full}.", division="",
                          sources=[Source(alias="F1", key=item.key, quote=item.text, division="", kind="glossary",
                                          text=item.text, label=item.label, doc_title=item.doc_title)])
    return _answer([statement], {"caveat": "", "see_also": []}, State())


DROPPED_NOTE = ("Часть ответа не удалось подтвердить цитатами из регламентов, и она не показана — ответ может быть "
                "неполным. При необходимости спросите службу качества.")


def _answer(statements: list[Statement], out: dict, state: State, dropped: bool = False,
            fragments=None) -> dict:
    caveat = _clean_caveat(out.get("caveat"))
    if fragments is not None:
        conflict = conflict_caveat(fragments, statements)
        if conflict and conflict not in caveat:
            caveat = f"{conflict} {caveat}".strip()
    expected = state.divisions if len(state.divisions) > 1 else (tools.rules().names if state.all_divisions else [])
    covered = {s.division for s in statements if s.division}
    missing = [d for d in expected if d not in covered]
    if missing and covered:
        names = ", ".join(missing)
        caveat = (f"{caveat} По подразделению «{names}» подходящий пункт не найден — задайте вопрос отдельно "
                  f"для этого подразделения или нажмите «Спросить службу качества».").strip() if len(missing) == 1 else \
                 (f"{caveat} По подразделениям {names} подходящие пункты не найдены — задайте вопрос отдельно "
                  f"для них или нажмите «Спросить службу качества».").strip()
    if dropped:
        caveat = f"{caveat} {DROPPED_NOTE}".strip()
    see_also = [str(s).strip() for s in (out.get("see_also") or []) if str(s).strip()][:4]
    if fragments is not None:  # «См. также» — только документы, которые действительно названы в пунктах
        source_lemmas = set(lemmas(" ".join(i.text for i in fragments.by_alias.values())))
        def named_in_sources(title: str) -> bool:
            words = [w for w in lemmas(title) if len(w) >= 5]
            return bool(words) and sum(w in source_lemmas for w in words) / len(words) >= 0.7
        see_also = [s for s in see_also if named_in_sources(s)]
    state.awaiting_clarification = False

    lines = []
    for statement in statements:
        labels = "; ".join(dict.fromkeys(s.label for s in statement.sources))
        lines.append(f"{statement.text} [{labels}]")
    if caveat:
        lines.append(f"Оговорка: {caveat}")
    if see_also:
        lines.append("См. также: " + "; ".join(see_also))

    return _result(
        "answer", "\n".join(lines), caveat=caveat, see_also=see_also,
        statements=[{
            "text": s.text, "division": s.division,
            "sources": [{"key": src.key, "kind": src.kind, "label": src.label, "doc_title": src.doc_title,
                         "clause_no": src.clause_no, "division": src.division, "quote": src.quote, "text": src.text}
                        for src in s.sources],
        } for s in statements],
    )


def _escalate(conversation_id: str, state: State, question: str, reason: str, email: str, trace: list[dict]) -> dict:
    context = "\n".join(f"Уточнение помощника: {c['q']}\nОтвет сотрудника: {c['a'] or '—'}" for c in state.clarifications)
    division = state.divisions[0] if len(state.divisions) == 1 else ""
    ticket = tools.create_ticket(conversation_id, question, context, reason, division, email, client=state.client)
    state.awaiting_clarification = False
    last_user = db.row("SELECT content FROM messages WHERE conversation_id = ? AND role = 'user' ORDER BY id DESC LIMIT 1",
                       (conversation_id,))
    state.escalated_message = _normalized((last_user or {}).get("content", ""))
    state.escalated_ticket = int(ticket["id"])
    trace.append({"step": "эскалация", "detail": f"обращение №{ticket['id']}: {reason}"})
    sent = str(ticket.get("delivery", "")) in ("smtp", "http")
    by_request = reason == "по запросу сотрудника"
    opening = ("Передаю ваш вопрос в службу качества, как вы просили." if by_request else
               "В регламентах я не нашёл однозначного ответа на этот вопрос, поэтому не буду гадать.")
    if sent:
        where = f" Я отправил его в службу качества ({ticket['quality_email']})."
        if email:
            where += f" Вы в копии письма ({email}). Ответ появится в этом чате и придёт вам на почту."
        else:
            where += (" Ответ появится в этом чате. Укажите свою почту вверху страницы — тогда ответ придёт и на неё, "
                      "а следующие письма я буду отправлять с вами в копии.")
    else:  # демо-стенд: письмо не уходит, честно говорим, где оно
        where = (" Обращение сохранено. На демо-стенде исходящая почта отключена, поэтому письмо службе качества "
                 "не отправлено, а показано на странице «Демо-почта». Ответ появится в этом чате — "
                 "даже если вы закроете страницу и вернётесь позже.")
    text = f"{opening}{where} Обращение №{ticket['id']}."
    if str(ticket.get("delivery", "")).startswith("limit"):
        log.warning("Письмо по обращению №%s не отправлено: %s", ticket["id"], ticket["delivery"])
        trace.append({"step": "эскалация", "detail": "письмо не отправлено: предел писем"})
        demo = " Его можно открыть на странице «Демо-почта»." if settings.demo_mail_enabled else ""
        text = (f"{opening} Обращение №{ticket['id']} сохранено, но письмо сейчас не отправлено: за последний час "
                f"с этого стенда ушло слишком много писем.{demo} Можно написать и напрямую: {ticket['quality_email']}.")
    if str(ticket.get("delivery", "")).startswith("error"):
        log.error("Письмо по обращению №%s не отправлено: %s", ticket["id"], ticket["delivery"])
        trace.append({"step": "эскалация", "detail": "письмо не отправлено"})
        text = (f"В регламентах я не нашёл однозначного ответа на этот вопрос, поэтому не буду гадать. "
                f"Обращение №{ticket['id']} сохранено, но письмо в службу качества отправить не удалось. "
                f"Напишите, пожалуйста, напрямую: {ticket['quality_email']}.")
    if ticket.get("duplicate"):
        text = (f"Этот вопрос уже передан в службу качества ({ticket['quality_email']}), обращение №{ticket['id']}. "
                "Как только придёт ответ, он появится в этом чате.")
    return _result("escalated", text, ticket=ticket)


# --------------------------------------------------------------------------- вспомогательное

def _step(text: str) -> dict:
    return {"type": "step", "text": text}


def _result(kind: str, text: str, **extra: Any) -> dict:
    result = {"type": "result", "kind": kind, "text": text, "statements": [], "caveat": "", "see_also": [],
              "options": [], "ticket": None}
    result.update(extra)
    return result


def _finish(result: dict, request_id: str, conversation_id: str, state: State, question: str,
            trace: list[dict], started: float, log_query: bool = True) -> dict:
    duration_ms = int((time.monotonic() - started) * 1000)
    usage = llm.usage_for(request_id)
    usage["duration_ms"] = duration_ms
    result.update({
        "conversation_id": conversation_id,
        "can_escalate": result["kind"] in ("answer", "clarify"),
        "usage": usage,
        "trace": trace,
    })
    memory.save(conversation_id, state)
    # В сообщении хранится весь результат: по нему интерфейс восстанавливает диалог после перезагрузки страницы
    payload = {k: v for k, v in result.items() if k != "type"}
    result["message_id"] = memory.add_message(conversation_id, "assistant", result["text"], result["kind"], payload)
    if log_query:
        cited = [src["key"] for s in result["statements"] for src in s["sources"]]
        db.execute(
            "INSERT INTO queries (request_id, conversation_id, question, standalone, outcome, division, cited, steps,"
            " duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (request_id, conversation_id, question, state.question, result["kind"], _division_text(state),
             db.dumps(cited), usage["llm_calls"], duration_ms, db.now()),
        )
    return result


def _normalized(text: str) -> str:
    return re.sub(r"[^\wа-яё]+", " ", (text or "").lower().replace("ё", "е")).strip()


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))


def _division_text(state: State) -> str:
    if state.divisions:
        return ", ".join(state.divisions)
    return "все подразделения" if state.all_divisions else ""


def _question_with_clarifications(question: str, state: State) -> str:
    answered = [c for c in state.clarifications if c.get("a")]
    if not answered:
        return question
    return question + "\nУточнения из диалога:\n" + "\n".join(f"— {c['q']} → {c['a']}" for c in answered)


def _division_rule(state: State, fragments: tools.Fragments, rules) -> str:
    if len(state.divisions) == 1:
        return prompts.DIVISION_RULE_KNOWN.format(divisions=state.divisions[0])
    if state.divisions or state.all_divisions:
        return prompts.DIVISION_RULE_MANY.format(divisions=", ".join(state.divisions or fragments.divisions(rules) or rules.names))
    options = [*(fragments.divisions(rules) or rules.names), DONT_KNOW]
    return prompts.DIVISION_RULE_UNKNOWN.format(options=", ".join(f"«{o}»" for o in options))


def _clarify_rule(state: State) -> str:
    left = settings.max_clarifications - state.clarify_count
    if left <= 0:
        return prompts.CLARIFY_RULE_EXHAUSTED
    return prompts.CLARIFY_RULE_ALLOWED.format(left=left)


def _resolve_divisions(raw: Any, rules) -> list[str]:
    """Приводит названия подразделений от модели к точным названиям из справочника."""
    if isinstance(raw, str):
        raw = [raw]
    found: list[str] = []
    for value in raw or []:
        text = str(value).strip().lower()
        if not text:
            continue
        for division in rules.divisions:
            if text in (division.name.lower(), division.short.lower()) or text in division.aliases:
                found.append(division.name)
                break
    return _unique(found)


def _divisions_in_text(text: str, rules) -> list[str]:
    """Подразделения, прямо названные в тексте сотрудника (по леммам: «в техдирекции», «для ДБРЦТ»)."""
    sequence = lemmas(text)
    found = []
    for division in rules.divisions:
        for variant in {division.name.lower(), division.short.lower(), *division.aliases}:
            phrase = lemmas(variant)
            size = len(phrase)
            if size and any(sequence[i:i + size] == phrase for i in range(len(sequence) - size + 1)):
                found.append(division.name)
                break
    return _unique(found)
