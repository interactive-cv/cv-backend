from datetime import datetime

from pydantic import BaseModel


class ConfigTextOut(BaseModel):
    """Один редактируемый текст (ключ + значение + время обновления)."""

    key: str
    value: str
    updated_at: datetime


class SettingsOut(BaseModel):
    """Все настройки для GET /api/admin/settings."""

    master_cv: ConfigTextOut
    readme: ConfigTextOut
    prompt_chat: ConfigTextOut
    prompt_generate: ConfigTextOut
    prompt_generate_freelance: ConfigTextOut
    prompt_generate_contest: ConfigTextOut
    prompt_cv_edit: ConfigTextOut
    prompt_response_edit: ConfigTextOut
    prompt_generate_kwork: ConfigTextOut
    prompt_negotiation: ConfigTextOut
    prompt_assistant: ConfigTextOut
    prompt_generate_profi: ConfigTextOut


class SettingsUpdateIn(BaseModel):
    """Частичное обновление настроек. Только переданные поля."""

    master_cv: str | None = None
    readme: str | None = None
    prompt_chat: str | None = None
    prompt_generate: str | None = None
    prompt_generate_freelance: str | None = None
    prompt_generate_contest: str | None = None
    prompt_cv_edit: str | None = None
    prompt_response_edit: str | None = None
    prompt_generate_kwork: str | None = None
    prompt_negotiation: str | None = None
    prompt_assistant: str | None = None
    prompt_generate_profi: str | None = None


class LlmModelOut(BaseModel):
    """Модель для UI-переключателя (элемент реестра LLM_MODELS)."""

    id: str
    label: str
    provider: str


class LlmSettingsOut(BaseModel):
    """Эффективные настройки LLM для GET /api/admin/llm-settings.

    model/reasoning_effort — то, что реально используется вызовами
    (значение из БД или дефолт); available_* — варианты для UI
    (уровни рассуждений — только для текущей модели).
    """

    model: str
    reasoning_effort: str
    available_models: list[LlmModelOut]
    available_reasoning_efforts: list[str]


class LlmSettingsUpdateIn(BaseModel):
    """Частичное обновление настроек LLM. Только переданные поля."""

    model: str | None = None
    reasoning_effort: str | None = None


class CvEditInstructionIn(BaseModel):
    """Вход для AI-правки мастер-CV (предпросмотр)."""

    instruction: str


class CvEditPreviewOut(BaseModel):
    """Результат AI-правки: предпросмотр без сохранения."""

    preview_markdown: str


class CvEditApplyIn(BaseModel):
    """Применение предпросмотра (или ручная правка) к мастер-CV."""

    markdown: str
