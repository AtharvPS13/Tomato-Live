# Tomato Live

**A backend for real-time food delivery dispatch and order tracking.**

When food is ready, Tomato Live finds an available rider nearby, reserves a delivery slot, and sends an offer. Customers see the rider's progress and updated ETA while the kitchen and rider manage the same order. PostgreSQL enforces the assignment rules even when several workers compete for capacity.

[**API base URL**](https://tomato-live-api-stul.onrender.com/) · [**Live demo**](https://tomato-live-web.fake34811289.workers.dev/) · [**API reference / Swagger**](https://tomato-live-api-stul.onrender.com/docs) · [**Architecture**](ARCHITECTURE.md) · [**AI usage log**](AI_USAGE.md)

[![Backend CI](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/ci.yml)
[![Frontend CI](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/frontend.yml/badge.svg?branch=main)](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/frontend.yml)

[![Tomato Live tracking replay: the current rider position, ETA, order progress and support controls](docs/images/tracking-replay.jpg)](https://tomato-live-web.fake34811289.workers.dev/)

*The built-in sample replay uses a sanitized synthetic order. Play it, simulate signal loss, or jump to delivery without signing in. The authenticated demo uses the deployed API.*

## Contents

- [Walkthrough](#walkthrough)
- [Architecture at a glance](#architecture-at-a-glance)
- [Feature status](#feature-status)
- [Run locally](#run-locally)
- [API and evaluator setup](#api-and-evaluator-setup)
- [Testing and performance](#testing-and-performance)
  - [Submission rehearsal](#submission-rehearsal)
  - [Earlier traffic benchmark](#earlier-traffic-benchmark)
- [Deployment](#deployment)
- [Project layout and documentation](#project-layout-and-documentation)

## Walkthrough

**API for judging** · [https://tomato-live-api-stul.onrender.com](https://tomato-live-api-stul.onrender.com/) · [API contract](API_GUIDE.md) · [Verified live delivery](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51914701934) · [Load results](#submission-rehearsal)

**1. Explore the sample.** Open the [live demo](https://tomato-live-web.fake34811289.workers.dev/). Select **Play** to follow an order from placement to delivery. Select **Show signal loss** to see the stale-location treatment and **Restore signal** to recover.

**2. Try an end-to-end delivery.** Open the sign-in screen in three browser windows. These shared test accounts are available when the demo store is enabled.

| Role | Username | Password |
| --- | --- | --- |
| Customer | `customer` | `1234` |
| Kitchen (Tawa House) | `restaurant` | `1234` |
| Rider | `rider` | `1234` |

1. **Customer:** select Tawa House, add dishes, place the order and choose **Payment done**.
2. **Kitchen:** open the new ticket and accept it. Wait until the rider is online, then select **Mark ready**.
3. **Rider:** select **Go online**, keep the window visible, accept the incoming offer within 30 seconds, confirm pickup, enter the customer's delivery confirmation code if required, and mark delivered.
4. **Customer:** follow the order on the tracking screen, ask about its status or delay, reveal the delivery confirmation code after pickup if enabled, and revisit the receipt.

[Full web walkthrough and all kitchen logins](web/README.md#try-the-complete-ordering-demo)

The shared demo uses simulated payments and rider movement. Use only synthetic orders. Regular accounts require verified signed payment events and stronger passwords.

[Private parcels](API_GUIDE.md#private-parcel-handoff) use a matching label for the kitchen, rider and customer. The rider can reveal the fixed delivery point after collecting that parcel. The label contains no name, address or phone number.

Optional [private delivery confirmation](docs/DELIVERY_CONFIRMATION.md) lets the customer share a handoff code without revealing contact details.

## Architecture at a glance

```mermaid
flowchart TD
    UI["Web client / API evaluator"] -->|HTTPS| Caddy["Caddy"]
    Mock["Signed payment sender"] -->|Webhook| Caddy
    Caddy --> API["FastAPI"]
    API -->|Order writes, GPS, queries| DB[("PostgreSQL + PostGIS")]
    W["Async dispatch worker"] -->|Claim queue, reserve slots| DB
    DB -.->|Committed notifications| API
    API -->|SSE via Caddy| UI
    API -.->|Optional tool selection| AI["Gemini"]
```

| Component | Technology | Role |
| --- | --- | --- |
| API | Python 3.12, FastAPI, Pydantic | JWT access, orders, GPS, payments and support |
| Storage and queue | PostgreSQL 17, PostGIS, Alembic | Atomic state, spatial search, durable dispatch work |
| Realtime | Server-sent events, LISTEN/NOTIFY | Committed order updates and live ETA |
| Dispatch | Async Python worker, PostgreSQL row locks | Nearest available rider, retries and capacity |
| Web | React, TypeScript, Vite | Customer, kitchen and rider views |
| Deployment | Docker, Caddy, Render, Supabase, Cloudflare Workers | Independently hosted web client, backend and database |

Read [ARCHITECTURE.md](ARCHITECTURE.md) for the order lifecycle, concurrency guarantees, data model, scaling decisions and failure recovery.

## Feature status

All items below have implementations in the repository. Optional features are controlled by environment variables and require qualification on the deployed stack.

| Requirement | Implementation | Evidence |
| --- | --- | --- |
| M1 · Authentication | JWT roles, ownership and validation | [Auth tests](tests/test_auth.py) |
| M2 · Orders | State machine, cancellation, idempotent creation | [Order tests](tests/test_orders.py) |
| M3 · Rider location | Geographic index, latest GPS fix, offline after 60 seconds | [Location tests](tests/test_riders.py) |
| M4 · Dispatch | Async nearest-rider matching, 30-second offers, capacity reservations | [Race tests](tests/test_dispatch.py) |
| M5 · Tracking | SSE replay, freshness, updating ETA | [Tracking tests](tests/test_tracking.py) |
| M6 · Payments | Signature, timestamp, amount and replay checks | [Payment tests](tests/test_payments.py) |
| M7 · AI support | Grounded order and delay tools, optional Gemini, local fallbacks | [Support tests](tests/test_support.py) |
| G1 · Race testing | Concurrent workers, expiry and acceptance races | [Integration CI](.github/workflows/ci.yml) |
| G2 · Simulator | 100 moving riders, 200 orders for G2 and 300 over 120 seconds for the load benchmark | [Load driver](tests/dispatch_load.py) |

### Bonus features

| Feature | Enable with | How it works |
| --- | --- | --- |
| Two-order batching | `ENABLE_ROUTE_BATCHING=true` | Suggests compatible drops from one kitchen, with savings and detour limits. [Tests](tests/test_routes.py) |
| Surge-aware dispatch | `ENABLE_SURGE_WAKEUPS=true` | Advances waiting jobs by age, nearby capacity and demand. Final reservation keeps the normal safety rules. [Tests](tests/test_surge.py) |
| Rate limiting | `ENABLE_RATE_LIMITS=true` | Bounded login and support budgets with HTTP 429 and retry hints. [Tests](tests/test_rate_limits.py) |

The default switches are off. Set the relevant values in `.env` and recreate the affected services. See [configuration](.env.example) and [release qualification](deploy/README.md).

### Additional features

| Feature | Configuration | Implementation |
| --- | --- | --- |
| Fleet traffic for matching and ETA | `ENABLE_FLEET_TRAFFIC=true` (worker and API), schema 0016 | [How slowdowns affect delivery](ARCHITECTURE.md#fleet-traffic) · [Traffic tests](tests/test_fleet_traffic.py). Uses recent fleet motion, including simulated GPS in the demo. |
| GPS-based pickup-time ranking | `ENABLE_PICKUP_ETA=true` (worker), schema 0015 | [Pickup ranking guide](API_GUIDE.md#optional-pickup-time-ranking), [qualification evidence](https://github.com/AtharvPS13/Tomato-Live/pull/33). Estimates approach time from recent reliable GPS fixes, not live traffic. |
| Private delivery confirmation | `ENABLE_HANDOFF_CODE=true` (API) | [Customer/rider walkthrough](docs/DELIVERY_CONFIRMATION.md), [integration tests](tests/test_handoff.py). Only the customer sees an order-specific code after pickup. |
| Dispatch health | Admin bearer token | [Operator API](docs/DISPATCH_HEALTH.md), [integration tests](tests/test_operations.py). Scope-isolated counters for online supply, reservations and queue pressure. |

Optional features default to off. In judging mode the demo keeps its traffic ranking and handoff code while evaluation orders use nearest-rider selection and standard delivery.

## Run locally

**Requirements:** Docker with Compose v2, Bash, and Node 24.22.3 with npm for the optional web client. From the repository root, create a private environment file on first run.

```bash
test -e .env || (
  umask 077
  printf 'POSTGRES_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env
  printf 'POSTGRES_ADMIN_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> .env
  printf 'JWT_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
  printf 'WEBHOOK_SECRET=%s\n' "$(openssl rand -hex 32)" >> .env
)
docker compose up -d --build --wait
```

All environment names and optional settings are listed in [`.env.example`](.env.example). Keep the generated database passwords when reusing the database volume.

| Endpoint | Local URL |
| --- | --- |
| API docs | [localhost:8080/docs](http://localhost:8080/docs) |
| API readiness | [localhost:8080/health/ready](http://localhost:8080/health/ready) |
| Web client | [localhost:5173](http://localhost:5173/) |

For the **local browser demo**, add the following settings to the disposable stack's `.env`.

```dotenv
ENABLE_DEMO_STORE=true
ENABLE_EVAL=false
WEB_ORIGINS=http://localhost:5173
```

Then recreate the backend and start the web client.

```bash
docker compose up -d --build --wait
cd web
npm ci
npm run dev
```

Use the logins in the [walkthrough](#walkthrough). For regular account provisioning, see [authentication](API_GUIDE.md#authentication). To verify the worker from the repository root, run `docker compose exec worker python -m tomato.worker --check`. Stop with `docker compose down` without deleting the database volume.

## API and evaluator setup

The backend exposes OpenAPI at `/docs`. All protected requests use the appropriate actor's JWT. The [API guide](API_GUIDE.md) includes request examples, response contracts, error handling and test payment signing.

| Method and path | Purpose |
| --- | --- |
| `POST /api/auth/login` | Obtain a role-scoped token |
| `POST /api/orders` | Place an order with `Idempotency-Key` |
| `POST /api/orders/{id}/status` | Advance or cancel an order |
| `GET /api/orders/{id}` | Retrieve an authorized order, including ID, status and total |
| `POST /api/riders/{id}/location` | Report a latitude/longitude fix |
| `GET /api/riders/{id}/offers` | Read the rider's own outstanding offers |
| `POST /api/riders/{id}/offers/{offerId}/accept` | Claim the offered slot |
| `GET /api/orders/{id}/track` | Subscribe via SSE |
| `POST /api/payments/webhook` | Verify and record a signed mock payment |
| `GET /api/orders/{id}/handoff` | Reveal the private code after pickup (if enabled) |
| `GET /api/admin/dispatch-health` | Inspect aggregate live dispatch diagnostics (admin only) |
| `POST /api/support/ask` | Ask about an owned order or a delay |
| `POST /api/eval/actors` | Create synthetic actors when evaluation mode is enabled |

Use the **[backend origin](https://tomato-live-api-stul.onrender.com/)** for the API. The web client is a separate demo. On the free host, allow time for startup and check [readiness](https://tomato-live-api-stul.onrender.com/health/ready) before beginning a timed run.

For an isolated synthetic judging deployment, set `ENABLE_EVAL=true` and `ENABLE_JUDGING=true` on both processes. Set `EVAL_WEBHOOK_SECRET` on the API to the supplied test value. Keep `JWT_SECRET` and `WEBHOOK_SECRET` private and distinct. The [release guide](deploy/README.md#judging-release) covers deployment and rollback. Never attach real accounts or payment providers to this public test service.

| Behavior | Evaluator | Interactive demo |
| --- | --- | --- |
| Identity | Tokens from the actor endpoint | Shared demo logins |
| Payment | Signed test webhook for an evaluation order | Customer confirms a demo basket |
| Matching | Nearest eligible rider with a free slot | Optional traffic-aware ranking |
| Final status | Assigned rider sends `{"status":"DELIVERED"}` after pickup | Handoff code required when enabled |
| Support | Authenticated order and delay tools | Same tools for the demo customer's own orders |

See the [joint deployment tests](tests/test_judging.py). The optional Gemini adapter requires a configured key. With no key, the server runs the order tools directly.

```bash
curl -X POST http://localhost:8080/api/eval/actors \
  -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":18.52,"lng":73.86},"rider_capacity":2}'
```

The hook returns actors with IDs and tokens, plus rider capacity. Use the required signed webhook to pay the order before marking it ready. Ping each rider every five seconds. See [actor setup](API_GUIDE.md#evaluation-actors), [payment signing](API_GUIDE.md#payment-webhook) and [dispatch](API_GUIDE.md#dispatch).

## Testing and performance

Operators can inspect current supply, slot usage and queue pressure through the [dispatch health API](docs/DISPATCH_HEALTH.md).

[GitHub Actions](https://github.com/AtharvPS13/Tomato-Live/actions) runs linting, type checking, PostGIS integration tests and proxy/worker smoke tests. Web changes also run frontend linting, type checking, unit and browser tests.

Run the backend checks on a clean disposable Compose stack with evaluation disabled. Keep the regular worker active; individual race tests start their own isolated evaluation workers.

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

| Scenario | Acceptance criteria |
| --- | --- |
| Paced dispatch | 100 riders, 300 orders scheduled over 120 seconds, five-second GPS cadence, stored offer and HTTP receipt p95 below 2 seconds |
| Saturation | 200 occupied slots, 100 waiting orders, then release capacity and drain |
| Integrity | Zero overlapping live offers, double assignments, excess capacity, late/unpaid accepts |
| Tracking | 30 monitored deliveries, committed milestones and no unexpected stream resets |

### Submission rehearsal

Choose **Release rehearsal → submission** in [GitHub Actions](https://github.com/AtharvPS13/Tomato-Live/actions/workflows/rehearsal.yml). Each run starts a fresh database with both actor creation and the demo store enabled. The two paced workloads use 100 moving riders, five-second GPS batches, a signed payment per order and one tracking stream per ten orders. Both p95 thresholds must stay below two seconds. The audit checks all reservation intervals and verifies that every order completed.

The [release rehearsal](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51913109956) ran the evaluator alongside the demo and repeated the benchmark with traffic ranking and handoff enabled. [Job log](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51913109956/job/160503249614)

| Profile | Delivered | Stored offer p95 | Rider receipt p95 | Rider receipts ≥ 2 s | GPS writes | SSE streams |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| G2 | 200 / 200 | 101 ms | 1.007 s | 2 | 1,600 | 20 |
| Judging | 300 / 300 | 101 ms | 0.887 s | 0 | 2,500 | 30 |
| Traffic and handoff | 300 / 300 | 106 ms | 1.110 s | 2 | 2,500 | 30 |

All three runs finished with zero double assignments, overlapping reservations, late accepts, missed GPS deadlines or tracking resets. The 300-order judging run created orders over 119.54 seconds and drained in 120.8 seconds. The slowest rider receipt was **1.783 s** in that run. [Full latency distributions](ARCHITECTURE.md#final-load-test)

**Live verification** · [Render delivery check](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51914701934) · [Backend checks](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51913110024)

On 26 December 2026, one synthetic order on [the deployed release](https://github.com/AtharvPS13/Tomato-Live/commit/9db208b5092ee2685483a611c282adcd60f6da6b) took **0.515 s** from the start of the READY request to the rider's HTTP response. The check covered the public API, demo login, actor creation, GPS, idempotency, signed payment and replay rejection, acceptance, live SSE movement, ETA, both support questions and delivery. This is one hosted observation. The table above uses isolated runners.

### Earlier traffic benchmark

[GitHub Actions: traffic rehearsal](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51829970553) · [Job log](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51829970553/job/160236536037) · [Tested commit](https://github.com/AtharvPS13/Tomato-Live/commit/79120857f81801aa6d380cc72deeb768e81d9f8d) · [Measurement details](ARCHITECTURE.md#earlier-traffic-benchmark)

**All 300 orders received their first stored offer within 414 ms**, with fleet traffic and private parcel handoff enabled. The simulator scheduled 300 orders over 120 seconds with 100 moving riders.

| What was measured | Result |
| --- | ---: |
| READY to first offer, p95 | **105 ms** |
| READY to first offer, p99 | 205 ms |
| Longest READY to first offer | 414 ms |
| Orders waiting at least 2 seconds for first offer | 0 / 300 |
| READY to rider HTTP receipt, p95 | **1.186 s** |
| READY to rider HTTP receipt, p99 / maximum | 1.704 s / 2.209 s |
| Rider receipts at or above 2 seconds | 2 / 300 |
| Paid orders delivered with confirmation code | 300 / 300 |
| Private pin reads after pickup | 300 / 300 |
| GPS updates / missed five-second deadlines | 2,400 / 0 |
| Tracking streams completed / resets | 30 / 0 |
| Double assignments or overlapping reservations | 0 |
| Active fleet slowdown cells at final check | 4 |

The API, worker and Caddy shared **0.1 vCPU and 512 MiB**, with PostgreSQL 17 / PostGIS running separately on schema 0016. Both new features and all previous optional backend features were active. Support used the local fallback. The benchmark uses simulated rider movement and does not establish hosted latency or real-world traffic accuracy.

The earlier [traffic trial](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51828909005) measured a rider receipt p95 of 1.803 s before pin and route reads were consolidated into single database statements. The final run measured a 34.2% improvement. The earlier trial's post-run audit failed; its workload completed. The [pre-traffic qualification](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51823760359) remains available as historical evidence.

<details>
<summary>Earlier paced trials and saturation testing</summary>

**Earlier benchmark** [constrained release rehearsal](https://github.com/AtharvPS13/Tomato-Live/actions/runs/51592008470) on commit `be725b8`, with 0.1 vCPU and 512 MiB for API, worker and proxy (PostgreSQL separate).

| Three paced trials | Result |
| --- | --- |
| Deliveries | 900 / 900 |
| READY-to-offer p95 | 111 ms, 113 ms, 109 ms |
| GPS writes | 7,200 with no missed five-second deadlines |
| Tracking | 90 / 90 monitored streams completed |
| Reservation violations | 0 |

See [PR #29](https://github.com/AtharvPS13/Tomato-Live/pull/29) for the full measurements, CPU limits and previous failing trials. These are historical disposable-runner results, not measured hosted latency.

The simulator audits historical reservation intervals in addition to final states. It reports p95, p99, maximum latency, drain time and GPS deadlines. Saturation deliberately includes time waiting for available slots and is reported separately. Run both profiles using the [load test guide](API_GUIDE.md#dispatch-load-test) or the manual Backend workflow. Hosted performance depends on the release and provider limits; the test gates are targets, not a production SLA.

</details>

## Deployment

| Service | Link |
| --- | --- |
| Cloudflare Workers web client | [Open the live demo](https://tomato-live-web.fake34811289.workers.dev/) |
| Render backend | [OpenAPI](https://tomato-live-api-stul.onrender.com/docs) · [Liveness](https://tomato-live-api-stul.onrender.com/health/live) · [Readiness](https://tomato-live-api-stul.onrender.com/health/ready) |
| PostgreSQL / PostGIS | Supabase, accessed by the backend using verified TLS |

The frontend build uses the exact API origin. The backend runs Caddy, FastAPI and the worker in a single container, with a separate database. The [deployment guide](deploy/README.md) covers migrations, secrets, flags, health checks, resource qualification and rollback.

## Project layout and documentation

| Location | Description |
| --- | --- |
| [tomato/](tomato/) | API, order transitions, dispatch, GPS, tracking and support |
| [migrations/](migrations/) | Database schema, spatial indexes and transactional functions |
| [web/](web/) | Browser application and sample replay |
| [tests/](tests/) | Unit, integration, concurrency and load tests |
| [deploy/](deploy/) | Container launch, proxy and release runbooks |
| [.env.example](.env.example) | Configuration reference |

- [Architecture and design decisions](ARCHITECTURE.md)
- [API contracts and detailed test commands](API_GUIDE.md)
- [Frontend guide](web/README.md)
- [Deployment guide](deploy/README.md)
- [AI usage log](AI_USAGE.md)
