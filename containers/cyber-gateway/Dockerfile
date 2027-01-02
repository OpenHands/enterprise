# The scope gateway of Cyber (server/cyber/gateway): the only way out of a
# security test's sandbox. It is the app's own code with one more dependency
# group, run as its own process.
#
# Build from the repository root:
#   docker build -f containers/cyber-gateway/Dockerfile -t openhands-cyber-gateway .
FROM python:3.13.17-slim-trixie AS base

FROM base AS builder

WORKDIR /app

# The uv version that generated uv.lock (see containers/app/Dockerfile).
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /bin/

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_CACHE_DIR=/tmp/uv_cache

RUN apt-get update -y \
    && apt-get install -y --no-install-recommends build-essential git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --group cyber-gateway && rm -rf $UV_CACHE_DIR

FROM base

WORKDIR /app

RUN useradd --uid 42421 --create-home gateway

ENV VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app

COPY --from=builder /app/.venv /app/.venv
COPY ./openhands ./openhands
COPY ./server ./server
COPY ./storage ./storage
COPY ./integrations ./integrations
COPY ./sync ./sync
COPY ./analytics ./analytics
COPY ./utils ./utils
COPY pyproject.toml ./

USER gateway
EXPOSE 8080
CMD ["python", "-m", "server.cyber.gateway"]
