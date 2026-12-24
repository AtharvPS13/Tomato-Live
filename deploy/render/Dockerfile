FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS python
FROM python AS deps
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export SSL_CERT_FILE=/run/secrets/proxy_ca; fi && \
    uv sync --locked --no-dev --group release --no-install-project --no-cache --compile-bytecode

FROM python AS release
WORKDIR /app
COPY --from=deps /app/.venv /app/.venv
COPY --from=caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0 /usr/bin/caddy /usr/local/bin/caddy
COPY --chmod=0444 deploy/render/Caddyfile deploy/render/launch.py ./
COPY --chmod=u=rwX,go=rX tomato tomato
ENV PATH="/app/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# Render mounts runtime secret files for group 1000.
USER 10001:1000
ENTRYPOINT ["python", "/app/launch.py"]
