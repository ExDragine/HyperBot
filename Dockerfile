# syntax=docker/dockerfile:1.7

ARG PYTHON_VERSION=3.14
ARG PLAYWRIGHT_VERSION=1.61.0

FROM node:24-bookworm-slim AS markdown-assets

WORKDIR /build
COPY renderer/package.json renderer/package-lock.json ./renderer/
RUN npm ci --prefix renderer
COPY renderer ./renderer
RUN npm run build --prefix renderer

FROM python:${PYTHON_VERSION}-slim-bookworm AS base

COPY --from=docker.io/astral/uv:0.11.28 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    PATH="/app/.venv/bin:${PATH}" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-noto-cjk git nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system hyperbot \
    && useradd --system --gid hyperbot --home-dir /app --shell /usr/sbin/nologin hyperbot

WORKDIR /app

FROM base AS dependencies

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock .python-version ./
COPY packages/hyperbot/pyproject.toml packages/hyperbot/README.md ./packages/hyperbot/
COPY packages/hyperbot/src ./packages/hyperbot/src
RUN uv sync --locked --no-dev --no-install-project

FROM base AS runtime-system

ARG PLAYWRIGHT_VERSION
RUN uvx --from "playwright==${PLAYWRIGHT_VERSION}" playwright install --with-deps --only-shell chromium \
    && rm -rf /root/.cache/uv \
    && mkdir -p /app/cache /ms-playwright \
    && chown -R hyperbot:hyperbot /app /ms-playwright

COPY --chown=hyperbot:hyperbot . /app
COPY --from=markdown-assets --chown=hyperbot:hyperbot /build/templates/markdown_assets /app/templates/markdown_assets

USER hyperbot

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/dashboard/', timeout=5).close()"]

ENTRYPOINT ["nb", "run"]

FROM runtime-system AS runtime

COPY --from=dependencies --chown=hyperbot:hyperbot /app/.venv /app/.venv

# Kept as a compatibility target: content-check dependencies are now part of
# the regular project environment.
FROM runtime AS runtime-content-check

# Keep the lightweight image as the default target for `docker build .`.
FROM runtime AS default
