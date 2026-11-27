"""Прогон диалогов через работающий стенд по HTTP — для ручной и состязательной проверки.

Вход: JSON-файл со списком диалогов [{"id": "v01", "turns": ["вопрос", "ответ на уточнение", ...]}].
Выход: JSON с ответом агента на каждый ход (вид ответа, текст, утверждения с пунктами и цитатами, оговорка).

Запуск:  python -m eval.ask https://адрес-стенда вход.json выход.json
"""
from __future__ import annotations

import json
import sys
import time

import httpx


def ask(client: httpx.Client, base: str, message: str, conversation_id: str | None) -> dict:
    body = {"message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    last_error = ""
    for _ in range(4):  # связь может кратко пропадать — повторяем сам HTTP-запрос
        try:
            response = client.post(base.rstrip("/") + "/api/chat", json=body, timeout=180)
            lines = [line for line in response.text.splitlines() if line.strip()]
            return json.loads(lines[-1])
        except (httpx.HTTPError, json.JSONDecodeError, IndexError) as error:
            last_error = f"{type(error).__name__}: {error}"
            time.sleep(3)
    return {"kind": "transport_error", "text": last_error}


def compact(result: dict) -> dict:
    return {
        "kind": result.get("kind"),
        "text": result.get("text", ""),
        "caveat": result.get("caveat", ""),
        "see_also": result.get("see_also", []),
        "options": result.get("options", []),
        "ticket": (result.get("ticket") or {}).get("id"),
        "statements": [
            {"text": s.get("text"), "division": s.get("division"),
             "sources": [{"key": src.get("key"), "label": src.get("label"), "quote": src.get("quote")}
                         for src in s.get("sources", [])]}
            for s in result.get("statements", [])
        ],
        "trace": result.get("trace", []),
        "llm_calls": (result.get("usage") or {}).get("llm_calls"),
        "seconds": round(((result.get("usage") or {}).get("duration_ms") or 0) / 1000, 1),
    }


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 4:
        print(__doc__)
        return
    base, source, target = sys.argv[1:4]
    dialogs = json.load(open(source, encoding="utf-8"))
    out = []
    with httpx.Client() as client:
        for dialog in dialogs:
            conversation_id = None
            turns = []
            for message in dialog["turns"]:
                result = ask(client, base, message, conversation_id)
                conversation_id = result.get("conversation_id") or conversation_id
                turns.append({"user": message, "agent": compact(result)})
            out.append({"id": dialog.get("id"), "turns": turns})
            print(dialog.get("id"), "→", " / ".join(t["agent"]["kind"] or "?" for t in turns))
    json.dump(out, open(target, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
