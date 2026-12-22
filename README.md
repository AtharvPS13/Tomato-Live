# Tomato Live

Food delivery dispatch and tracking backend. The API supports account login,
role checks and evaluation actors. The queue worker handles health probes.

## Run locally

Install Docker with Compose v2. Run this in Bash to generate the database
passwords and a separate JWT signing key on first setup. If you already have
a `.env`, set `JWT_SECRET` to the output of `openssl rand -hex 32` in that file.

```bash
test -e .env || (
  umask 077
  echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env
  echo "POSTGRES_ADMIN_PASSWORD=$(openssl rand -hex 24)" >> .env
  echo "JWT_SECRET=$(openssl rand -hex 32)" >> .env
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

Readiness checks PostGIS, the queue, accounts and rider slots. The worker check
submits a probe and waits up to five seconds for another process to claim it.

For local metrics, run `docker compose --profile monitoring up -d` and open
[Prometheus](http://localhost:9090/targets). The proxy blocks `/metrics`.

Stop with `docker compose --profile monitoring down`. This preserves the database.

## Authentication

Create accounts from the server console. The command prompts for a password
of at least 12 characters. Roles are `customer`, `restaurant`, `rider` and `admin`.

```bash
docker compose exec api python -m tomato.accounts admin local-admin
docker compose exec api python -m tomato.accounts rider local-rider --capacity 2
```

In [/docs](http://localhost:8080/docs), call `POST /api/auth/login` with your
`username` and `password`. Paste the returned `access_token` into **Authorize**.
Tokens last one hour. Other clients send `Authorization: Bearer <token>`.

- `GET /api/auth/me` returns your ID and role.
- `GET /api/actors/{actor_id}` allows the owner or an admin to read that identity.

Errors include `error.code`, `error.message` and `error.request_id`. Missing or
invalid credentials return 401, denied access returns 403 and invalid input
returns 422.

## Evaluation actors

Only enable this on an isolated test database. Set `ENABLE_EVAL=true` in
`.env` and run `docker compose up -d api`. Anyone with access to the enabled
endpoint can create test actors.

```bash
curl http://localhost:8080/api/eval/actors -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":18.52,"lng":73.86},"rider_capacity":2}'
```

Each group accepts 0 to 1,000 actors. All start at the supplied point. Each
entry in `riders`, `restaurants` and `customers` has an `id` and a bearer `token`.
Riders also have `capacity` (1 to 20). Admins are console-only.

To disable evaluation, set `ENABLE_EVAL=false` in `.env` and run
`docker compose up -d api` again. A plain `docker compose restart` keeps the old
environment. With evaluation off (the default), the route returns 404, disappears
from `/docs` and the API rejects evaluation tokens.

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
