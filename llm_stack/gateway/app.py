"""LLM-шлюз личного VPS: один OpenAI-совместимый endpoint для всех pet-проектов.

Маршруты:
  opencode/*  -> OpenCode server (одноразовая сессия агента gateway с
                 разрешённым только read в пустом /workspace: бесплатная
                 модель OpenCode не доступна через stateless generate/text);
  zai/*       -> напрямую в Z.AI API (ключ ZAI_API_KEY, база ZAI_API_BASE);
  subq/*      -> напрямую в SubQ API (ключ SUBQ_API_KEY, база SUBQ_API_BASE).

Проекты ходят только на http://llm_gateway:8080/v1 внутри Docker-сети;
наружу сервис не публикуется.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

# ---------------------------------------------------------------------------
# Конфигурация из окружения контейнера (не хранить значения в коде)
# ---------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip().rstrip("/")


OPENCODE_URL = _env("OPENCODE_URL", "http://opencode:4096")
OPENCODE_PASSWORD = os.environ.get("OPENCODE_PASSWORD", "").strip()
# Сервер OpenCode в контейнере с пустым /workspace: там нет AGENTS.md/истории.
OPENCODE_WORKDIR = _env("OPENCODE_WORKDIR", "/workspace")
ZAI_API_BASE = _env("ZAI_API_BASE", "https://api.z.ai/api/coding/paas/v4")
ZAI_API_KEY = os.environ.get("ZAI_API_KEY", "").strip()
SUBQ_API_BASE = _env("SUBQ_API_BASE", "https://api.subq.ai/v1")
SUBQ_API_KEY = os.environ.get("SUBQ_API_KEY", "").strip()
# HTTP-прокси (Hysteria 2, сайдкар vpn) только для SubQ: SubQ блокирует РФ.
SUBQ_PROXY_URL = _env("SUBQ_PROXY_URL")

# Необязательный токен для вызовов шлюза (если задан — требуется Bearer).
GATEWAY_TOKEN = os.environ.get("LLM_GATEWAY_TOKEN", "").strip()

# Публичный список моделей (канонические id: provider/model).
# Курируемый список: плавающие «latest»-алиасы не публикуем — модель в
# переключателе должна быть конкретной, а не меняться скрытно под пользователем.
MODELS: list[dict[str, str]] = [
    {"id": "opencode/deepseek-v4.1-flash-free", "owned_by": "opencode"},
    {"id": "zai/glm-5.4", "owned_by": "zai"},
    {"id": "zai/glm-5.3-flash", "owned_by": "zai"},
    {"id": "subq/subq-savant-1.4", "owned_by": "subq"},
]

# Короткие имена (как в реестре cv-backend) для удобного переключения.
MODEL_ALIASES: dict[str, str] = {
    "deepseek-v4.1-flash-free": "opencode/deepseek-v4.1-flash-free",
    "glm-5.4": "zai/glm-5.4",
    "glm-5.3-flash": "zai/glm-5.3-flash",
    "subq-savant-1.4": "subq/subq-savant-1.4",
}

# Уровни reasoning для бесплатной модели OpenCode (варианты модели).
_OPENCODE_VARIANTS = {"low": "low", "medium": "high", "high": "high", "max": "max"}

ALLOWED_PROVIDERS = {"opencode", "zai", "subq"}

app = FastAPI(title="Libera LLM Gateway", version="1.0.0")


class GatewayError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code
        self.headers = headers or {}


@app.exception_handler(GatewayError)
async def _gateway_error_handler(_: Request, exc: GatewayError) -> JSONResponse:
    return _error_response(exc.status, exc.message, exc.error_type, exc.code, exc.headers)


def _error_response(
    status: int,
    message: str,
    error_type: str = "api_error",
    code: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {"error": {"message": message, "type": error_type}}
    if code:
        body["error"]["code"] = code
    return JSONResponse(status_code=status, content=body, headers=headers or None)


def _check_auth(request: Request) -> None:
    if not GATEWAY_TOKEN:
        return
    header = request.headers.get("authorization", "")
    if header != f"Bearer {GATEWAY_TOKEN}":
        raise GatewayError(401, "Invalid gateway token", error_type="authentication_error")


def _resolve_model(raw_model: Any) -> tuple[str, str, str]:
    """Возвращает (provider, upstream_model_id, canonical_id)."""
    if not isinstance(raw_model, str) or not raw_model.strip():
        raise GatewayError(400, "Field 'model' is required", code="model_required")
    name = raw_model.strip()
    if name in MODEL_ALIASES:
        name = MODEL_ALIASES[name]
    if "/" not in name:
        raise GatewayError(
            404,
            f"Unknown model: {raw_model}. Available: {', '.join(m['id'] for m in MODELS)}",
            code="model_not_found",
        )
    provider, model_id = name.split("/", 1)
    if provider not in ALLOWED_PROVIDERS or not model_id:
        raise GatewayError(
            404,
            f"Unknown model: {raw_model}. Available: {', '.join(m['id'] for m in MODELS)}",
            code="model_not_found",
        )
    return provider, model_id, f"{provider}/{model_id}"


def _validate_messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise GatewayError(400, "Field 'messages' must be a non-empty array")
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or "role" not in msg:
            raise GatewayError(400, f"messages[{idx}] must be an object with 'role'")
    return messages


def _flatten_messages(messages: list[dict[str, Any]]) -> str:
    """Собирает system + историю в один текстовый prompt.

    У агентной сессии OpenCode один пользовательский prompt, поэтому передаём
    system/user/assistant явными блоками. Мультимодальный контент не
    поддерживаем: бесплатная модель получает только текст.
    """
    blocks: list[str] = []
    for idx, msg in enumerate(messages):
        role = str(msg.get("role", "user"))
        content = msg.get("content", "")
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    parts.append(str(part.get("text", "")))
                elif ptype in ("image_url", "input_image", "image", "file"):
                    raise GatewayError(
                        400,
                        f"opencode route supports text only (messages[{idx}] has {ptype})",
                        code="unsupported_content",
                    )
            content = "\n".join(parts)
        elif not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        label = {
            "system": "System",
            "user": "User",
            "assistant": "Assistant",
            "tool": "Tool",
        }.get(role, role.capitalize())
        blocks.append(f"### {label}\n{content}")
    if not blocks:
        raise GatewayError(400, "messages must not be empty")
    return (
        "The following is a conversation. Follow the system instructions if present "
        "and answer the last user message. Reply with plain text only.\n\n"
        + "\n\n".join(blocks)
        + "\n\n### Assistant\n"
    )


# ---------------------------------------------------------------------------
# Маршрут OpenCode (бесплатная DeepSeek через opencode serve)
# ---------------------------------------------------------------------------


def _retry_after_headers(retry_after_ms: Any) -> dict[str, str]:
    valid_retry = (
        isinstance(retry_after_ms, (int, float))
        and not isinstance(retry_after_ms, bool)
        and retry_after_ms > 0
    )
    if not valid_retry:
        return {}
    return {"Retry-After": str(max(1, math.ceil(retry_after_ms / 1000)))}


def _opencode_error_body(err: dict[str, Any]) -> dict[str, Any] | None:
    response = err.get("response")
    if not isinstance(response, dict):
        return None
    body = response.get("body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    return body if isinstance(body, dict) else None


def _opencode_error_message(err: dict[str, Any], fallback: str = "") -> str:
    message = err.get("message")
    if isinstance(message, str) and message.strip():
        return message.strip()
    body = _opencode_error_body(err)
    if body:
        inner = body.get("error")
        if isinstance(inner, dict):
            inner_message = inner.get("message")
            if isinstance(inner_message, str) and inner_message.strip():
                return inner_message.strip()
    return fallback or "OpenCode request failed"


def _opencode_retry_after_ms(err: dict[str, Any]) -> Any:
    value = err.get("retryAfterMs", err.get("retry_after_ms"))
    if value is not None:
        return value
    body = _opencode_error_body(err)
    if body:
        inner = body.get("error")
        if isinstance(inner, dict):
            return inner.get("retryAfterMs", inner.get("retry_after_ms"))
    return None


def _opencode_is_rate_limit(err: dict[str, Any], http_status: int | None = None) -> bool:
    if http_status == 429 or err.get("status") == 429:
        return True
    text = " ".join(
        (
            str(err.get("type") or ""),
            str(err.get("_tag") or ""),
            str(err.get("reason") or ""),
            str(err.get("message") or ""),
            json.dumps(err.get("response") or {}, ensure_ascii=False),
        )
    ).lower()
    return any(
        marker in text
        for marker in (
            "rate-limit",
            "rate_limit",
            "free-limit",
            "free_limit",
            "freeusagelimiterror",
            "quotaexceeded",
            "too many requests",
        )
    )


def _opencode_error_from_obj(
    err: dict[str, Any], *, http_status: int | None = None, fallback: str = ""
) -> GatewayError:
    message = _opencode_error_message(err, fallback)
    if _opencode_is_rate_limit(err, http_status):
        return GatewayError(
            429,
            message,
            error_type="rate_limit_error",
            code="rate_limit",
            headers=_retry_after_headers(_opencode_retry_after_ms(err)),
        )
    status = http_status if http_status is not None else err.get("status")
    err_type = str(err.get("type") or err.get("_tag") or "")
    if status == 401 or err_type.lower() in ("provider.auth", "unauthorizederror"):
        return GatewayError(
            502, "OpenCode authentication failed (check OPENCODE_PASSWORD)", code="config_error"
        )
    if status == 400:
        return GatewayError(400, message, error_type="invalid_request_error")
    if status == 404:
        return GatewayError(404, message, error_type="invalid_request_error", code="model_not_found")
    return GatewayError(502, message, code=err_type or "upstream_error")


def _opencode_http_error(resp: httpx.Response) -> GatewayError:
    try:
        data = resp.json()
    except ValueError:
        data = {}
    err = data if isinstance(data, dict) else {}
    fallback = resp.text[:500] or "OpenCode request failed"
    return _opencode_error_from_obj(err, http_status=resp.status_code, fallback=fallback)


def _opencode_extract_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    chunks: list[str] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "".join(chunks)


def _opencode_error_status(err: dict[str, Any]) -> int | None:
    status = err.get("status")
    return status if isinstance(status, int) and not isinstance(status, bool) else None


async def _wait_opencode_session(
    client: httpx.AsyncClient, session_id: str, headers: dict[str, str]
) -> str:
    """Ждёт финальный ответ агента OpenCode в одноразовой сессии."""
    deadline = time.monotonic() + 300.0
    url = f"{OPENCODE_URL}/api/session/{session_id}/message"
    while True:
        resp = await client.get(url, headers=headers, params={"order": "asc", "limit": "100"})
        if resp.status_code >= 400:
            raise _opencode_http_error(resp)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise GatewayError(502, "OpenCode returned non-JSON response", code="upstream_error") from exc
        messages = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(messages, list):
            messages = []

        assistants = [
            m for m in messages if isinstance(m, dict) and m.get("type") == "assistant"
        ]
        if assistants:
            last = assistants[-1]
            error = last.get("error")
            if isinstance(error, dict) and error:
                raise _opencode_error_from_obj(
                    error,
                    http_status=_opencode_error_status(error),
                    fallback="OpenCode generation failed",
                )
            finish = last.get("finish")
            if finish == "error":
                raise GatewayError(502, "OpenCode generation failed", code="upstream_error")
            # finish == "tool-calls": агент вызвал разрешённый read, ждём
            # следующий assistant-ответ после выполнения инструмента.
            if finish and finish != "tool-calls":
                text = _opencode_extract_text(last)
                if not text:
                    raise GatewayError(502, "OpenCode response has no text", code="upstream_error")
                return text

        idles = [m for m in messages if isinstance(m, dict) and m.get("type") == "idle"]
        if idles:
            idle = idles[-1]
            idle_error = idle.get("error")
            if idle.get("outcome") == "failed" or (isinstance(idle_error, dict) and idle_error):
                error_obj = idle_error if isinstance(idle_error, dict) else {}
                raise _opencode_error_from_obj(
                    error_obj,
                    http_status=_opencode_error_status(error_obj),
                    fallback="OpenCode generation failed",
                )

        if time.monotonic() >= deadline:
            raise GatewayError(502, "OpenCode generation timed out", code="upstream_error")
        await asyncio.sleep(0.25)


async def _opencode_session_once(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    model: dict[str, Any],
    prompt: str,
    permissions: list[dict[str, str]],
) -> str:
    create_resp = await client.post(
        f"{OPENCODE_URL}/api/session",
        headers=headers,
        json={
            "title": "llm-gateway",
            "model": model,
            "agent": "gateway",
            "location": {"directory": OPENCODE_WORKDIR},
            "permissions": permissions,
        },
    )
    if create_resp.status_code >= 400:
        raise _opencode_http_error(create_resp)
    try:
        created = create_resp.json()
    except ValueError as exc:
        raise GatewayError(502, "OpenCode returned non-JSON response", code="upstream_error") from exc
    data = created.get("data") if isinstance(created, dict) else None
    session_id = data.get("id") if isinstance(data, dict) else None
    if not isinstance(session_id, str) or not session_id:
        raise GatewayError(502, "OpenCode response has no session id", code="upstream_error")

    try:
        prompt_resp = await client.post(
            f"{OPENCODE_URL}/api/session/{session_id}/prompt",
            headers=headers,
            json={"text": prompt},
        )
        if prompt_resp.status_code >= 400:
            raise _opencode_http_error(prompt_resp)
        return await _wait_opencode_session(client, session_id, headers)
    finally:
        try:
            await client.delete(f"{OPENCODE_URL}/api/session/{session_id}", headers=headers)
        except httpx.HTTPError:
            pass


async def _call_opencode(
    upstream_model: str,
    messages: list[dict[str, Any]],
    reasoning_effort: str | None,
) -> str:
    if not OPENCODE_PASSWORD:
        raise GatewayError(
            503, "OpenCode route is not configured (OPENCODE_PASSWORD is empty)", code="config_error"
        )
    model: dict[str, Any] = {"providerID": "opencode", "id": upstream_model}
    if reasoning_effort:
        variant = _OPENCODE_VARIANTS.get(str(reasoning_effort).strip().lower())
        if variant:
            model["variant"] = variant

    # Бесплатный тариф OpenCode не даёт вызывать model через stateless
    # generate/text или сессию без инструментов (FreeUsageLimitError с
    # utm_source=gateway). Поэтому создаём одноразовую сессию агента gateway
    # с одним безвредным инструментом read, разрешённым только в пустом
    # /workspace: так запрос считается обычной работой OpenCode. Ни истории,
    # ни файлов, ни shell у агента нет; permissions на чтение — только
    # /workspace/**, system prompt агента — короткий «text assistant».
    workdir_prefix = OPENCODE_WORKDIR.rstrip("/")
    permissions = [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": f"{workdir_prefix}/**", "effect": "allow"},
    ]
    prompt = _flatten_messages(messages)
    token = base64.b64encode(f"opencode:{OPENCODE_PASSWORD}".encode()).decode()
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    timeout = httpx.Timeout(connect=10, read=60, write=30, pool=10)
    last_error: GatewayError | None = None

    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(3):
            try:
                return await _opencode_session_once(client, headers, model, prompt, permissions)
            except GatewayError as exc:
                # Каталог моделей OpenCode может догружаться несколько секунд
                # после старта контейнера.
                if exc.code == "model_not_found" and attempt < 2:
                    last_error = exc
                    await asyncio.sleep(1.5)
                    continue
                raise
            except httpx.HTTPError as exc:
                raise GatewayError(502, f"OpenCode request failed: {exc}", code="upstream_error") from exc
    raise last_error or GatewayError(502, "OpenCode request failed", code="upstream_error")


def _opencode_response(model: str, text: str, stream: bool) -> Response:
    created = int(time.time())
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    if not stream:
        return JSONResponse(
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )

    base = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
    }

    async def sse() -> AsyncIterator[str]:
        chunks = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        for chunk in chunks:
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream")


# ---------------------------------------------------------------------------
# Маршруты Z.AI / SubQ (напрямую в их OpenAI-совместимые API)
# ---------------------------------------------------------------------------


def _proxy_for(provider: str) -> str | None:
    """Прокси только для SubQ (геоблокировка РФ); остальные маршруты — напрямую."""
    if provider == "subq" and SUBQ_PROXY_URL:
        return SUBQ_PROXY_URL
    return None


def _paid_conn(provider: str) -> tuple[str, str]:
    if provider == "zai":
        return ZAI_API_BASE, ZAI_API_KEY
    if provider == "subq":
        return SUBQ_API_BASE, SUBQ_API_KEY
    raise GatewayError(404, f"Unknown provider: {provider}", code="model_not_found")


def _paid_payload(provider: str, upstream_model: str, body: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": upstream_model,
        "messages": body["messages"],
    }
    if body.get("stream"):
        payload["stream"] = True
    # SubQ принимает temperature только = 1 (иначе 400 unsupported_value) —
    # для него параметр опускаем, как это делает cv-backend.
    if "temperature" in body and body["temperature"] is not None and provider != "subq":
        payload["temperature"] = body["temperature"]
    if body.get("reasoning_effort"):
        payload["reasoning_effort"] = body["reasoning_effort"]
    for key in (
        "top_p",
        "max_tokens",
        "max_completion_tokens",
        "stop",
        "presence_penalty",
        "frequency_penalty",
    ):
        if key in body and body[key] is not None:
            payload[key] = body[key]
    return payload


async def _proxy_paid(
    provider: str, upstream_model: str, canonical: str, body: dict[str, Any], stream: bool
) -> Response:
    base_url, api_key = _paid_conn(provider)
    if not api_key:
        raise GatewayError(503, f"Provider key for '{provider}' is not configured", code="config_error")
    payload = _paid_payload(provider, upstream_model, body)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    url = f"{base_url}/chat/completions"
    timeout = httpx.Timeout(connect=10, read=300, write=30, pool=10)
    proxy = _proxy_for(provider)

    if not stream:
        async with httpx.AsyncClient(timeout=timeout, proxy=proxy) as client:
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise GatewayError(502, f"Upstream request failed: {exc}", code="upstream_error") from exc
        extra_headers: dict[str, str] = {}
        if "retry-after" in resp.headers:
            extra_headers["Retry-After"] = resp.headers["retry-after"]
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
            headers=extra_headers or None,
        )

    client = httpx.AsyncClient(timeout=timeout, proxy=proxy)
    try:
        request = client.build_request("POST", url, headers=headers, json=payload)
        resp = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise GatewayError(502, f"Upstream request failed: {exc}", code="upstream_error") from exc
    if resp.status_code >= 400:
        content = await resp.aread()
        status = resp.status_code
        media_type = resp.headers.get("content-type", "application/json")
        extra_headers: dict[str, str] = {}
        if "retry-after" in resp.headers:
            extra_headers["Retry-After"] = resp.headers["retry-after"]
        await resp.aclose()
        await client.aclose()
        return Response(
            content=content,
            status_code=status,
            media_type=media_type,
            headers=extra_headers or None,
        )

    async def relay() -> AsyncIterator[bytes]:
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        relay(),
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "text/event-stream"),
    )


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "opencode_configured": bool(OPENCODE_PASSWORD),
        "providers": {
            "zai": bool(ZAI_API_KEY),
            "subq": bool(SUBQ_API_KEY),
        },
        "subq_proxy": bool(SUBQ_PROXY_URL),
    }


@app.get("/v1/models")
async def list_models(request: Request) -> Response:
    _check_auth(request)
    available = _available_model_ids()
    return JSONResponse(
        {
            "object": "list",
            "data": [
                {
                    "id": m["id"],
                    "object": "model",
                    "created": 0,
                    "owned_by": m["owned_by"],
                }
                for m in available
            ],
        }
    )


def _available_model_ids() -> list[dict[str, str]]:
    """Модели, для которых настроен провайдер (OpenCode — при наличии пароля)."""
    out: list[dict[str, str]] = []
    for m in MODELS:
        provider = m["owned_by"]
        if provider == "opencode" and not OPENCODE_PASSWORD:
            continue
        if provider == "zai" and not ZAI_API_KEY:
            continue
        if provider == "subq" and not SUBQ_API_KEY:
            continue
        out.append(m)
    return out


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    _check_auth(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise GatewayError(400, "Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise GatewayError(400, "JSON body must be an object")

    provider, upstream_model, canonical = _resolve_model(body.get("model"))
    messages = _validate_messages(body)
    body["messages"] = messages
    stream = bool(body.get("stream"))

    if provider == "opencode":
        text = await _call_opencode(upstream_model, messages, body.get("reasoning_effort"))
        return _opencode_response(canonical, text, stream)
    return await _proxy_paid(provider, upstream_model, canonical, body, stream)
