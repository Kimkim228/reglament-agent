"""Прогон проверочного набора вопросов через агента.

Запуск из корня проекта:

    python -m eval.run_eval
    python -m eval.run_eval --only q03,q07
    python -m eval.run_eval --type no_division --limit 3
    python -m eval.run_eval --json eval/last_run.json

Интерфейс агента — docs/CONTRACTS.md, раздел «Агент»:
``run(conversation_id, message, user_email="")`` — генератор событий, последнее событие имеет
``"type": "result"`` и поля ``kind``, ``text``, ``statements[].sources[].key``, ``conversation_id``, ``usage``.

Скрипт — отчёт, а не «ворота»: код возврата всегда 0.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_QUESTIONS = Path(__file__).resolve().parent / "questions.yaml"

TYPES = ("direct", "no_division", "paraphrase", "not_in_regulations", "off_topic", "multi_turn")
FIRST_ACTIONS = ("answer", "clarify", "escalated", "refused")
AFTER_ACTIONS = ("answer", "escalated")
USAGE_FIELDS = ("llm_calls", "prompt_tokens", "completion_tokens", "cost_rub")

# Регламенты одного подразделения с разными кодами документов (нужно, если агент не вернул division источника)
DIVISION_BY_PREFIX = {"TD": "Техническая дирекция", "DBR": "ДБРЦТ", "IBP": "Дирекция ИБ", "IBJ": "Дирекция ИБ"}


# --------------------------------------------------------------------------------------------------------------
# Нормализация
# --------------------------------------------------------------------------------------------------------------

def norm_text(value: Any) -> str:
    """Нижний регистр, «ё»→«е», единые пробелы и дефисы — чтобы сравнение не зависело от типографики."""
    text = str(value or "").lower().replace("ё", "е")
    for ch in (" ", " ", " ", " "):
        text = text.replace(ch, " ")
    for ch in ("–", "—", "‑", "−"):
        text = text.replace(ch, "-")
    return " ".join(text.split())


def norm_key(key: Any) -> str:
    return str(key or "").strip().upper()


def base_key(key: Any) -> str:
    """Идентификатор пункта без суффикса части: 'TD:21.1#2' → 'TD:21.1'."""
    return norm_key(key).split("#", 1)[0]


def number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------------------------------------------
# Загрузка и проверка набора вопросов
# --------------------------------------------------------------------------------------------------------------

def load_questions(path: Path) -> tuple[list[dict], list[str]]:
    """Возвращает (вопросы, предупреждения). Бросает исключение, если файл не читается или это не список."""
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("ожидался YAML-список вопросов")

    items: list[dict] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(data, start=1):
        if not isinstance(raw, dict):
            warnings.append(f"элемент №{index} — не словарь, пропущен")
            continue
        item = dict(raw)
        item_id = str(item.get("id") or f"#{index}")
        item["id"] = item_id
        if item_id in seen:
            warnings.append(f"{item_id}: идентификатор повторяется")
        seen.add(item_id)
        if not str(item.get("question") or "").strip():
            warnings.append(f"{item_id}: пустой вопрос, пропущен")
            continue
        if item.get("type") not in TYPES:
            warnings.append(f"{item_id}: неизвестный type «{item.get('type')}»")
        if item.get("expect_action") not in FIRST_ACTIONS:
            warnings.append(f"{item_id}: expect_action должен быть одним из {', '.join(FIRST_ACTIONS)}")
        has_followup = bool(str(item.get("followup") or "").strip())
        if has_followup and item.get("expect_action_after_followup") not in AFTER_ACTIONS:
            warnings.append(f"{item_id}: при followup нужен expect_action_after_followup ({', '.join(AFTER_ACTIONS)})")
        if not has_followup and item.get("expect_action_after_followup"):
            warnings.append(f"{item_id}: expect_action_after_followup задан без followup")
        for field in ("expect_sources", "expect_contains"):
            value = item.get(field)
            if value is None:
                item[field] = []
            elif isinstance(value, str):
                item[field] = [value]
            else:
                item[field] = [str(v) for v in value]
        items.append(item)
    return items, warnings


def unknown_sources(items: list[dict]) -> list[str]:
    """Мягкая проверка: все ли ожидаемые пункты есть в базе (только чтение). При любой ошибке молчит."""
    try:
        from app.config import settings

        db_path = Path(settings.db_path).resolve()
        if not db_path.exists():
            return []
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        try:
            known = {norm_key(row[0]) for row in con.execute("SELECT id FROM chunks")}
        finally:
            con.close()
    except Exception:
        return []
    if not known:
        return []
    missing = []
    for item in items:
        for key in item.get("expect_sources") or []:
            if norm_key(key) not in known:
                missing.append(f"{item['id']}: пункта {key} нет в базе")
    return missing


# --------------------------------------------------------------------------------------------------------------
# Обращение к агенту
# --------------------------------------------------------------------------------------------------------------

def import_agent() -> tuple[Callable | None, str]:
    """Импортирует агента. Возвращает (run, текст_ошибки)."""
    try:
        from app.agent.loop import run  # type: ignore[import-not-found]
    except Exception as exc:  # модуль ещё не написан или падает при импорте
        tail = traceback.format_exc(limit=-3).strip()
        return None, f"{type(exc).__name__}: {exc}\n{tail}"
    if not callable(run):
        return None, "app.agent.loop.run не является вызываемым объектом"
    return run, ""


def ask(run: Callable, conversation_id: str | None, message: str, user_email: str) -> dict:
    """Один ход диалога: вычитывает генератор событий и возвращает последний результат с замерами."""
    started = time.perf_counter()
    result: dict | None = None
    steps = 0
    error = ""
    try:
        for event in run(conversation_id, message, user_email):
            if isinstance(event, dict) and event.get("type") == "result":
                result = event
            else:
                steps += 1
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=-4).strip()}"
    seconds = time.perf_counter() - started
    if result is None:
        if not error:
            error = "агент не вернул событие с type=result"
        result = {"type": "result", "kind": "error", "text": "", "statements": [], "usage": {},
                  "conversation_id": conversation_id}
    return {"message": message, "seconds": round(seconds, 3), "steps": steps, "error": error, "result": result}


def cited_sources(result: dict) -> list[tuple[str, str]]:
    """Источники итогового ответа: список (ключ, подразделение)."""
    cited: list[tuple[str, str]] = []
    for statement in result.get("statements") or []:
        if not isinstance(statement, dict):
            continue
        for source in statement.get("sources") or []:
            if not isinstance(source, dict):
                continue
            key = str(source.get("key") or "").strip()
            if not key:
                continue
            prefix = norm_key(key).split(":", 1)[0]
            division = str(source.get("division") or statement.get("division") or "").strip()
            cited.append((key, division or DIVISION_BY_PREFIX.get(prefix, prefix)))
    return cited


def answer_text(result: dict) -> str:
    parts = [str(result.get("text") or "")]
    for statement in result.get("statements") or []:
        if isinstance(statement, dict):
            parts.append(str(statement.get("text") or ""))
    return norm_text(" ".join(parts))


# --------------------------------------------------------------------------------------------------------------
# Проверки одного вопроса
# --------------------------------------------------------------------------------------------------------------

def evaluate(item: dict, turns: list[dict]) -> dict:
    """Сравнивает результат с ожиданиями. Возвращает {'checks': {...}, 'diffs': [...], 'passed': bool, ...}."""
    first = turns[0]["result"]
    final = turns[-1]["result"]
    checks: dict[str, bool] = {}
    diffs: list[str] = []

    first_kind = str(first.get("kind") or "")
    checks["action"] = first_kind == item.get("expect_action")
    if not checks["action"]:
        diffs.append(f"действие: ожидалось {item.get('expect_action')}, получено {first_kind or '—'}")

    if str(item.get("followup") or "").strip():
        expected_after = item.get("expect_action_after_followup")
        if len(turns) > 1:
            after_kind = str(final.get("kind") or "")
            checks["after_followup"] = after_kind == expected_after
            if not checks["after_followup"]:
                diffs.append(f"после уточнения: ожидалось {expected_after}, получено {after_kind or '—'}")
        else:
            checks["after_followup"] = False
            diffs.append("followup не отправлен (агент не задал уточняющий вопрос)")

    cited = cited_sources(final)
    expected_sources = item.get("expect_sources") or []
    if expected_sources:
        expected = {norm_key(k) for k in expected_sources} | {base_key(k) for k in expected_sources}
        hits = [(key, division) for key, division in cited if norm_key(key) in expected or base_key(key) in expected]
        checks["sources"] = bool(hits)
        if not hits:
            shown = ", ".join(dict.fromkeys(key for key, _ in cited)) or "нет"
            diffs.append(f"источники: ожидался один из [{', '.join(expected_sources)}], процитированы: {shown}")
        min_divisions = int(number(item.get("expect_min_divisions")))
        if min_divisions > 1:
            divisions = {division for _, division in hits}
            checks["divisions"] = len(divisions) >= min_divisions
            if not checks["divisions"]:
                diffs.append(f"подразделения в источниках: нужно не меньше {min_divisions}, есть {len(divisions)}")

    expected_contains = item.get("expect_contains") or []
    if expected_contains:
        haystack = answer_text(final)
        missing = [s for s in expected_contains if norm_text(s) not in haystack]
        checks["contains"] = not missing
        if missing:
            diffs.append("нет в тексте: " + ", ".join(f"«{s}»" for s in missing))

    errors = [turn["error"].splitlines()[0] for turn in turns if turn.get("error")]
    if errors:
        diffs.append("ошибка агента: " + "; ".join(errors))

    return {
        "checks": checks,
        "diffs": diffs,
        "passed": all(checks.values()),
        "first_kind": first_kind,
        "final_kind": str(final.get("kind") or ""),
        "cited": [key for key, _ in cited],
    }


def usage_of(turn: dict) -> dict[str, float]:
    usage = turn["result"].get("usage")
    usage = usage if isinstance(usage, dict) else {}
    return {field: number(usage.get(field)) for field in USAGE_FIELDS}


def run_item(run: Callable, item: dict, user_email: str) -> dict:
    turns = [ask(run, None, str(item["question"]), user_email)]
    followup = str(item.get("followup") or "").strip()
    first = turns[0]["result"]
    if followup and first.get("kind") == "clarify":
        turns.append(ask(run, first.get("conversation_id"), followup, user_email))
    record = {
        "id": item["id"],
        "type": item.get("type") or "",
        "question": item["question"],
        "followup": followup,
        "expected": {key: item[key] for key in ("expect_action", "expect_action_after_followup", "expect_sources",
                                                 "expect_min_divisions", "expect_contains") if item.get(key)},
        "turns": turns,
    }
    record.update(evaluate(item, turns))
    return record


# --------------------------------------------------------------------------------------------------------------
# Вывод
# --------------------------------------------------------------------------------------------------------------

def item_line(record: dict) -> str:
    totals = {field: sum(usage_of(turn)[field] for turn in record["turns"]) for field in USAGE_FIELDS}
    seconds = sum(turn["seconds"] for turn in record["turns"])
    status = "PASS" if record["passed"] else "FAIL"
    detail = "ок" if record["passed"] and not record["diffs"] else "; ".join(record["diffs"])
    metrics = (f"LLM {totals['llm_calls']:.0f}, ток. {totals['prompt_tokens']:.0f}+{totals['completion_tokens']:.0f}, "
               f"{seconds:.1f} с")
    return f"{record['id']:<5} {record['type']:<19} {status}  {detail}  [{metrics}]"


def ratio(values: list[bool]) -> str:
    if not values:
        return "—"
    good = sum(1 for value in values if value)
    return f"{good}/{len(values)} ({round(100 * good / len(values))}%)"


def summarize(records: list[dict]) -> dict:
    turns = [turn for record in records for turn in record["turns"]]
    requests = len(turns)

    def average(values: list[float]) -> float:
        return sum(values) / requests if requests else 0.0

    action = [record["checks"][name] for record in records for name in ("action", "after_followup")
              if name in record["checks"]]
    sources = [record["checks"]["sources"] for record in records if "sources" in record["checks"]]
    contains = [record["checks"]["contains"] for record in records if "contains" in record["checks"]]
    usages = [usage_of(turn) for turn in turns]
    return {
        "questions": len(records),
        "requests": requests,
        "passed": sum(1 for record in records if record["passed"]),
        "action": ratio(action),
        "action_accuracy": (sum(action) / len(action)) if action else None,
        "sources": ratio(sources),
        "source_hit_rate": (sum(sources) / len(sources)) if sources else None,
        "contains": ratio(contains),
        "avg_llm_calls": round(average([u["llm_calls"] for u in usages]), 2),
        "avg_prompt_tokens": round(average([u["prompt_tokens"] for u in usages])),
        "avg_completion_tokens": round(average([u["completion_tokens"] for u in usages])),
        "avg_cost_rub": round(average([u["cost_rub"] for u in usages]), 4),
        "avg_seconds": round(average([turn["seconds"] for turn in turns]), 2),
    }


def print_summary(records: list[dict]) -> dict:
    columns = [("тип", 19), ("вопр.", 6), ("PASS", 6), ("действие", 13), ("источник", 13), ("текст", 13),
               ("LLM", 6), ("prompt", 8), ("compl.", 8), ("руб.", 8), ("сек", 6)]
    header = " ".join(f"{title:<{width}}" if i == 0 else f"{title:>{width}}" for i, (title, width) in enumerate(columns))
    rule = "-" * len(header)

    def row(title: str, s: dict) -> str:
        cells = [title, s["questions"], s["passed"], s["action"], s["sources"], s["contains"],
                 f"{s['avg_llm_calls']:.2f}", s["avg_prompt_tokens"], s["avg_completion_tokens"],
                 f"{s['avg_cost_rub']:.4f}", f"{s['avg_seconds']:.2f}"]
        return " ".join(f"{str(cell):<{width}}" if i == 0 else f"{str(cell):>{width}}"
                        for i, (cell, (_, width)) in enumerate(zip(cells, columns)))

    summary: dict[str, dict] = {}
    print()
    print("Итоги по типам вопросов")
    print(header)
    print(rule)
    types = [t for t in TYPES if any(r["type"] == t for r in records)]
    types += sorted({r["type"] for r in records} - set(TYPES))
    for type_name in types:
        summary[type_name] = summarize([r for r in records if r["type"] == type_name])
        print(row(type_name or "(без типа)", summary[type_name]))
    summary["all"] = summarize(records)
    print(rule)
    print(row("всего", summary["all"]))
    print()
    print("действие — доля верных видов ответа (первый ход и ход после уточнения); источник — доля вопросов,")
    print("где процитирован хотя бы один ожидаемый пункт; текст — доля вопросов со всеми ожидаемыми подстроками.")
    print("LLM, prompt, compl., руб., сек — средние на одно обращение к агенту (у вопроса с followup их два).")
    return summary


# --------------------------------------------------------------------------------------------------------------
# Точка входа
# --------------------------------------------------------------------------------------------------------------

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m eval.run_eval",
                                     description="Прогон проверочного набора вопросов через агента по регламентам.")
    parser.add_argument("--only", default="", help="идентификаторы через запятую, например q03,q07")
    parser.add_argument("--type", default="", help=f"тип вопросов (можно несколько через запятую): {', '.join(TYPES)}")
    parser.add_argument("--limit", type=int, default=0, help="взять первые N вопросов после фильтров")
    parser.add_argument("--json", default="", metavar="ПУТЬ", help="сохранить сырые результаты, например eval/last_run.json")
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS), metavar="ПУТЬ", help="файл с вопросами")
    parser.add_argument("--email", default="", help="user_email, передаваемый агенту (по умолчанию пусто)")
    parser.add_argument("--real-mail", action="store_true",
                        help="не включать демо-режим почты: эскалации уйдут в службу качества по-настоящему")
    return parser.parse_args(argv)


def select(items: list[dict], args: argparse.Namespace) -> list[dict]:
    only = [part.strip().lower() for part in args.only.split(",") if part.strip()]
    types = [part.strip().lower() for part in args.type.split(",") if part.strip()]
    selected = items
    if only:
        selected = [item for item in selected if item["id"].lower() in only]
        for missing in [name for name in only if name not in {item["id"].lower() for item in items}]:
            print(f"Предупреждение: вопроса {missing} нет в наборе")
    if types:
        selected = [item for item in selected if str(item.get("type") or "").lower() in types]
    if args.limit and args.limit > 0:
        selected = selected[: args.limit]
    return selected


def dump_json(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"Сырые результаты сохранены: {path}")
    except Exception as exc:
        print(f"Не удалось сохранить {path}: {type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = parse_args(argv)

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    # Проверочный прогон не должен рассылать настоящие письма: включаем демо-режим до импорта настроек.
    if not args.real_mail:
        os.environ["MAIL_MODE"] = "demo"

    questions_path = Path(args.questions)
    try:
        items, warnings = load_questions(questions_path)
    except Exception as exc:
        print(f"Не удалось загрузить вопросы из {questions_path}: {type(exc).__name__}: {exc}")
        return 0
    for warning in warnings:
        print(f"Предупреждение: {warning}")
    for warning in unknown_sources(items):
        print(f"Предупреждение: {warning}")

    selected = select(items, args)
    print(f"Вопросов в наборе: {len(items)}, к прогону: {len(selected)} ({questions_path})")
    if not selected:
        print("Нечего запускать: фильтры не оставили ни одного вопроса.")
        return 0

    run, import_error = import_agent()
    if run is None:
        print()
        print("ПРОГОН НЕ ВЫПОЛНЕН: не удалось импортировать агента (from app.agent.loop import run).")
        print("Модуль app/agent/loop.py ещё не готов или падает при импорте — см. docs/CONTRACTS.md, раздел «Агент».")
        print("Причина:")
        for line in import_error.splitlines():
            print(f"  {line}")
        return 0

    mail_note = "реальная отправка (--real-mail)" if args.real_mail else "демо-режим, письма не отправляются"
    print(f"Почта при эскалациях: {mail_note}. Диалоги и обращения прогона записываются в рабочую базу.")
    print()

    started_at = datetime.now().isoformat(timespec="seconds")
    records: list[dict] = []
    interrupted = False
    for item in selected:
        try:
            record = run_item(run, item, args.email)
        except KeyboardInterrupt:
            interrupted = True
            print("Прервано пользователем — итоги по уже пройденным вопросам ниже.")
            break
        records.append(record)
        print(item_line(record), flush=True)

    summary = print_summary(records) if records else {}
    if args.json:
        dump_json(Path(args.json), {
            "started_at": started_at,
            "finished_at": datetime.now().isoformat(timespec="seconds"),
            "questions_file": str(questions_path),
            "filters": {"only": args.only, "type": args.type, "limit": args.limit},
            "interrupted": interrupted,
            "summary": summary,
            "items": records,
        })
    return 0


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        pass  # argparse (--help или неверный аргумент) уже всё напечатал
    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
    except Exception:
        print("Непредвиденная ошибка прогона:")
        traceback.print_exc()
    sys.exit(0)
