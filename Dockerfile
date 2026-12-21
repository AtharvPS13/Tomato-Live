FROM python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache
COPY alembic.ini ./
COPY migrations migrations
COPY tomato tomato

FROM base AS checks
RUN uv sync --locked --no-install-project --no-cache
COPY tests tests
CMD ["python", "-m", "pytest", "-q"]

FROM base AS runtime
USER 10001:10001
CMD ["uvicorn", "tomato.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
