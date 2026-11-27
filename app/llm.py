"""Вызов языковой модели через OpenAI-совместимый API.

Один и тот же код работает с облачным провайдером открытой модели и с локальным сервером
(vLLM, Ollama) — меняются только LLM_BASE_URL / LLM_MODEL в .env.
Каждый вызов пишется в журнал llm_calls: по нему считается стоимость запроса.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from . import db
from .config import settings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


_client: httpx.Client | None = None


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(timeout=settings.llm_timeout)
    return _client


def extract_json(text: str) -> dict[str, Any]:
    """Достаёт JSON-объект из ответа модели: терпит блоки рассуждений, ```json и текст вокруг."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.S)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text, strict=False)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise LLMError("Модель вернула не JSON") from None
        try:
            value = json.loads(text[start:end + 1], strict=False)
        except json.JSONDecodeError as error:
            raise LLMError(f"Модель вернула некорректный JSON: {error}") from None
    if not isinstance(value, dict):
        raise LLMError("Модель вернула JSON, но не объект")
    return value


def chat_json(step: str, system: str, user: str, request_id: str = "", max_tokens: int = 900,
              extra: dict | None = None) -> dict[str, Any]:
    """Один вызов модели с ответом в виде JSON-объекта.

    step — название шага агента для журнала («планирование», «ответ», «проверка», «почта»).
    При сетевой ошибке или невалидном JSON делается одна повторная попытка.
    """
    if not settings.llm_configured:
        raise LLMError("Языковая модель не настроена: задайте LLM_BASE_URL и LLM_MODEL в .env")

    body: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    if settings.llm_json_mode:
        body["response_format"] = {"type": "json_object"}
    if settings.llm_extra_body:
        try:
            body.update(json.loads(settings.llm_extra_body))
        except json.JSONDecodeError:
            log.warning("LLM_EXTRA_BODY — не JSON, параметр проигнорирован")
    if extra:  # параметры отдельного шага (например, более тщательная проверка) поверх общих
        body.update(extra)

    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"

    if settings.daily_token_limit:
        spent = db.row("SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS n FROM llm_calls"
                       " WHERE created_at >= ?", (db.now()[:10],)) or {"n": 0}
        if spent["n"] >= settings.daily_token_limit:
            raise LLMError("исчерпан суточный лимит токенов стенда")

    last_error: Exception | None = None
    for attempt in range(3):  # до двух повторов: связь с провайдером может кратко пропадать
        if attempt >= 1:  # ответ мог оборваться по лимиту — даём вдвое больше места
            body["max_tokens"] = max_tokens * 2
        started = time.monotonic()
        prompt_tokens = completion_tokens = 0
        ok = False
        try:
            response = _http().post(url, headers=headers, json=body)
            if response.status_code >= 400:
                log.warning("Провайдер модели ответил %s: %s", response.status_code, response.text[:300])
                raise LLMError(f"провайдер модели ответил с кодом {response.status_code}")
            payload = response.json()
            usage = payload.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            content = (payload.get("choices") or [{}])[0].get("message", {}).get("content") or ""
            result = extract_json(content)
            ok = True
            return result
        except httpx.HTTPError as error:
            last_error = LLMError(f"нет связи с провайдером модели ({type(error).__name__})")
            log.warning("Шаг «%s», попытка %d: %r", step, attempt + 1, error)
            continue
        except (LLMError, ValueError, AttributeError, TypeError, KeyError, IndexError) as error:
            last_error = error
            log.warning("Шаг «%s», попытка %d: %s", step, attempt + 1, error)
        finally:
            _log_call(request_id, step, prompt_tokens, completion_tokens, int((time.monotonic() - started) * 1000), ok)
    raise LLMError(str(last_error))


def _log_call(request_id: str, step: str, prompt_tokens: int, completion_tokens: int, duration_ms: int, ok: bool) -> None:
    try:
        db.execute(
            "INSERT INTO llm_calls (request_id, step, model, prompt_tokens, completion_tokens, duration_ms, ok, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (request_id, step, settings.llm_model, prompt_tokens, completion_tokens, duration_ms, int(ok), db.now()),
        )
    except Exception:  # журнал не должен ронять ответ пользователю
        log.exception("Не удалось записать вызов модели в журнал")


def cost_rub(prompt_tokens: int, completion_tokens: int) -> float:
    """Стоимость в рублях по ценам официального провайдера модели (за 1 млн токенов)."""
    amount = prompt_tokens / 1e6 * settings.price_in + completion_tokens / 1e6 * settings.price_out
    if settings.price_currency.upper() in {"USD", "$"}:
        amount *= settings.usd_rate
    return round(amount, 4)


def usage_for(request_id: str) -> dict[str, Any]:
    stats = db.row(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c,"
        " COALESCE(SUM(duration_ms),0) AS ms FROM llm_calls WHERE request_id = ?",
        (request_id,),
    ) or {"calls": 0, "p": 0, "c": 0, "ms": 0}
    return {
        "llm_calls": stats["calls"], "prompt_tokens": stats["p"], "completion_tokens": stats["c"],
        "llm_ms": stats["ms"], "cost_rub": cost_rub(stats["p"], stats["c"]),
    }
