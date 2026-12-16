import json
import logging
from collections.abc import AsyncIterator

import httpx

from app.config import settings
from app.llm import calls_log
from app.llm.settings import get_effective_llm_settings, get_model

logger = logging.getLogger(__name__)


def gateway_model_id(model_id: str) -> str:
    """Канонический id модели для llm-шлюза: provider/model (как в реестре)."""
    model = get_model(model_id)
    if model is not None:
        return f"{model.provider}/{model.id}"
    return model_id


async def stream_chat(
    messages: list[dict],
    system: str,
    temperature: float = 0.8,
    source: str = "llm",
    model_override: str | None = None,
    effort_override: str | None = None,
) -> AsyncIterator[str]:
    """Стримит токены ответа LLM через единый llm-шлюз (OpenAI-совместимый SSE).

    Шлюз сам маршрутизирует provider/model: opencode/* → OpenCode server,
    zai/* и subq/* → API провайдеров (ключи у шлюза, не у проекта).

    messages: список {role, content} — история диалога (без system).
        content — строка или список content-parts для multimodal-запроса
        ({"type": "image_url", ...}, {"type": "text", ...}).
    system: system-prompt с CV-контекстом.
    temperature: 0.0-1.0. Чат — 0.8 (креативность), генерация CV — 0.3 (стабильность).
    source: эндпоинт-источник вызова — в журнал LLM-вызовов (виджет админки).
    model_override / effort_override: фиксированные модель и reasoning_effort
        для служебных вызовов (распознавание картинок) — независимо от
        переключателя в админке.

    Модель и reasoning_effort берутся из app_setting (переключатель в админе)
    при каждом вызове; если настроек нет — дефолтная модель реестра.
    Каждый факт обращения к API пишется в журнал (модель, effort, статус,
    длительность; тела запросов не пишутся).
    Поднимает исключение при ошибке API — вызывающий решает, как деградировать.
    """
    if model_override and effort_override:
        model, reasoning_effort = model_override, effort_override
    else:
        model, reasoning_effort = await get_effective_llm_settings()
        model = model_override or model
        reasoning_effort = effort_override or reasoning_effort

    gateway_url = settings.llm_gateway_url.strip().rstrip("/")
    if not gateway_url:
        raise RuntimeError("LLM_GATEWAY_URL не настроен: все LLM-вызовы идут через llm-шлюз")
    headers: dict[str, str] = {}
    if settings.llm_gateway_token:
        headers["Authorization"] = f"Bearer {settings.llm_gateway_token}"

    payload = {
        "model": gateway_model_id(model),
        "messages": [{"role": "system", "content": system}, *messages],
        "stream": True,
        "temperature": temperature,
        "reasoning_effort": reasoning_effort,
    }

    call_id = calls_log.log_start(source, model, reasoning_effort, temperature)
    ok = False
    try:
        async with httpx.AsyncClient(timeout=120) as client, client.stream(
            "POST",
            f"{gateway_url}/chat/completions",
            headers=headers,
            json=payload,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunk = json.loads(line[6:])
                    # Финальные чанки usage приходят с пустым choices (SubQ).
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0]["delta"].get("content")
                    if delta:
                        yield delta
        ok = True
    finally:
        calls_log.log_finish(call_id, ok=ok, error=None if ok else "stream failed")
