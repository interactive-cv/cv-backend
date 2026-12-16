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
| `opencode/deepseek-v4.1-flash-free` | DeepSeek V4.1 Flash Free (бесплатно) | через `opencode` (`generate/text`) |
| `zai/glm-5.4` | GLM 5.4 | напрямую в Z.AI API |
| `zai/glm-5.3-flash` | GLM 5.3 Flash | напрямую в Z.AI API |
| `subq/subq-savant-1.4` | SubQ Savant 1.4 | SubQ через VPN-сайдкар `vpn` |
| `subq/subq-savant-latest` | SubQ Savant latest | SubQ через VPN-сайдкар `vpn` |

SubQ блокирует запросы из РФ (HTTP 403 с пустым телом), поэтому его трафик идёт
через HTTP-прокси контейнера `vpn` (Hysteria 2, ключ владельца). Через VPN идёт
**только** SubQ: остальные маршруты шлюза ходят напрямую. Если `vpn` не
работает, `subq/*` вернёт 403/502, остальные модели продолжат работать. Не
отключайте прокси для SubQ и не перекладывайте его трафик на другие сервисы.

Можно передавать и короткие имена без префикса (`deepseek-v4.1-flash-free`,
`glm-5.4`, `glm-5.3-flash`, `subq-savant-1.4`) — шлюз развернёт их в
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
  (`### System`, `### User`, `### Assistant`) и вызывает stateless-эндпоинт
  OpenCode `POST /api/experimental/generate/text`.
- **Никакого harness-контекста не добавляется**: OpenCode получает только
  `model` и `prompt` (без tools, без системного промпта агента, без
  `AGENTS.md`, без истории сессии). Проверено на mock-провайдере.
- Поддерживается **только текст**. Сообщения с `image_url`/файлами на этом
  маршруте возвращают `400 unsupported_content`.
- `temperature` на этом маршруте игнорируется (endpoint OpenCode его не
  принимает). `reasoning_effort` (`low`/`high`/`max`; `medium` → `high`)
  пробрасывается как `variant` модели OpenCode.
- **Стриминг**: `generate/text` нестриминговый. Шлюз отдаёт корректный
  OpenAI-совместимый SSE, но весь текст приходит одним `delta`-чанком после
  завершения генерации. Время до первого токена = время полной генерации.
- Бесплатный тариф OpenCode имеет лимиты: OpenCode отдаёт ошибку провайдера
  как HTTP 502 (`ProviderRequestError` с внутренним `status: 429` и
  `retryAfterMs`). Шлюз разворачивает её в настоящий `429` с
  `error.type="rate_limit_error"`, `error.code="rate_limit"` и заголовком
  `Retry-After` (в секундах, если `retryAfterMs` передан) — клиент должен
  уметь деградировать/повторить позже.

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
2. **Не используйте сессии OpenCode** (`/api/session/.../prompt`) для обычных
   проектных запросов. Это агентный путь: OpenCode добавит свой system prompt
   агента, метаданные модели, инструкции из рабочей директории (`AGENTS.md`),
   инструменты и историю сессии. Шлюз поэтому ходит только в
   `generate/text` (страховочный агент `gateway` с запретом всех permissions
   всё равно настроен в `opencode.json`, но полагаться на него не нужно).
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
- `GET /api/agent` — агенты (включая `gateway` с запретом инструментов);
- `POST /api/experimental/generate/text`:

```json
{
  "model": {
    "providerID": "opencode",
    "id": "deepseek-v4.1-flash-free",
    "variant": "high"
  },
  "prompt": "Текст запроса"
}
```

Ответ: `{"data": {"text": "..."}}`. Это единственный endpoint, который
использует шлюз; он stateless и не добавляет контекст. Рабочая директория
сервера `/workspace` пустая, чтобы OpenCode не подхватывал `AGENTS.md`.

Переменные окружения сервисов (не выводить значения в чат/логи):

- `opencode`: `OPENCODE_PASSWORD`, `ZAI_API_KEY`, `SUBQ_API_KEY`;
- `llm_gateway`: `OPENCODE_URL`, `OPENCODE_PASSWORD`, `ZAI_API_KEY`,
  `ZAI_API_BASE`, `SUBQ_API_KEY`, `SUBQ_API_BASE`,
  `SUBQ_PROXY_URL` (по умолчанию `http://vpn:8080`), опционально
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
- `429 rate_limit` — исчерпан бесплатный лимит OpenCode, подождать
  `retryAfterMs` или переключить модель на `zai/glm-5.3-flash`;
- сайт `cv.libera.pro` отвечает запасным сообщением — проверьте
  `docker logs libera_llm_gateway` и `docker logs libera_cv_fastapi`.
