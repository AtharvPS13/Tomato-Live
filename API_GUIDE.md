# API and testing guide

[Project README](README.md) · [Local setup](README.md#run-locally) · [Architecture](ARCHITECTURE.md)

This guide covers the authenticated API, test hooks, feature flags and reproducible verification. Start the local backend using the README before running these examples.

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

### Optional request limits

Set `ENABLE_RATE_LIMITS=true` and recreate the API with
`docker compose up -d --wait api`. Set it back to `false` (the default)
and repeat the command to disable limits. On a fresh local stack, try
eleven attempts from one address in less than six seconds.

```bash
for i in {1..11}; do
  curl -si http://127.0.0.1:8080/api/auth/login -H 'Content-Type: application/json' \
    -d '{"username":"absent","password":"incorrect"}'
done
```

The first ten invalid logins return 401. The next returns 429 with
`error.code=TOO_MANY_REQUESTS` and a positive `Retry-After` in whole seconds.
Login allows ten requests per peer, with a separate bucket for each public demo alias.
Support allows five per customer across
orders and tokens. Each earns one request every six seconds. Restarting the
single API process clears both budgets. Keep Caddy as the direct ingress.
Other endpoints, including GPS, payments and evaluation, have no such limit.

## Evaluation actors

Only enable this on an isolated test database. Set `ENABLE_EVAL=true` in
`.env` and run `docker compose up -d api worker`. Anyone with access to the enabled
endpoint can create test actors.

```bash
curl http://localhost:8080/api/eval/actors -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":18.52,"lng":73.86},"rider_capacity":2}'
```

Each group accepts 0 to 1,000 actors. All start at the supplied point. Each
entry in `riders`, `restaurants` and `customers` has an `id` and a bearer `token`.
Riders also have `capacity` (1 to 20). Admins are console-only.

On a shared synthetic demo and judging service, also set `ENABLE_JUDGING=true`
and provide a separate `EVAL_WEBHOOK_SECRET` on the API. The evaluator uses
distance matching and can mark an assigned, picked-up order delivered without
a demo handoff code. Set both flags on the worker as well.

To disable evaluation, set `ENABLE_JUDGING=false` and `ENABLE_EVAL=false` in `.env` and run
`docker compose up -d api worker` again. A plain `docker compose restart` keeps the old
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
returns 503. In judging mode sign evaluator requests with `EVAL_WEBHOOK_SECRET`.
A valid signature for the wrong order scope returns 404. The evaluator has its
own replay namespace. The API refuses missing or reused keys in judging mode.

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

A normal update returns 200. A sudden jump returns 202 with the last trusted
timestamp and revision. Send a fresh reading with the next sequence number
at the usual cadence. A nearby sample 2 to 15 seconds later confirms the
move. Until then, dispatch and tracking keep the previous position and its
original freshness deadline. A normal reading near the previous position
clears the pending jump.

Evaluation riders start at `near`. A rider needs a ping less than 60 seconds
old and a free slot. Dispatch ranks enabled riders within 3,000 metres of
the pickup by spherical distance, breaking ties by rider ID.

## Dispatch

The worker reserves one slot for 30 seconds when it offers a paid, ready order.
A rider with capacity two can hold two pending or assigned orders combined.
Send these requests with the rider's own token.

- `GET /api/riders/{id}/offers` returns
  `{"offers":[{"offer_id":"…","order_id":"…"}]}` or `{"offers":[]}`.
- `POST /api/riders/{id}/offers/{offer_id}/accept` takes no body.
  It returns the offer and order IDs. Repeating a successful acceptance
  while assigned returns the same IDs. Expired or revoked offers return 409.
- Use the order status API for pickup and delivery. Delivery or cancellation
  releases the slot. Loss of GPS after acceptance keeps the assignment.

Expired or offline pending offers go back to matching. The worker tries other
eligible riders before starting another round after a five-second cooldown.
When all slots are busy, orders stay `READY` and retry with backoff.

### Optional pickup time ranking

A nearby rider can take longer to reach the restaurant. For example, a rider
445 m away moving at 10 km/h has an estimated 200-second approach. A rider
667 m away at the usual 20 km/h takes about 150 seconds. With pickup time
ranking enabled, the second rider gets the first offer.

The worker uses recent GPS movement to estimate a slowdown. Two consecutive
slow samples are required. Missing or old samples use 20 km/h. Faster readings
give no extra advantage. This estimate has no live road traffic or route data.
It makes no external calls and adds no location history.

Apply migration `0015`, set `ENABLE_PICKUP_ETA=true` in `.env` and run
`docker compose up -d --build --wait worker`. To restore nearest-first matching,
set it to `false` and recreate the worker. The database can stay on `0015`.
For shared slowdowns apply schema 0016 and enable `ENABLE_FLEET_TRAFFIC=true`
on the API and worker. This includes individual pickup-time scoring. Tracking
adds `traffic_adjusted: true` only when the estimate increases. Support
reads the same ETA. No peer ID, cell or position is exposed. Select the
`traffic` profile in Release rehearsal for a disposable Actions benchmark.

See [the scoring rules](ARCHITECTURE.md#pickup-time-ranking) and
[the two-rider examples](tests/test_pickup_eta.py).

### Optional surge-aware retries

Apply migration `0011` when updating the stack. It adds a spatial index on
READY pickup points. Set `ENABLE_SURGE_WAKEUPS=true` and recreate the worker
with `docker compose up -d --wait worker`. Set it back to `false` (the default)
and repeat the command to restore pooled wakeups. The index can stay in place.

When riders come online or release slots, the worker advances delayed jobs
that can reach that capacity. It prioritizes older orders, limited alternatives
and local demand. The configured rider ranking still applies. To see
the difference, run the integration suite's `tests/test_surge.py` against a
disposable database. It compares two distant pickups with one slot each.
Use the paced and saturation profiles below to check both settings.

### Optional two-order route

Set `ENABLE_ROUTE_BATCHING=true` and run `docker compose up -d --wait api`.
Set it back to `false` and recreate the API to restore direct ETAs and
remove the route endpoint (404 by default).

```bash
curl -H "Authorization: Bearer $RIDER_TOKEN" \
  "http://127.0.0.1:8080/api/riders/$RIDER_ID/route"
```

Only that rider can read the result. Two compatible assignments at one
restaurant return a common `pickup` pin and two ordered `stops`, each with
`order_id` and estimated `added_minutes`. Delivery coordinates are available
only through the [private pin endpoint](#private-parcel-handoff). The pickup becomes
null once both orders are picked up. `outbound_metres` and `saved_metres`
compare the planned path with separate direct trips from the pickup.
For example, two stops 2 and 2.4 km away in the same direction give
about 2.4 km outbound and 2 km saved. The second stop adds one minute.

The route is guidance. Continue to pick up and deliver each order separately.
If either order ends or no pair qualifies, `stops` is empty and each active
order follows its direct estimate. The order stream and support expose only
the customer's own ETA. Route changes can refresh it without a new event ID.

## Live tracking

Only the customer who placed the order can open its event stream. Use an
HTTP client that supports bearer headers. Keep the token out of the URL.

```bash
curl -N -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  "http://localhost:8080/api/orders/$ORDER_ID/track"
```

The first event contains the current order. For example, after assignment
a customer might receive the following snapshot.

```text
id: 6
event: snapshot
data: {"order_id":"86516f9b-662e-419a-aed8-240dd53514f9","status":"READY","payment_status":"PAID","version":6,"assigned":true,"location":{"lat":18.52,"lng":73.86},"location_revision":9,"location_received_at":"2026-12-22T12:00:00+00:00","gps_stale":false,"eta_minutes":8,"eta_reason":null}

```

Save the last numeric event ID. Reconnect with the same URL and add
`-H "Last-Event-ID: 6"`. The server replays missed `milestone` events
in order, then sends a fresh snapshot. Each milestone has a version, kind
and occurrence time. An invalid cursor, a history gap or more than 64 missed
events produces a `reset` containing current state. Replace local state on reset.

An `update` has the same fields as a snapshot. A GPS change advances only
`location_revision`. Pending riders stay private. After 60 seconds without
a fix, `gps_stale` becomes true and the timestamp remains available, with
null location and ETA. Delivery and cancellation clear tracking data and
close the stream. Reconnect with a fresh token after expiry. If the first
read times out, the server returns 503. An open stream retries a failed
read twice before closing. Reconnect with backoff and the last event ID.

ETA starts at assignment and includes the approach, two minutes for handoff
and travel to the delivery pin. After pickup only the last leg remains.
`eta_reason` explains a missing estimate, for example `SEARCHING_FOR_RIDER`
or `STALE_GPS`. Estimates use distance and recent rider speed.

## Order support

Call `POST /api/support/ask` with the customer's bearer token and order ID.
The supported questions are “Where is my order?” and “Why is it late?”.
Capitalization, extra spaces and trailing punctuation are optional. The
trimmed question must contain 1 to 200 characters.

```bash
curl http://localhost:8080/api/support/ask \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" -H 'Content-Type: application/json' \
  -d "{\"order_id\":\"$ORDER_ID\",\"question\":\"Why is it late?\"}"
```

For example, a rider can lose GPS before the original delivery estimate.

```json
{
  "answer": "The rider has picked up your order. The rider's location is out of date, so there is no current ETA. I can't confirm a delay.",
  "status": "PICKED_UP",
  "eta_minutes": null,
  "gps_stale": true,
  "delay_code": "LOCATION_STALE",
  "delay_confirmed": null,
  "at_risk": false
}
```

A missing or foreign order returns 403. Invalid credentials return 401,
unsupported questions and malformed input return 422, and database failures
return 503. Replies use the same ETA and GPS policy as live tracking.

- A missed original delivery estimate sets `delay_confirmed` to true.
  False means the target has not been missed. Null means there is insufficient
  evidence. A later forecast alone can set `at_risk`.
- While searching, `NO_ELIGIBLE_RIDER` describes the last unsuccessful search.
  It takes priority over `OFFER_TIMEOUT`, which describes expired offers.
  After assignment, those attempts are history. `LOCATION_STALE` explains
  missing visibility and can coexist with an independently confirmed delay.
- Delivery uses the actual arrival time. Cancellation ends delay assessment.
  `UNKNOWN` means no specific cause is established. There is no prep deadline
  or traffic feed.

### Optional Gemini verification

With no key, support uses local tools. To verify the live integration on an
isolated stack, set `GEMINI_API_KEY` in `.env` and recreate the API with
`docker compose up -d --wait api`. The default `GEMINI_MODEL` is
`gemini-3.1-flash-lite`. Live requests may incur charges.

Check the following internal counters before and after asking both questions
for a known order. Each tool's success count must increase by one with no
increase in fallbacks. A missing series starts at zero.

```bash
docker compose exec -T api python -c 'from urllib.request import urlopen
for line in urlopen("http://localhost:8000/metrics"):
    if line.startswith((b"support_model_success_total", b"support_fallback_total")):
        print(line.decode().strip())'
```

## Development

Use Python 3.12 and uv for local checks.

```bash
uv sync --locked
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run python -m pytest -q
```

The local unit run can skip database tests. For the same mandatory PostGIS
suite as CI, use a disposable database with the regular worker in its default
evaluation-off mode. The checks container enables integration testing and
the race tests start their own evaluation workers.

```bash
export ENABLE_EVAL=false ENABLE_JUDGING=false GEMINI_API_KEY=''
docker compose up -d --build --wait
docker compose --profile test build checks
docker compose run --rm --no-deps checks sh -ec '
  ruff format --check .
  ruff check .
  mypy
  python -m pytest -q -p tests.require_integration
'
```

The pytest plugin fails on a missing `RUN_INTEGRATION=1`, an empty integration
selection or a skipped integration case, including a skipped fixture.
`tests/test_ci.py` checks the exit codes in separate pytest processes.
The support tests stub the Gemini network call and read real orders.
Dispatch tests wait for PostgreSQL to report blocked connections before
releasing the contested row. The reservation audit checks intervals from
offer creation up to, but excluding, release. An open interval still holds
capacity.

Use `uv sync --locked --group load` to install Locust. No model key or
payment credentials are needed for startup or tests.

### Tracking through Caddy

On a disposable stack with the regular checks image built, run the following
smoke test. It checks offer ownership, paid order reads, SSE replay,
movement, keyless support, terminal privacy and delivery. It then delivers
another order with the same capacity-one rider. Use fresh actors and a
fresh database for each run.

```bash
export ENABLE_EVAL=true GEMINI_API_KEY=''
export WEBHOOK_SECRET=$(openssl rand -hex 32)
docker compose up -d --build --wait
docker compose run --rm --no-deps -e ENABLE_EVAL -e WEBHOOK_SECRET checks \
  python -m tests.tracking_proxy --url http://proxy:8080
```

## Dispatch load test

Choose **Release rehearsal → submission** to exercise both workloads with the
judging settings in GitHub Actions. The simulator accepts `--orders 200` for G2
or `--orders 300` for the two-minute workload. The default is 300. Both use the
same arrival rate. The saturation profile always needs 300 orders.
**Backend → Run workflow** runs the original paced and saturation profiles.

For local runs, use a fresh disposable Compose project with port 8080 free.
The test simulates 100 moving riders and schedules 300 orders over two minutes.
New orders use a separate client from payment, preparation and delivery. The test records the
actual creation span, time to drain and p95 time from READY to first offer.
The paced run fails if stored-offer or rider HTTP receipt p95 reaches two seconds. The saturation run
reports the same metric separately because it deliberately holds all slots.
The simulator reads pending rider IDs to decide who polls. All offer data
and state changes go through the HTTP API. It checks the full reservation
history for overlaps, duplicate assignments, invalid slots, late or unpaid
accepts and unreleased capacity. Every tenth order has an SSE observer.
All observers must see sequential milestones and delivery without resets or
premature disconnects. Start with an empty actor table. The test leaves
its data for inspection.

```bash
export COMPOSE_PROJECT_NAME="tomato-paced-$(date +%s)"
export ENABLE_EVAL=true GEMINI_API_KEY='' WEBHOOK_SECRET=$(openssl rand -hex 32)
docker compose up -d --build --wait
docker compose --profile test build checks
docker compose run --rm --no-deps -e ENABLE_EVAL -e WEBHOOK_SECRET checks \
  python -m tests.dispatch_load --url http://proxy:8080
```

For a mix of approach speeds, set `ENABLE_PICKUP_ETA=true` and add `--slow-fleet` to the load command. Half the riders move at quarter speed. Compare with a new stack and the flag disabled.

To measure support traffic alongside the paced profile, add `--support-burst`
on a fresh stack with no Gemini key. This sends six bursts of 20 questions
and prints the 200 and 429 counts. Compare with the API flag off and on.
Any throttled delivery operation fails the run.

Add `--mixed` for distinct delivery pins along and opposite the same route.
The simulator queries riders with two assignments and reports formed pairs,
modeled distance saved and per-customer delay. It checks for a disabled
endpoint in control runs. Combine it with `--support-burst` to exercise both.

For the saturation test, stop the first stack and use a new project.
It holds 200 assignments, checks that 100 orders are waiting, releases
20 slots and drains the queue.

```bash
docker compose down
export COMPOSE_PROJECT_NAME="tomato-saturation-$(date +%s)"
docker compose up -d --build --wait
docker compose --profile test build checks
docker compose run --rm --no-deps -e ENABLE_EVAL -e WEBHOOK_SECRET checks \
  python -m tests.dispatch_load --url http://proxy:8080 --burst
docker compose down
```

Use the default disabled evaluation mode for the regular test suite so the
background worker leaves synthetic orders to the individual tests.

### Private parcel handoff

The kitchen writes only the parcel label shown on an accepted or ready
ticket. The same label appears on the customer's ticket and the accepted
rider job. Format the last 12 hexadecimal characters of the order UUID as
`TL-XXXX-XXXX-XXXX` in uppercase. This public reference grants no access.
If labels collide, match the full order ID in the app. Never write a
delivery confirmation code on the bag.

After confirming pickup, the assigned rider may call
`GET /api/riders/{rider_id}/assignments/{order_id}/pin`. The response
contains only the latitude and longitude supplied at checkout, for example
`{"lat":18.51,"lng":73.87}`. It is marked private and non-cacheable.
The server returns 403 for a different assignment, an unknown order, an
uncollected parcel or a released reservation. A two-stop plan never embeds
either pin. Fetch each separately when needed.

The app hides the point after one minute, when the tab becomes hidden,
when disconnected, or when the job leaves the screen. The point can still
identify a building. These controls limit disclosure and cannot erase
a location somebody has already seen.
