# Инструкция для LLM: LLM-шлюз и OpenCode на VPS libera.pro

Документ для AI-ассистентов, работающих с проектами на общем VPS `37.220.86.223`.
Здесь описано, как подключать сервисы к LLM, какие модели доступны, какие
ограничения и куда не лезть.

## Коротко

На VPS в compose-проекте `libera_cv` (репозиторий `interactive-cv/cv-backend`,
папка на сервере `/home/deploy/libera_cv/cv-backend`) работают два общих сервиса:

| Сервис | Контейнер | Адрес внутри Docker-сети | Назначение |
|---|---|---|---|
| `llm_gateway` | `libera_llm_gateway` | `http://llm_gateway:8080/v1` | Единый OpenAI-совместимый шлюз для всех проектов |
| `opencode` | `libera_llm_opencode` | `http://opencode:4096` | OpenCode server: бесплатная модель DeepSeek + каталог провайдеров |

Оба сервиса в сети `internal` (фактическое имя Docker-сети — `libera_cv_internal`).
**Порты наружу не публикуются.** Ключи провайдеров лежат только в
`/home/deploy/libera_cv/cv-backend/.env`.

## Как подключать проект (основной путь)

Проект должен обращаться **только к шлюзу** `http://llm_gateway:8080/v1` как к
OpenAI-совместимому API:

- `GET /v1/models` — список доступных моделей;
- `POST /v1/chat/completions` — чат/генерация (JSON или SSE при `"stream": true`).

Выбор модели — одна строка `model` в запросе (или одна переменная окружения
проекта):

| `model` | Что это | Маршрут |
|---|---|---|
| `opencode/deepseek-v4.1-flash-free` | DeepSeek V4.1 Flash Free (бесплатно) | через `opencode` (одноразовая сессия, `read` только `/workspace`) |
| `zai/glm-5.4` | GLM 5.4 | напрямую в Z.AI API |
| `zai/glm-5.3-flash` | GLM 5.3 Flash | напрямую в Z.AI API |
| `subq/subq-savant-1.5` | SubQ Savant 1.5 | SubQ через VPN-сайдкар `vpn` |

SubQ блокирует запросы из РФ (HTTP 403 с пустым телом), поэтому его трафик идёт
через HTTP-прокси контейнера `vpn` (Hysteria 2, ключ владельца). Через VPN идёт
**только** SubQ: остальные маршруты шлюза ходят напрямую. Если `vpn` не
работает, `subq/*` вернёт 403/502, остальные модели продолжат работать. Не
отключайте прокси для SubQ и не перекладывайте его трафик на другие сервисы.

Можно передавать и короткие имена без префикса (`deepseek-v4.1-flash-free`,
`glm-5.4`, `glm-5.3-flash`, `subq-savant-1.5`) — шлюз развернёт их в
канонические id.

Пример запроса (без стриминга):

```bash
curl -sS http://llm_gateway:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "opencode/deepseek-v4.1-flash-free",
    "messages": [
      {"role": "system", "content": "Ты — ассистент. Отвечай по-русски."},
      {"role": "user", "content": "Привет! Кто ты?"}
    ],
    "reasoning_effort": "high",
    "stream": false
  }'
```

Python (httpx), стриминг:

```python
import httpx

async def ask(question: str) -> str:
    async with httpx.AsyncClient(timeout=120) as client, client.stream(
        "POST",
        "http://llm_gateway:8080/v1/chat/completions",
        json={
            "model": "opencode/deepseek-v4.1-flash-free",
            "messages": [{"role": "user", "content": question}],
            "reasoning_effort": "high",
            "stream": True,
        },
    ) as resp:
        resp.raise_for_status()
        text = ""
        async for line in resp.aiter_lines():
            if line.startswith("data: ") and line != "data: [DONE]":
                import json
                chunk = json.loads(line[6:])
                choices = chunk.get("choices") or []
                if choices:
                    text += choices[0]["delta"].get("content") or ""
        return text
```

### Если проект — отдельный compose-стек

Подключить контейнер проекта к существующей сети `libera_cv_internal` как к
внешней:

```yaml
services:
  my_service:
    environment:
      LLM_GATEWAY_URL: http://llm_gateway:8080/v1
    networks:
      - libera_shared

networks:
  libera_shared:
    external: true
    name: libera_cv_internal
```

Если проект — отдельный сервис в `docker-compose.prod.yml` проекта `libera_cv`,
достаточно просто указать `LLM_GATEWAY_URL=http://llm_gateway:8080/v1` (сеть
`internal` у него уже общая).

## Поведение шлюза по маршрутам

### `opencode/*` (бесплатная DeepSeek)

- Шлюз собирает `system` + всю историю `messages` в один текстовый prompt
  (`### System`, `### User`, `### Assistant`) и отправляет его одним
  пользовательским сообщением в **одноразовую агентную сессию** OpenCode.
- Почему не stateless `generate/text`: 18.12.2026 бесплатная модель через
  `generate/text` и через сессию без разрешённых инструментов возвращает
  `FreeUsageLimitError` (429, `provider.free-limit`). Поэтому шлюз создаёт
  новую сессию агента `gateway` с permissions: всё `deny`, кроме `read` в
  пустой `/workspace`; после ответа сессия удаляется.
- **Проектного контекста нет**: `/workspace` пустая (нет `AGENTS.md`), история
  сессии не переиспользуется, системный prompt агента короткий («You are a
  text assistant. Reply with plain text only.»). Но OpenCode всё же добавляет
  свой служебный harness (system prompt и описание инструментов) — это
  особенность бесплатного тарифа OpenCode, а не шлюза.
- Инструменты фактически запрещены: доступен только `read` внутри пустой
  `/workspace`; `bash`, `write`, `edit`, `webfetch` и т.п. — `deny`.
- Поддерживается **только текст**. Сообщения с `image_url`/файлами на этом
  маршруте возвращают `400 unsupported_content`.
- `temperature` на этом маршруте игнорируется (OpenCode его не принимает).
  `reasoning_effort` (`low`/`high`/`max`; `medium` → `high`) пробрасывается
  как `variant` модели OpenCode.
- **Стриминг**: истинного токен-стриминга нет. Шлюз ждёт финальный ответ
  ассистента и отдаёт его корректным OpenAI-совместимым SSE одним
  `delta`-чанком. Время до первого токена = время полной генерации.
- Лимиты тарифа: при ошибке провайдера (`provider.free-limit` и т.п.) шлюз
  возвращает настоящий `429` с `error.type="rate_limit_error"`,
  `error.code="rate_limit"` и заголовком `Retry-After` (в секундах, если
  `retryAfterMs` передан) — клиент должен уметь деградировать или повторить
  позже / переключиться на `zai/*`.

### `zai/*` и `subq/*` (платные)

- Шлюз проксирует запрос в API провайдера со своим ключом из `.env`: `zai/*`
  напрямую, `subq/*` через HTTP-прокси `vpn` (Hysteria 2) из-за геоблокировки РФ.
- Проксируются: `messages`, `stream`, `temperature` (кроме SubQ — он принимает
  только `1`, поэтому температура для SubQ опускается), `reasoning_effort`,
  `top_p`, `max_tokens`, `max_completion_tokens`, `stop`, `presence_penalty`,
  `frequency_penalty`.
- SSE-стриминг настоящий (байты ретранслируются по мере получения).
- Поддерживается мультимодальный `content` (картинки и т.п.) — как в OpenAI API.

## Правила

1. **Не ходите в API Z.AI/SubQ напрямую из новых проектов** — только через
   `llm_gateway`. Ключи не копировать в другие `.env`/конфиги.
2. **Не ходите в OpenCode server напрямую** (`/api/session/...`,
   `/api/experimental/generate/text`) — только через `llm_gateway`. Шлюз сам
   управляет одноразовой сессией: новая сессия на каждый запрос, пустая
   `/workspace`, без истории, только `read` в `/workspace` и удаление сессии.
   Ручные вызовы OpenCode в обход шлюза создают лишние сессии/утечки контекста
   и могут упереться в `FreeUsageLimitError`.
3. Не публиковать порты `opencode`/`llm_gateway` на хосте и не проксировать их
   через `web_nginx` без отдельного решения владельца.
4. Если меняете модель в проекте — меняйте только `model`/переменную окружения,
   не переписывайте клиент. Переключение модели в `interactive-cv` — через
   админку (`/api/admin/llm-settings`), реестр моделей —
   `cv-backend/app/llm/settings.py` (`LLM_MODELS`).
5. Новую модель/провайдер добавлять в двух местах: `llm_stack/gateway/app.py`
   (`MODELS`, `MODEL_ALIASES`, `_paid_conn`/`_call_opencode`) и, если она нужна
   в `interactive-cv`, в `app/llm/settings.py`.

## Прямой доступ к OpenCode server (диагностика/продвинутое)

Если нужно проверить сам OpenCode server (не для проектных вызовов):

- URL внутри сети: `http://opencode:4096`;
- аутентификация: HTTP Basic, логин `opencode`, пароль `$OPENCODE_PASSWORD`
  из `.env` (заголовок `Authorization: Basic base64("opencode:<пароль>")`);
- `GET /api/model` — список моделей и их возможности;
- `GET /api/agent` — агенты (включая `gateway`; в `opencode.json` у него
  запрет всех permissions, а шлюз в каждой сессии явно разрешает только
  `read` в `/workspace`);
- `POST /api/experimental/generate/text` — **не работает** для бесплатной
  модели (возвращает `FreeUsageLimitError`), шлюз его больше не использует;
- `POST /api/session` — одноразовая сессия (так ходит шлюз):

```json
{
  "title": "llm-gateway",
  "agent": "gateway",
  "model": {
    "providerID": "opencode",
    "id": "deepseek-v4.1-flash-free",
    "variant": "high"
  },
  "location": {"directory": "/workspace"},
  "permissions": [
    {"action": "*", "resource": "*", "effect": "deny"},
    {"action": "read", "resource": "/workspace/**", "effect": "allow"}
  ]
}
```

Затем `POST /api/session/{id}/prompt` с `{"text": "..."}`, опрос
`GET /api/session/{id}/message?order=asc&limit=100` до финального ответа
ассистента и `DELETE /api/session/{id}`. Рабочая директория сервера
`/workspace` пустая, чтобы OpenCode не подхватывал `AGENTS.md`.

Переменные окружения сервисов (не выводить значения в чат/логи):

- `opencode`: `OPENCODE_PASSWORD`, `ZAI_API_KEY`, `SUBQ_API_KEY`;
- `llm_gateway`: `OPENCODE_URL`, `OPENCODE_PASSWORD`, `ZAI_API_KEY`,
  `ZAI_API_BASE`, `SUBQ_API_KEY`, `SUBQ_API_BASE`,
  `SUBQ_PROXY_URL` (по умолчанию `http://vpn:8080`), опционально
  `OPENCODE_WORKDIR` (по умолчанию `/workspace`), опционально
  `LLM_GATEWAY_TOKEN` (если задан — требовать `Authorization: Bearer <токен>`);
- `vpn`: конфиг Hysteria 2 в `/home/deploy/libera_cv/secrets/hysteria.yaml`
  (вне git, `chmod 600`; содержит ключ владельца).

## Диагностика на VPS

```bash
cd /home/deploy/libera_cv/cv-backend
docker compose -f docker-compose.prod.yml ps
docker logs --tail=50 libera_llm_gateway
docker logs --tail=50 libera_llm_opencode
docker logs --tail=50 libera_llm_vpn

# health изнутри контейнера (порты наружу не опубликованы)
docker exec libera_llm_gateway python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5).read().decode())"

# список моделей шлюза
docker exec libera_llm_gateway python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/v1/models', timeout=5).read().decode())"
```

Типичные проблемы:

- `503 config_error` у `opencode/*` — не задан `OPENCODE_PASSWORD` в `.env`;
- `404 model_not_found` в первые секунды после старта OpenCode — каталог
  моделей ещё догружается (шлюз делает 3 попытки с паузой; healthcheck
  OpenCode ждёт появления `deepseek-v4.1-flash-free`);
- `429 rate_limit` (`provider.free-limit`) — исчерпан бесплатный лимит
  OpenCode (лимит на IP/аккаунт; у VPS и Mac он разный), подождать
  `Retry-After`/`retryAfterMs` или переключить модель на `zai/glm-5.3-flash`;
  если `429` приходит даже на свежую сессию с `read` в `/workspace`, проверить
  актуальные условия бесплатного тарифа OpenCode и логи `libera_llm_opencode`;
- сайт `cv.libera.pro` отвечает запасным сообщением — проверьте
  `docker logs libera_llm_gateway` и `docker logs libera_cv_fastapi`.
