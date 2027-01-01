# syntax=docker/dockerfile:1.7

ARG PYTHON_VERSION=3.14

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
    && groupadd --gid 10001 hyperbot \
    && useradd --uid 10001 --gid hyperbot --home-dir /app --shell /usr/sbin/nologin hyperbot

WORKDIR /app

FROM base AS dependencies

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM base AS runtime-system

# Install the browser revision required by the exact Python package copied below.
RUN --mount=type=bind,from=dependencies,source=/app/.venv,target=/app/.venv \
    /app/.venv/bin/python -m playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /app/state /app/cache /ms-playwright \
    && chown hyperbot:hyperbot /app /app/state /app/cache \
    && chown -R hyperbot:hyperbot /ms-playwright

COPY --chown=hyperbot:hyperbot . /app
COPY --from=dependencies --chown=hyperbot:hyperbot /app/.venv /app/.venv
USER hyperbot
ENTRYPOINT ["nb", "run"]
