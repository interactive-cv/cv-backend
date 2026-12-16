# llm_stack — OpenCode + LLM-шлюз для pet-проектов VPS

Инфраструктура общего доступа к LLM для проектов на VPS `libera.pro`:
один экземпляр OpenCode server (бесплатная `opencode/deepseek-v4.1-flash-free`)
и тонкий OpenAI-совместимый шлюз, который маршрутизирует:

- `opencode/*` → `opencode serve` (stateless `generate/text`, без harness-контекста);
- `zai/*`, `subq/*` → напрямую в API провайдеров по ключам из `.env`.
  SubQ блокирует запросы из РФ (403), а VPN на VPS нет — маршруты `subq/*`
  с сервера не работают (см. `LLM_INSTRUCTIONS.md`).

Инструкция для LLM/ассистентов других проектов:
[`LLM_INSTRUCTIONS.md`](LLM_INSTRUCTIONS.md).

## Состав

```
llm_stack/
├── opencode/
│   ├── Dockerfile        # debian:bookworm-slim + opencode 2.5.1 (официальный установщик)
│   └── opencode.json     # провайдеры zai/subq + страховочный агент gateway (deny all)
├── gateway/
│   ├── Dockerfile        # python:3.12-slim + FastAPI/uvicorn/httpx, non-root
│   ├── requirements.txt
│   └── app.py            # /v1/models, /v1/chat/completions, /healthz
└── README.md
```

Сервисы `opencode` и `llm_gateway` добавлены в `docker-compose.prod.yml`
(сеть `internal`, порты наружу не публикуются):

- `opencode` (`libera_llm_opencode`) — `http://opencode:4096`, Basic auth
  `opencode:<OPENCODE_PASSWORD>`, рабочая директория `/workspace` пустая,
  тома `libera_llm_opencode_data` (`/data`) и `libera_llm_opencode_state`
  (`/state`), конфиг bind-mount `llm_stack/opencode/opencode.json` → `/config/opencode/opencode.json:ro`.
- `llm_gateway` (`libera_llm_gateway`) — `http://llm_gateway:8080/v1`,
  `env_file: .env` (ключи `ZAI_API_KEY`, `SUBQ_API_KEY`, `ZAI_API_BASE`,
  `SUBQ_API_BASE`), плюс `OPENCODE_URL`/`OPENCODE_PASSWORD`.
- `fastapi` получает `LLM_GATEWAY_URL=http://llm_gateway:8080/v1` — все вызовы
  `stream_chat` идут через шлюз; модель `deepseek-v4.1-flash-free` (DeepSeek Free)
  доступна в переключателе админки.

## Почему `generate/text`, а не сессии OpenCode

Проверено на mock OpenAI-совместимом провайдере:

- `POST /api/experimental/generate/text` отправляет провайдеру только
  `model`, `messages=[{role:"user", content:"<prompt>"}]`, `stream` и
  (при указании `variant`) `reasoning_effort`. Без system prompt, tools,
  `AGENTS.md`, истории сессии.
- `POST /api/session/{id}/prompt` — агентный harness: добавляет system prompt
  агента, блок `# Your Model`, инструкции из `AGENTS.md` рабочей директории,
  инструменты и историю. Поэтому шлюз этот путь не использует.

Плата за чистоту — отсутствие истинного токен-стриминга у бесплатного маршрута:
`generate/text` возвращает ответ целиком, шлюз отдаёт его клиенту в формате
OpenAI SSE одним чанком. У `zai/*` и `subq/*` стриминг настоящий.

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
   docker compose -f docker-compose.prod.yml up -d --build opencode llm_gateway fastapi
   ```

   `docker compose config -q` должен проходить без ошибок.
4. Проверить:

   ```bash
   docker compose -f docker-compose.prod.yml ps
   docker logs --tail=50 libera_llm_opencode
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
  Проверить, что `generate/text` по-прежнему не добавляет контекст.
- Бесплатная модель: лимиты/условия OpenCode могут меняться; при 429 шлюз
  возвращает ошибку, а `interactive-cv` деградирует по своему обычному
  механизму.
- Тома OpenCode (`libera_llm_opencode_data`, `libera_llm_opencode_state`)
  переживают пересоздание контейнера; их можно удалить для чистого старта
  (сессии/кеш каталога моделей).
- Секреты — только в `.env` на сервере; в git и логи не попадают.
