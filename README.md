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
docker compose exec api python -m tomato.accounts restaurant local-cafe --pickup 18.52 73.86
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

## Orders

Use a customer token and the ID of a restaurant with a pickup location.
The mock checkout accepts a positive integer total in minor units. The API
captures the restaurant pickup and the delivery pin when the order is placed.

```bash
curl http://localhost:8080/api/orders \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H "Idempotency-Key: basket-123" -H "Content-Type: application/json" \
  -d "{\"restaurant_id\":\"$RESTAURANT_ID\",\"delivery\":{\"lat\":18.51,\"lng\":73.87},\"total\":12900}"
```

Retrying with the same customer, key and input returns the original 201
response, even after a status change. Changing the input returns 409. Use
`GET /api/orders/{id}` for the current state. The customer, restaurant,
assigned rider and admins can read it.

Send `{"status":"READY"}` or another target to `POST /api/orders/{id}/status`.
The restaurant can move a paid order from `PLACED` to `ACCEPTED`, then to
`READY`. The same transaction queues dispatch. Only the assigned rider can
mark `PICKED_UP`, then `DELIVERED`. A slot stays occupied until delivery.

To cancel, send `{"status":"CANCELLED","reason":"Restaurant closed"}`.
The customer can cancel while `PLACED`. The restaurant or an admin can
cancel until pickup. Cancellation releases any live offer and flags paid
orders for reconciliation. Payment verification and matching are separate
from the status API.

## Payment webhook

Set `WEBHOOK_SECRET` in `.env` to a separate secret shared with the sender.
Apply it with `docker compose up -d api`. Without that secret the endpoint
returns 503. Keep any evaluator signing value on the isolated test deployment.

Send `POST /api/payments/webhook` with a JSON body like this one.

```json
{
  "id": "evt_123",
  "type": "payment.succeeded",
  "data": {"order_id": "9b068e53-3a38-4898-a796-11ef6dbfedc6", "amount": 12900}
}
```

Use the order ID returned at checkout and the exact total in minor units.
Sign the Unix timestamp in seconds, a dot and the original request bytes
with HMAC-SHA256. Send `X-Signature: t=<timestamp>,v1=<hex digest>`. Sign
and send the same bytes, including any spaces or trailing newline.
The body limit is 64 KiB (65,536 bytes). Larger requests return 413.

Invalid signatures and timestamps outside `WEBHOOK_TOLERANCE_SECONDS`
(default 300 seconds in either direction) return 401. An amount mismatch,
reused event ID or second confirmation for the same order returns 409.
Success changes payment to `PAID`. The restaurant must still accept the order.
A late payment on a cancelled order goes to reconciliation and leaves it cancelled.

## Rider location

Send `POST /api/riders/{id}/location` with the rider's bearer token and
`{"lat":18.52,"lng":73.86,"sequence":42}` every five seconds. The server
returns `received_at` and `revision` after commit. The optional sequence
must increase. Older or repeated numbers return 409 without refreshing GPS.
Without a sequence, the database uses receipt order.

Evaluation riders start at `near`. A rider needs a ping less than 60 seconds
old and a free slot. Dispatch ranks enabled riders within 3,000 metres of
the pickup by spherical distance, breaking ties by rider ID.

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
