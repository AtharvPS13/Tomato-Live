# Backend layout

The API and worker run the same Python image with different entry points.
Caddy forwards requests to FastAPI. PostgreSQL holds the queue alongside
the data that will trigger dispatch.

```mermaid
flowchart LR
    Proxy[Caddy] --> API[FastAPI]
    API --> DB[(PostgreSQL + PostGIS)]
    Worker[Queue worker] --> DB
    Prometheus -->|Scrape| API
```

## Startup

Compose waits for the database and runs Alembic before starting either
process. Only the migration container uses the database administrator
account outside Postgres. The API and worker connect as the application role.

## Queue

A job has a kind, JSON payload and due time. The index orders due jobs by
time and ID within each kind. A worker claims one row with
`FOR UPDATE SKIP LOCKED` and deletes it inside its transaction. If that
transaction rolls back, another worker can claim the same job.

The probe handler exercises this path. Future order handlers will enqueue
dispatch in the same transaction as the transition to `READY`. Matching
will run in the worker. Network calls must stay outside the claim transaction.
