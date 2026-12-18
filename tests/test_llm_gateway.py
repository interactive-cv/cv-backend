"""Тесты llm-шлюза (llm_stack/gateway/app.py) и маршрутизации cv-backend через него.

Шлюз проверяется через ASGI-транспорт httpx; внешние API (OpenCode server,
Z.AI, SubQ) подменяются respx.
"""
import base64
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db import Base

_GATEWAY_PATH = Path(__file__).resolve().parent.parent / "llm_stack" / "gateway" / "app.py"


def _load_gateway():
    spec = importlib.util.spec_from_file_location("llm_gateway_app", _GATEWAY_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gw(monkeypatch):
    module = _load_gateway()
    monkeypatch.setattr(module, "OPENCODE_URL", "http://opencode.test")
    monkeypatch.setattr(module, "OPENCODE_PASSWORD", "test-opencode-password")
    monkeypatch.setattr(module, "OPENCODE_WORKDIR", "/workspace")
    monkeypatch.setattr(module, "ZAI_API_BASE", "http://zai.test/v4")
    monkeypatch.setattr(module, "ZAI_API_KEY", "zai-test-key")
    monkeypatch.setattr(module, "SUBQ_API_BASE", "http://subq.test/v1")
    monkeypatch.setattr(module, "SUBQ_API_KEY", "subq-test-key")
    monkeypatch.setattr(module, "GATEWAY_TOKEN", "")
    return module


@pytest.fixture
async def gw_client(gw):
    transport = httpx.ASGITransport(app=gw.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
        yield client


@pytest.mark.asyncio
async def test_gateway_models_list(gw_client):
    res = await gw_client.get("/v1/models")
    assert res.status_code == 200
    ids = [m["id"] for m in res.json()["data"]]
    assert "opencode/deepseek-v4.1-flash-free" in ids
    assert "zai/glm-5.4" in ids
    assert "subq/subq-savant-1.4" in ids


@pytest.mark.asyncio
@respx.mock
async def test_gateway_opencode_uses_temp_agent_session(gw, gw_client):
    """Бесплатная модель OpenCode работает только в агентной сессии с tool read.

    generate/text и сессия без инструментов получают FreeUsageLimitError, поэтому
    шлюз создаёт одноразовую сессию агента gateway с read только в /workspace,
    шлёт один prompt и удаляет сессию.
    """
    captured: dict = {}

    def capture_create(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["create_payload"] = json.loads(request.read())
        return httpx.Response(200, json={"data": {"id": "ses_test"}})

    def capture_prompt(request: httpx.Request) -> httpx.Response:
        captured["prompt_payload"] = json.loads(request.read())
        return httpx.Response(200, json={"data": {"id": "msg_1"}})

    create_route = respx.post("http://opencode.test/api/session").mock(side_effect=capture_create)
    prompt_route = respx.post("http://opencode.test/api/session/ses_test/prompt").mock(
        side_effect=capture_prompt
    )
    message_route = respx.get("http://opencode.test/api/session/ses_test/message").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "assistant",
                        "finish": "stop",
                        "content": [
                            {"type": "reasoning", "text": "THINKING"},
                            {"type": "text", "text": "PONG"},
                        ],
                    }
                ]
            },
        )
    )
    delete_route = respx.delete("http://opencode.test/api/session/ses_test").mock(
        return_value=httpx.Response(204)
    )

    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "opencode/deepseek-v4.1-flash-free",
            "messages": [
                {"role": "system", "content": "SYSTEM_MARKER"},
                {"role": "user", "content": "USER_MARKER"},
            ],
            "reasoning_effort": "high",
            "stream": False,
        },
    )
    assert res.status_code == 200, res.text
    assert create_route.called and prompt_route.called
    assert message_route.called and delete_route.called
    assert res.json()["choices"][0]["message"]["content"] == "PONG"

    expected_auth = "Basic " + base64.b64encode(b"opencode:test-opencode-password").decode()
    assert captured["auth"] == expected_auth
    payload = captured["create_payload"]
    assert payload["model"] == {
        "providerID": "opencode",
        "id": "deepseek-v4.1-flash-free",
        "variant": "high",
    }
    assert payload["agent"] == "gateway"
    assert payload["location"] == {"directory": "/workspace"}
    # read в пустом /workspace — условие бесплатного тарифа; всё остальное запрещено.
    assert payload["permissions"] == [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "read", "resource": "/workspace/**", "effect": "allow"},
    ]
    prompt_payload = captured["prompt_payload"]
    assert set(prompt_payload) == {"text"}
    assert "SYSTEM_MARKER" in prompt_payload["text"]
    assert "USER_MARKER" in prompt_payload["text"]


@pytest.mark.asyncio
@respx.mock
async def test_gateway_opencode_stream_emits_sse(gw_client):
    respx.post("http://opencode.test/api/session").mock(
        return_value=httpx.Response(200, json={"data": {"id": "ses_stream"}})
    )
    respx.post("http://opencode.test/api/session/ses_stream/prompt").mock(
        return_value=httpx.Response(200, json={"data": {"id": "msg_1"}})
    )
    respx.get("http://opencode.test/api/session/ses_stream/message").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "assistant",
                        "finish": "stop",
                        "content": [{"type": "text", "text": "STREAMED"}],
                    }
                ]
            },
        )
    )
    delete_route = respx.delete("http://opencode.test/api/session/ses_stream").mock(
        return_value=httpx.Response(204)
    )
    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "deepseek-v4.1-flash-free",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    )
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    lines = [line for line in res.text.splitlines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    content = ""
    for line in lines[:-1]:
        chunk = json.loads(line[6:])
        content += chunk["choices"][0]["delta"].get("content") or ""
    assert content == "STREAMED"
    assert delete_route.called


@pytest.mark.asyncio
@respx.mock
async def test_gateway_opencode_unwraps_provider_429(gw_client):
    """Лимит провайдера приходит асинхронно в assistant.error сессии OpenCode.

    Шлюз должен вернуть настоящий 429 с Retry-After (из retryAfterMs) и удалить
    временную сессию.
    """
    respx.post("http://opencode.test/api/session").mock(
        return_value=httpx.Response(200, json={"data": {"id": "ses_rl"}})
    )
    respx.post("http://opencode.test/api/session/ses_rl/prompt").mock(
        return_value=httpx.Response(200, json={"data": {"id": "msg_1"}})
    )
    provider_error = {
        "type": "provider.free-limit",
        "message": "Free usage limit reached. Subscribe to OpenCode Go.",
        "status": 429,
        "retryAfterMs": 4405000,
        "response": {
            "body": '{"type":"error","error":{"type":"FreeUsageLimitError","message":"Free usage limit reached."}}'
        },
    }
    respx.get("http://opencode.test/api/session/ses_rl/message").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"type": "assistant", "finish": "error", "error": provider_error},
                    {"type": "idle", "outcome": "failed", "error": provider_error},
                ]
            },
        )
    )
    delete_route = respx.delete("http://opencode.test/api/session/ses_rl").mock(
        return_value=httpx.Response(204)
    )
    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "opencode/deepseek-v4.1-flash-free",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert res.status_code == 429
    err = res.json()["error"]
    assert err["type"] == "rate_limit_error"
    assert err["code"] == "rate_limit"
    assert "Free usage limit reached" in err["message"]
    assert res.headers["retry-after"] == "4405"
    assert delete_route.called


@pytest.mark.asyncio
@respx.mock
async def test_gateway_opencode_returns_final_answer_after_read_tool(gw_client):
    """Если модель всё же вызвала разрешённый read, шлюз ждёт финальный ответ."""
    respx.post("http://opencode.test/api/session").mock(
        return_value=httpx.Response(200, json={"data": {"id": "ses_tool"}})
    )
    respx.post("http://opencode.test/api/session/ses_tool/prompt").mock(
        return_value=httpx.Response(200, json={"data": {"id": "msg_1"}})
    )
    respx.get("http://opencode.test/api/session/ses_tool/message").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "assistant",
                        "finish": "tool-calls",
                        "content": [{"type": "tool", "tool": "read", "state": {"status": "completed"}}],
                    },
                    {
                        "type": "assistant",
                        "finish": "stop",
                        "content": [{"type": "text", "text": "FINAL"}],
                    },
                ]
            },
        )
    )
    respx.delete("http://opencode.test/api/session/ses_tool").mock(
        return_value=httpx.Response(204)
    )
    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "opencode/deepseek-v4.1-flash-free",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["choices"][0]["message"]["content"] == "FINAL"


@pytest.mark.asyncio
@respx.mock
async def test_gateway_opencode_rejects_images(gw, gw_client):
    route = respx.post("http://opencode.test/api/session")
    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "opencode/deepseek-v4.1-flash-free",
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}],
                }
            ],
        },
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "unsupported_content"
    assert not route.called


@pytest.mark.asyncio
@respx.mock
async def test_gateway_zai_passthrough_stream(gw, gw_client):
    captured: dict = {}
    sse = 'data: {"choices":[{"delta":{"content":"ZAI"}}]}\n\ndata: [DONE]\n\n'

    def capture(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.read())
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    route = respx.post("http://zai.test/v4/chat/completions").mock(side_effect=capture)
    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "glm-5.4",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.3,
            "reasoning_effort": "low",
            "stream": True,
        },
    )
    assert res.status_code == 200
    assert route.called
    assert captured["auth"] == "Bearer zai-test-key"
    assert captured["payload"]["model"] == "glm-5.4"
    assert captured["payload"]["temperature"] == 0.3
    assert captured["payload"]["reasoning_effort"] == "low"
    assert captured["payload"]["stream"] is True
    assert "ZAI" in res.text


@pytest.mark.asyncio
@respx.mock
async def test_gateway_subq_passthrough_drops_temperature(gw, gw_client):
    captured: dict = {}

    def capture(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.read())
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "SUBQ"}, "finish_reason": "stop"}
                ]
            },
        )

    route = respx.post("http://subq.test/v1/chat/completions").mock(side_effect=capture)
    res = await gw_client.post(
        "/v1/chat/completions",
        json={
            "model": "subq/subq-savant-1.4",
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0.8,
            "reasoning_effort": "high",
            "stream": False,
        },
    )
    assert res.status_code == 200
    assert route.called
    assert captured["auth"] == "Bearer subq-test-key"
    assert captured["payload"]["model"] == "subq-savant-1.4"
    assert "temperature" not in captured["payload"]
    assert captured["payload"]["reasoning_effort"] == "high"
    assert res.json()["choices"][0]["message"]["content"] == "SUBQ"


def test_gateway_subq_proxy_only_for_subq(gw, monkeypatch):
    """VPN-прокси применяется только к SubQ, остальные провайдеры идут напрямую."""
    monkeypatch.setattr(gw, "SUBQ_PROXY_URL", "http://vpn:8080")
    assert gw._proxy_for("subq") == "http://vpn:8080"
    assert gw._proxy_for("zai") is None
    assert gw._proxy_for("opencode") is None

    monkeypatch.setattr(gw, "SUBQ_PROXY_URL", "")
    assert gw._proxy_for("subq") is None


@pytest.mark.asyncio
async def test_gateway_unknown_model(gw_client):
    res = await gw_client.post(
        "/v1/chat/completions",
        json={"model": "gpt-99", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "model_not_found"


# ---------------------------------------------------------------------------
# cv-backend: маршрутизация stream_chat через шлюз
# ---------------------------------------------------------------------------


async def _make_settings_engine(monkeypatch, model: str, effort: str):
    import app.llm.settings as llm_settings_module
    from app.models import AppSetting

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(AppSetting(key="llm_model", value=model))
        s.add(AppSetting(key="llm_reasoning_effort", value=effort))
        await s.commit()
    monkeypatch.setattr(llm_settings_module, "async_session", maker)
    return engine


@pytest.mark.asyncio
@respx.mock
async def test_backend_stream_chat_routes_through_gateway(monkeypatch):
    from app.llm.client import stream_chat

    engine = await _make_settings_engine(monkeypatch, "glm-5.3-flash", "low")
    monkeypatch.setattr(settings, "llm_gateway_url", "http://gateway.test/v1")
    captured: dict = {}

    def capture(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.read())
        sse = 'data: {"choices":[{"delta":{"content":"gw"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=sse)

    route = respx.post("http://gateway.test/v1/chat/completions").mock(side_effect=capture)
    chunks = [c async for c in stream_chat([{"role": "user", "content": "привет"}], "sys")]
    assert "".join(chunks) == "gw"
    assert route.called
    # Ключи провайдеров остаются в шлюзе, cv-backend их не отправляет.
    assert captured["auth"] is None
    body = captured["payload"]
    assert body["model"] == "zai/glm-5.3-flash"
    assert body["reasoning_effort"] == "low"
    assert body["temperature"] == 0.8
    await engine.dispose()


@pytest.mark.asyncio
@respx.mock
async def test_backend_stream_chat_routes_opencode_model_through_gateway(monkeypatch):
    from app.llm.client import stream_chat

    engine = await _make_settings_engine(monkeypatch, "deepseek-v4.1-flash-free", "max")
    monkeypatch.setattr(settings, "llm_gateway_url", "http://gateway.test/v1")
    captured: dict = {}

    def capture(request: httpx.Request) -> httpx.Response:
        captured["payload"] = json.loads(request.read())
        sse = 'data: {"choices":[{"delta":{"content":"free"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=sse)

    respx.post("http://gateway.test/v1/chat/completions").mock(side_effect=capture)
    chunks = [c async for c in stream_chat([{"role": "user", "content": "привет"}], "sys")]
    assert "".join(chunks) == "free"
    assert captured["payload"]["model"] == "opencode/deepseek-v4.1-flash-free"
    assert captured["payload"]["reasoning_effort"] == "max"
    await engine.dispose()


@pytest.mark.asyncio
async def test_backend_opencode_model_requires_gateway(monkeypatch):
    from app.llm.client import stream_chat

    engine = await _make_settings_engine(monkeypatch, "deepseek-v4.1-flash-free", "max")
    monkeypatch.setattr(settings, "llm_gateway_url", "")
    with pytest.raises(RuntimeError, match="LLM_GATEWAY_URL"):
        _ = [c async for c in stream_chat([{"role": "user", "content": "привет"}], "sys")]
    await engine.dispose()
