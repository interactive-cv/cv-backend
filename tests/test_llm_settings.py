"""Тесты настроек LLM (GET/PATCH /api/admin/llm-settings).

Хранение — таблица app_setting; значения применяются ко всем вызовам
stream_chat (проверка payload — через respx-мок z.ai и подмену
async_session на тестовую in-memory SQLite).
"""
import json

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.db import Base
from app.llm.settings import (
    DEFAULT_REASONING_EFFORT,
    LLM_MODEL_KEY,
    LLM_MODELS,
    LLM_REASONING_KEY,
    efforts_for,
    resolve_llm_settings,
)

VALID = {"Authorization": f"Bearer {settings.admin_token}"}


@pytest.mark.asyncio
async def test_llm_settings_unauthorized(client):
    res = await client.get("/api/admin/llm-settings")
    assert res.status_code == 401
    assert res.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_llm_settings_get_defaults(client):
    """Без записей в app_setting — дефолты: env-модель + дефолтный effort."""
    res = await client.get("/api/admin/llm-settings", headers=VALID)
    assert res.status_code == 200
    body = res.json()
    assert body["model"] == settings.zai_model
    assert body["reasoning_effort"] == DEFAULT_REASONING_EFFORT
    assert body["available_models"] == [
        {"id": m.id, "label": m.label, "provider": m.provider} for m in LLM_MODELS
    ]
    assert body["available_reasoning_efforts"] == list(efforts_for(settings.zai_model))


@pytest.mark.asyncio
async def test_llm_settings_patch_roundtrip(client):
    """PATCH сохраняет в app_setting; GET возвращает сохранённое."""
    res = await client.patch(
        "/api/admin/llm-settings",
        headers=VALID,
        json={"model": "glm-5.3-flash", "reasoning_effort": "low"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["model"] == "glm-5.3-flash"
    assert body["reasoning_effort"] == "low"

    # Повторный GET читает то же самое (значение сохранилось в БД).
    res2 = await client.get("/api/admin/llm-settings", headers=VALID)
    assert res2.json()["model"] == "glm-5.3-flash"
    assert res2.json()["reasoning_effort"] == "low"


@pytest.mark.asyncio
async def test_llm_settings_patch_invalid_model(client):
    res = await client.patch(
        "/api/admin/llm-settings",
        headers=VALID,
        json={"model": "gpt-99"},
    )
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_model"


@pytest.mark.asyncio
async def test_llm_settings_patch_invalid_effort(client):
    res = await client.patch(
        "/api/admin/llm-settings",
        headers=VALID,
        json={"reasoning_effort": "extreme"},
    )
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_reasoning_effort"


@pytest.mark.asyncio
@respx.mock
async def test_stream_chat_uses_saved_model_and_effort(monkeypatch):
    """stream_chat отправляет в z.ai модель и reasoning_effort из app_setting.

    deps.async_session (используется get_effective_llm_settings) подменяется
    на тестовую in-memory SQLite с заранее сохранёнными настройками.
    """
    import app.llm.settings as llm_settings_module
    from app.llm.client import stream_chat
    from app.models import AppSetting

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as s:
        s.add(AppSetting(key=LLM_MODEL_KEY, value="glm-5.3-flash"))
        s.add(AppSetting(key=LLM_REASONING_KEY, value="low"))
        await s.commit()

    monkeypatch.setattr(llm_settings_module, "async_session", maker)

    captured: dict = {}

    def capture(request: httpx.Request) -> httpx.Response:
        captured["payload"] = request.read()
        sse = (
            'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse)

    route = respx.post(f"{settings.llm_gateway_url}/chat/completions").mock(side_effect=capture)

    chunks = [c async for c in stream_chat([{"role": "user", "content": "привет"}], "sys")]
    assert route.called
    assert "".join(chunks) == "ok"

    body = json.loads(captured["payload"])
    assert body["model"] == "zai/glm-5.3-flash"  # канонический id для шлюза
    assert body["reasoning_effort"] == "low"
    assert body["temperature"] == 0.8  # шлюз сам решает, что передавать провайдеру

    await engine.dispose()


def test_resolve_clamps_effort_to_model_levels():
    """Сохранённый уровень, которого нет у модели, заменяется ближайшим (вверх)."""
    model, effort = resolve_llm_settings(
        {LLM_MODEL_KEY: "subq-savant-1.4", LLM_REASONING_KEY: "medium"}
    )
    assert model == "subq-savant-1.4"
    assert effort == "high"  # medium → ближайший, при равенстве — сильнее


def test_resolve_unknown_model_passes_through():
    """Модель, известная только шлюзу (каталог /v1/models), не отбрасывается."""
    model, _ = resolve_llm_settings({LLM_MODEL_KEY: "gpt-99"})
    assert model == "gpt-99"


def test_resolve_empty_model_falls_back_to_default():
    model, _ = resolve_llm_settings({})
    assert model == settings.zai_model


@pytest.mark.asyncio
async def test_llm_settings_patch_effort_not_supported_by_model(client, monkeypatch):
    """Уровень, не поддерживаемый целевой моделью, отклоняется с 400."""
    from dataclasses import replace

    import app.llm.settings as s

    reduced = replace(s.get_model("subq-savant-1.4"), efforts=("low", "max"))
    monkeypatch.setitem(s._MODELS_BY_ID, "subq-savant-1.4", reduced)

    res = await client.patch(
        "/api/admin/llm-settings",
        headers=VALID,
        json={"model": "subq-savant-1.4", "reasoning_effort": "high"},
    )
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_reasoning_effort"


@pytest.mark.asyncio
@respx.mock
async def test_stream_chat_routes_subq_model_through_gateway(monkeypatch):
    """SubQ-модель уходит в шлюз каноническим id; ключей провайдера у проекта нет."""
    import app.llm.settings as llm_settings_module
    from app.llm.client import stream_chat
    from app.models import AppSetting

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async with maker() as s:
        s.add(AppSetting(key=LLM_MODEL_KEY, value="subq-savant-1.4"))
        s.add(AppSetting(key=LLM_REASONING_KEY, value="high"))
        await s.commit()

    monkeypatch.setattr(llm_settings_module, "async_session", maker)

    captured: dict = {}

    def capture(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = request.read()
        # Как у реального SubQ: финальный чанк usage с пустым choices.
        sse = (
            'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            'data: {"choices":[],"usage":{"total_tokens":5}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse)

    route = respx.post(f"{settings.llm_gateway_url}/chat/completions").mock(side_effect=capture)

    chunks = [c async for c in stream_chat([{"role": "user", "content": "привет"}], "sys")]
    assert "".join(chunks) == "ok"
    assert route.called
    # Без LLM_GATEWAY_TOKEN авторизация не отправляется: ключи живут у шлюза.
    assert captured["auth"] is None
    body = json.loads(captured["payload"])
    assert body["model"] == "subq/subq-savant-1.4"
    assert body["reasoning_effort"] == "high"

    await engine.dispose()


@pytest.mark.asyncio
@respx.mock
async def test_llm_settings_get_uses_gateway_catalog(client):
    """Каталог шлюза (GET /v1/models) определяет available_models в админке."""
    respx.get(f"{settings.llm_gateway_url}/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "zai/glm-5.4"},
                    {"id": "subq/subq-savant-latest"},  # нет в реестре
                ],
            },
        )
    )
    res = await client.get("/api/admin/llm-settings", headers=VALID)
    assert res.status_code == 200
    ids = [m["id"] for m in res.json()["available_models"]]
    assert ids == ["glm-5.4", "subq-savant-latest"]
    # Неизвестная реестру модель шлюза получает дефолтные уровни
    assert res.json()["available_reasoning_efforts"] == list(efforts_for(settings.zai_model))
