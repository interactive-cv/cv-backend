# llm_stack — OpenCode + LLM-шлюз для pet-проектов VPS

Инфраструктура общего доступа к LLM для проектов на VPS `libera.pro`:
один экземпляр OpenCode server (бесплатная `opencode/deepseek-v4.1-flash-free`)
и тонкий OpenAI-совместимый шлюз, который маршрутизирует:

- `opencode/*` → `opencode serve` (одноразовая сессия агента `gateway` с `read`
  только в пустом `/workspace`, без истории и проектного контекста);
- `zai/*` → напрямую в Z.AI API по ключу из `.env`;
- `subq/*` → в SubQ API через HTTP-прокси сайдкара `vpn` (Hysteria 2): SubQ
  блокирует запросы из РФ. Через VPN идёт только трафик SubQ.

Инструкция для LLM/ассистентов других проектов:
[`LLM_INSTRUCTIONS.md`](LLM_INSTRUCTIONS.md).

## Состав

```
llm_stack/
├── opencode/
│   ├── Dockerfile        # debian:bookworm-slim + opencode 2.5.1 (официальный установщик)
│   └── opencode.json     # провайдеры zai/subq + агент gateway (по умолчанию deny all)
├── gateway/
│   ├── Dockerfile        # python:3.12-slim + FastAPI/uvicorn/httpx, non-root
│   ├── requirements.txt
│   └── app.py            # /v1/models, /v1/chat/completions, /healthz
└── README.md
```

Сервисы `opencode`, `vpn` и `llm_gateway` добавлены в `docker-compose.prod.yml`
(сеть `internal`, порты наружу не публикуются):

- `opencode` (`libera_llm_opencode`) — `http://opencode:4096`, Basic auth
  `opencode:<OPENCODE_PASSWORD>`, рабочая директория `/workspace` пустая,
  тома `libera_llm_opencode_data` (`/data`) и `libera_llm_opencode_state`
  (`/state`), конфиг bind-mount `llm_stack/opencode/opencode.json` → `/config/opencode/opencode.json:ro`.
- `vpn` (`libera_llm_vpn`) — Hysteria 2-клиент `tobyxdd/hysteria:v2.14.1`,
  HTTP-прокси `http://vpn:8080`. Конфиг с ключом владельца лежит **вне
  репозитория**: `/home/deploy/libera_cv/secrets/hysteria.yaml` (`chmod 600`),
  монтируется в контейнер read-only. Ключ собран из Happ (snicklefritz → serbia);
  при его смене обновить файл и `docker compose ... restart vpn`.
- `llm_gateway` (`libera_llm_gateway`) — `http://llm_gateway:8080/v1`,
  `env_file: .env` (ключи `ZAI_API_KEY`, `SUBQ_API_KEY`, `ZAI_API_BASE`,
  `SUBQ_API_BASE`), плюс `OPENCODE_URL`/`OPENCODE_PASSWORD` и
  `SUBQ_PROXY_URL` (по умолчанию `http://vpn:8080`, используется только для SubQ).
  Опционально `OPENCODE_WORKDIR` (по умолчанию `/workspace` — рабочая
  директория одноразовых сессий OpenCode).
- `fastapi` получает `LLM_GATEWAY_URL=http://llm_gateway:8080/v1` — все вызовы
  `stream_chat` идут через шлюз; модель `deepseek-v4.1-flash-free` (DeepSeek Free)
  доступна в переключателе админки.

## Почему одноразовая сессия OpenCode, а не `generate/text`

18.12.2026 выяснилось, что бесплатная модель `deepseek-v4.1-flash-free` на
тарифе OpenCode:

- через stateless `POST /api/experimental/generate/text` возвращает
  `FreeUsageLimitError` (HTTP 429, в терминах OpenCode —
  `provider.free-limit`);
- через `POST /api/session/{id}/prompt` без разрешённых инструментов (все
  permissions `deny`) возвращает ту же ошибку;
- работает в агентной сессии, где разрешён хотя бы один безвредный инструмент
  (например, `read`). Это касается и прямых вызовов OpenCode, и сессий T3 Code.

Поэтому шлюз для `opencode/*` создаёт **одноразовую сессию** OpenCode:

1. `POST /api/session`: агент `gateway`, модель из запроса, рабочая директория
   `OPENCODE_WORKDIR` (`/workspace`), permissions: `*`/`*` — `deny`,
   `read`/`/workspace/**` — `allow`.
2. `POST /api/session/{id}/prompt`: один пользовательский `prompt` — шлюз
   собирает `system` + всю историю `messages` в текст (`### System`,
   `### User`, `### Assistant`).
3. Шлюз опрашивает `GET /api/session/{id}/message` до финального ответа
   ассистента (если модель вызвала разрешённый `read`, ждёт следующий ответ)
   и в `finally` удаляет сессию.

Что это означает по контексту и безопасности:

- история не переиспользуется — каждая сессия новая и удаляется после ответа;
- проектного контекста нет: `/workspace` пустая, `AGENTS.md`/`CLAUDE.md` не
  подхватываются; `opencode.json` задаёт агенту `gateway` короткий system
  prompt «You are a text assistant. Reply with plain text only.»;
- инструменты фактически отключены: разрешён только `read` внутри
  `/workspace` (там нет файлов), `bash`/`write`/`edit`/`webfetch` и всё
  остальное запрещено;
- OpenCode всё же добавляет свой служебный harness (system prompt агента,
  описание инструментов) — это неизбежная плата за бесплатный тариф. В
  `LLM_INSTRUCTIONS.md` это описано для потребителей шлюза.

Ограничения маршрута:

- поддерживается **только текст**; сообщения с `image_url`/файлами возвращают
  `400 unsupported_content`;
- `temperature` игнорируется (сессия OpenCode его не принимает);
  `reasoning_effort` (`low`/`high`/`max`; `medium` → `high`) передаётся как
  `variant` модели;
- истинного токен-стриминга у `opencode/*` нет: шлюз ждёт полный ответ и отдаёт
  его клиенту корректным OpenAI-совместимым SSE одним `delta`-чанком.
  У `zai/*` и `subq/*` стриминг настоящий;
- если OpenCode вернул ошибку провайдера (в т.ч. `provider.free-limit`), шлюз
  отдаёт `429` с `error.type="rate_limit_error"`, `error.code="rate_limit"` и
  `Retry-After` из `retryAfterMs`; временная сессия всё равно удаляется.

## Деплой (после согласования с владельцем!)

1. Правки car-ai (`nginx_ssl/conf/service_car.conf` и его монтирование +
   `/home/deploy/car-ai/landing` в `docker-compose.prod.yml`) перенесены в
   репозиторий 16.12.2026, поэтому `rsync --delete` при деплое их больше не
   сносит. При ручных правках на сервере — не забывайте переносить их в
   репозиторий.
2. В `/home/deploy/libera_cv/cv-backend/.env` должен быть
   `OPENCODE_PASSWORD` (`openssl rand -hex 32`). Ключи `ZAI_API_KEY`,
   `SUBQ_API_KEY` и их base URL там уже есть.
3. Собрать и поднять сервисы (штатный деплой `cv-backend`: merge в `master`
   запускает GitHub Actions → `deploy/deploy-backend.sh`, который собирает и
   поднимает `opencode`/`llm_gateway` до переключения `fastapi`). Вручную:

   ```bash
   cd /home/deploy/libera_cv/cv-backend
   docker compose -f docker-compose.prod.yml up -d --build opencode vpn llm_gateway fastapi
   ```

   `docker compose config -q` должен проходить без ошибок.
4. Проверить:

   ```bash
   docker compose -f docker-compose.prod.yml ps
   docker logs --tail=50 libera_llm_opencode
   docker logs --tail=50 libera_llm_vpn
   docker logs --tail=50 libera_llm_gateway
   docker exec libera_llm_gateway python -c \
     "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=5).read().decode())"
   ```

   Бесплатная модель на VPS имеет отдельный IP-лимит OpenCode; локально на Mac
   лимит может быть уже исчерпан (это не показатель для VPS).

## Локальная проверка шлюза (без Docker)

```bash
cd llm_stack/gateway
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
OPENCODE_URL=http://127.0.0.1:62200 OPENCODE_PASSWORD=testpass123 \
ZAI_API_BASE=http://127.0.0.1:62250/v1 ZAI_API_KEY=sk-test \
uvicorn app:app --host 127.0.0.1 --port 18080
```

Юнит-тесты шлюза и интеграции cv-backend:

```bash
cd ../..   # cv-backend
.venv/bin/pytest tests/test_llm_gateway.py tests/test_llm_settings.py -q
```

## Эксплуатация и ограничения

- Обновление OpenCode: поднять версию в `llm_stack/opencode/Dockerfile`
  (`--version <x.y.z>`), затем `docker compose ... up -d --build opencode`.
  После обновления проверить, что `opencode/*` работает через одноразовую
  сессию агента `gateway` с `read` только в `/workspace` и не требует
  `generate/text` (если OpenCode изменит условия бесплатного тарифа — правка
  в `_call_opencode`).
- Бесплатная модель: лимиты/условия OpenCode могут меняться; при 429 шлюз
  возвращает ошибку с `Retry-After`, а `interactive-cv` деградирует по своему
  обычному механизму.
- SubQ доступен только через `vpn` (Hysteria 2). Если прокси лежит, `subq/*`
  вернёт ошибку, остальные модели продолжат работать. Проверка прокси:

  ```bash
  docker exec libera_llm_gateway python -c \
    "import httpx; print(httpx.Client(proxy='http://vpn:8080', timeout=30).get('https://api.subq.ai/v1/models').status_code)"
  ```
- Тома OpenCode (`libera_llm_opencode_data`, `libera_llm_opencode_state`)
  переживают пересоздание контейнера; их можно удалить для чистого старта
  (сессии/кеш каталога моделей).
- Секреты — только в `.env` на сервере; в git и логи не попадают.
