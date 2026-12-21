# Tomato Live

Food delivery dispatch and tracking backend. This first cut starts the API,
PostGIS and a separate queue worker. The worker only handles health probes.
Order and rider endpoints are still to come.

## Run locally

Install Docker with Compose v2. Copy `.env.example` to `.env` and fill in the
two database passwords. In a Bash shell you can generate both on first setup.

```bash
test -e .env || (
  umask 077
  echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
  echo "POSTGRES_ADMIN_PASSWORD=$(openssl rand -hex 24)" >> .env
)
docker compose up --build -d
docker compose ps
```

Open [the API docs](http://localhost:8080/docs). Caddy listens on loopback.
The first start initializes the database volume and runs Alembic. Keep the
same database passwords when restarting with that volume.

```bash
curl http://localhost:8080/health/live
curl http://localhost:8080/health/ready
docker compose exec worker python -m tomato.worker --check
```

The readiness check requires PostGIS and the queue table. The worker check
submits a probe and waits up to five seconds for another process to claim it.

For local metrics, run `docker compose --profile monitoring up -d` and open
[Prometheus](http://localhost:9090/targets). The proxy blocks `/metrics`.

Stop with `docker compose --profile monitoring down`. This preserves the database.

## Development

Use Python 3.12 and uv for local checks.

```bash
uv sync --locked
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run python -m pytest -q
```

Database tests are opt-in. With the stack running, run the full suite in Docker.

```bash
docker compose build checks
docker compose run --rm --no-deps checks
```

Use `uv sync --locked --group load` to install Locust. No model key or
payment credentials are needed for startup or tests.
