import json
import logging
from collections.abc import AsyncIterator

import httpx

from app.config import settings
from app.llm import calls_log
from app.llm.settings import get_effective_llm_settings, get_model

logger = logging.getLogger(__name__)


def provider_conn(model_id: str) -> tuple[str, str]:
    """(base_url, api_key) провайдера модели для прямого вызова (без шлюза).

    zai (по умолчанию) и subq имеют разные эндпоинты и ключи;
    провайдер описан в реестре LLM_MODELS.
    """
    model = get_model(model_id)
    if model is not None and model.provider == "subq":
        return settings.subq_api_base, settings.subq_api_key
    return settings.zai_api_base, settings.zai_api_key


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
    """Стримит токены ответа LLM (OpenAI-совместимый SSE-протокол).

    Маршрут задаёт модель из реестра LLM_MODELS: opencode (бесплатная
    DeepSeek через llm-шлюз/OpenCode), zai или SubQ (напрямую или через шлюз).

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
    при каждом вызове; если настроек нет — env ZAI_MODEL + дефолт API.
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
    model_info = get_model(model)
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, *messages],
        "stream": True,
        "reasoning_effort": reasoning_effort,
    }
    # SubQ принимает temperature только = 1 (иначе 400 unsupported_value) —
    # для него параметр опускаем, сервер применит свой дефолт.
    if model_info is None or model_info.provider != "subq":
        payload["temperature"] = temperature

    # В Docker (прод) все модели идут через единый llm-шлюз: он сам маршрутизирует
    # opencode/* в OpenCode server, zai/* и subq/* — напрямую в их API.
    # Без LLM_GATEWAY_URL (локальный запуск) — прежнее прямое подключение zai/subq.
    gateway_url = settings.llm_gateway_url.strip().rstrip("/")
    if gateway_url:
        base_url = gateway_url
        headers: dict[str, str] = {}
        payload["model"] = gateway_model_id(model)
    else:
        if model_info is not None and model_info.provider == "opencode":
            raise RuntimeError(
                "LLM_GATEWAY_URL не настроен: модель opencode/... доступна только через llm-шлюз"
            )
        # Эндпоинт и ключ — по провайдеру итоговой модели (zai/subq).
        base_url, api_key = provider_conn(model)
        headers = {"Authorization": f"Bearer {api_key}"}

    call_id = calls_log.log_start(source, model, reasoning_effort, temperature)
    ok = False
    try:
        async with httpx.AsyncClient(timeout=120) as client, client.stream(
            "POST",
            f"{base_url}/chat/completions",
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
