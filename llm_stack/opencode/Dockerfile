# OpenCode server для llm-шлюза VPS.
# Бинарь ставится официальным установщиком с фиксированной версией (2.5.1 —
# та же, что проверена на Mac в T3 Code). Версию поднимать осознанно.
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/root \
    PATH=/root/.opencode/bin:${PATH} \
    XDG_CONFIG_HOME=/config \
    XDG_DATA_HOME=/data \
    XDG_STATE_HOME=/state

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tar gzip libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://opencode.ai/v2/install \
    | bash -s -- --version 2.5.1 --no-modify-path \
    && opencode --version

# Пустая рабочая директория: OpenCode не должен подхватывать AGENTS.md/CLAUDE.md
# и прочий контекст проекта (сервис используется как stateless-генератор текста).
WORKDIR /workspace
RUN mkdir -p /workspace /config/opencode /data /state

EXPOSE 4096

CMD ["opencode", "serve", "--hostname=0.0.0.0", "--port=4096"]
