"""Реестр LLM-моделей и эффективные настройки (модель + уровень рассуждений).

Реестр LLM_MODELS — единственное место, где описаны доступные модели:
id, провайдер (zai/subq), подпись для UI, поддерживаемые уровни рассуждений
и метаданные возможностей (контекст, вход, веб-поиск). Новая модель или
провайдер добавляются одной записью здесь.

Настройки хранятся в app_setting (запись создаётся при первом изменении из
админки); отсутствие записи = поведение по умолчанию:
  - модель — из env ZAI_MODEL (settings.zai_model);
  - reasoning_effort — ближайший к "max" допустимый уровень модели;
    значение отправляется в API явно при каждом вызове.

Читается на каждый вызов stream_chat — настройка применяется ко всем LLM-операциям
(генерация откликов, диалоги, ассистент, HR-чат) без перезапуска.
"""
import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.deps import async_session
from app.models import AppSetting

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMModel:
    """Описание модели из реестра.

    efforts: поддерживаемые уровни рассуждений от слабого к сильному
        (порядок важен для UI-слайдера).
    context_window / max_output_tokens / input_kinds / web_search:
        паспортные возможности модели (пока используются в UI/документации,
        в запросы не уходят).
    """

    id: str
    provider: str  # "zai" | "subq" | "opencode"
    label: str  # короткая подпись для переключателя
    efforts: tuple[str, ...] = ("low", "high", "max")
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_kinds: tuple[str, ...] = ("text",)
    web_search: bool = False


# Доступные модели (переключатель в админке; пополняется по мере появления).
LLM_MODELS: list[LLMModel] = [
    LLMModel(
        id="deepseek-v4.1-flash-free",
        provider="opencode",
        label="DeepSeek Free",
        efforts=("low", "high", "max"),
        context_window=200_000,
        max_output_tokens=32_000,
    ),
    LLMModel(id="glm-5.4", provider="zai", label="GLM 5.4"),
    LLMModel(id="glm-5.3-flash", provider="zai", label="GLM Flash"),
    LLMModel(
        id="subq-savant-1.4",
        provider="subq",
        label="SubQ Savant",
        context_window=3_872_000,
        max_output_tokens=128_000,
        input_kinds=("text", "image", "pdf"),
        web_search=True,
    ),
]

_MODELS_BY_ID: dict[str, LLMModel] = {m.id: m for m in LLM_MODELS}

# Сила уровней для выбора ближайшего, когда сохранённый уровень у модели
# отсутствует (например, после переключения на модель с другим набором).
_EFFORT_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "max": 3}

# Дефолтный уровень; значение всегда уходит в API явно.
DEFAULT_REASONING_EFFORT = "max"

LLM_MODEL_KEY = "llm_model"
LLM_REASONING_KEY = "llm_reasoning_effort"

_SETTING_KEYS = (LLM_MODEL_KEY, LLM_REASONING_KEY)


def get_model(model_id: str) -> LLMModel | None:
    """Модель из реестра по id (None — неизвестная)."""
    return _MODELS_BY_ID.get(model_id)


def available_models() -> list[LLMModel]:
    """Все модели реестра (порядок = порядок в UI-переключателе)."""
    return LLM_MODELS


def efforts_for(model_id: str) -> tuple[str, ...]:
    """Допустимые уровни рассуждений модели (пусто — неизвестная модель)."""
    model = get_model(model_id)
    return model.efforts if model else ()


def nearest_effort(model_id: str, effort: str) -> str:
    """Ближайший допустимый уровень модели к желаемому.

    Точное совпадение возвращается как есть; неизвестный уровень или уровень
    другой модели заменяется ближайшим по силе (порядок low → high → max).
    """
    efforts = efforts_for(model_id)
    if not efforts:
        return effort
    if effort in efforts:
        return effort
    target = _EFFORT_RANK.get(effort, _EFFORT_RANK.get(DEFAULT_REASONING_EFFORT, 3))
    # При равенстве расстояний — уровень сильнее (округление вверх).
    return min(efforts, key=lambda e: (abs(_EFFORT_RANK.get(e, 99) - target), -_EFFORT_RANK.get(e, 99)))


def resolve_llm_settings(saved: dict[str, str]) -> tuple[str, str]:
    """(model, reasoning_effort) из сохранённых значений + дефолты.

    saved — {key: value} записей app_setting. Неизвестные/недопустимые
    значения игнорируются (fallback на дефолт); уровень рассуждений
    приводится к ближайшему допустимому для выбранной модели.
    """
    model = settings.zai_model
    if saved.get(LLM_MODEL_KEY) in _MODELS_BY_ID:
        model = saved[LLM_MODEL_KEY]
    effort = nearest_effort(model, saved.get(LLM_REASONING_KEY, DEFAULT_REASONING_EFFORT))
    return model, effort


async def _load_saved(session: AsyncSession) -> dict[str, str]:
    rows = (
        await session.execute(select(AppSetting).where(AppSetting.key.in_(_SETTING_KEYS)))
    ).scalars().all()
    return {r.key: r.value for r in rows}


async def get_llm_settings_from_session(session: AsyncSession) -> tuple[str, str]:
    """Эффективные настройки через сессию запроса (для GET-эндпоинта админки)."""
    return resolve_llm_settings(await _load_saved(session))


async def get_effective_llm_settings() -> tuple[str, str]:
    """Эффективные настройки для stream_chat (у него нет сессии запроса).

    Открывает короткую собственную сессию. При любой ошибке чтения (нет
    таблицы, недоступна БД) — тихо откатывается на дефолты, чтобы LLM
    продолжал работать.
    """
    try:
        async with async_session() as session:
            return resolve_llm_settings(await _load_saved(session))
    except Exception:
        logger.warning("app_setting недоступна, LLM работает на дефолтах", exc_info=True)
        return settings.zai_model, DEFAULT_REASONING_EFFORT
