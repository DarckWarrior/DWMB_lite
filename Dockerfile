# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    APP_ENV=production \
    MEDIA_DIR=/data/media

WORKDIR /app

# Зависимости и исходники. Lock-файл фиксирует версии пакетов.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./

RUN uv sync --frozen --no-dev

# Непривилегированный пользователь; каталог /data/media наследует владельца
# при первом монтировании именованного тома.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser \
    && mkdir -p /data/media \
    && chown -R appuser:appuser /app /data/media

ENV PATH="/app/.venv/bin:$PATH"

USER appuser

EXPOSE 8000

CMD ["uvicorn", "dwmb.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
