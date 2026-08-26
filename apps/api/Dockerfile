# syntax=docker/dockerfile:1
#
# Python 3.13, not 3.14: Celery 5.6.3 does not declare 3.14 support and Celery is
# the binding constraint for this backend (ARCHITECTURE §3.4).

FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/usr/local

# uv is copied from its own distroless image rather than pip-installed, so the
# builder's version is pinned by digest along with everything else.
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /uvx /bin/

WORKDIR /app

# Manifest + lockfile first: this layer is cached until a dependency actually
# changes, so an ordinary source edit does not re-resolve the graph.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

COPY alembic.ini ./
COPY alembic ./alembic
COPY src ./src

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

EXPOSE 8000

CMD ["uvicorn", "chase.main:app", "--host", "0.0.0.0", "--port", "8000"]
