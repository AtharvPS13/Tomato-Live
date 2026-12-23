"""Shared tracking reads. The database owns history, each subscriber holds one wake flag."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import NamedTuple
from uuid import UUID

import psycopg
from sqlalchemy import RowMapping, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.ext.asyncio import AsyncEngine

from tomato.config import Settings
from tomato.routes import tracking_eta

logger = logging.getLogger(__name__)
MAX_REPLAY = 64
READ_TIMEOUT = 2.0
BATCH_TIMEOUT = 1.5
REPLAY_EVENTS = """
CASE WHEN v.version-q.since BETWEEN 1 AND :limit THEN (
    SELECT jsonb_agg(jsonb_build_object(
        'kind', e.kind, 'version', e.version,
        'occurred_at', e.occurred_at
    ) ORDER BY e.version)
    FROM order_events e WHERE e.order_id=v.id
        AND e.version>q.since AND e.version<=v.version
) END
"""


class Read(NamedTuple):
    order: UUID
    customer: UUID
    cursor: int | None
    result: asyncio.Future[RowMapping | None]


class TrackingHub:
    def __init__(self, db: AsyncEngine, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.watchers: dict[UUID, set[asyncio.Event]] = defaultdict(set)
        self.snapshots: asyncio.Queue[Read] = asyncio.Queue(maxsize=512)
        self.replays: asyncio.Queue[Read] = asyncio.Queue(maxsize=512)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        async with asyncio.TaskGroup() as tasks:
            listener = tasks.create_task(self._listen())
            snapshots = tasks.create_task(self._read_batches(self.snapshots))
            replays = tasks.create_task(self._read_batches(self.replays))
            try:
                yield
            finally:
                listener.cancel()
                snapshots.cancel()
                replays.cancel()

    @asynccontextmanager
    async def subscribe(self, order: UUID) -> AsyncIterator[asyncio.Event]:
        signal = asyncio.Event()
        self.watchers[order].add(signal)
        try:
            yield signal
        finally:
            self.watchers[order].remove(signal)
            if not self.watchers[order]:
                del self.watchers[order]

    def _notify(self, order: UUID) -> None:
        for signal in self.watchers.get(order, ()):
            signal.set()

    async def _listen(self) -> None:
        settings = self.settings
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(
                    host=settings.postgres_host,
                    port=settings.postgres_port,
                    dbname=settings.postgres_db,
                    user=settings.postgres_user,
                    password=settings.postgres_password.get_secret_value(),
                    autocommit=True,
                    connect_timeout=3,
                ) as conn:
                    await conn.execute("LISTEN order_tracking")
                    # Include changes committed while the listener was disconnected.
                    for order in self.watchers:
                        self._notify(order)
                    async for notice in conn.notifies():
                        try:
                            self._notify(UUID(notice.payload))
                        except ValueError:
                            continue
            except (psycopg.Error, OSError, TimeoutError):
                logger.warning("Tracking listener disconnected, retrying in one second")
            await asyncio.sleep(1)

    async def read(self, order: UUID, customer: UUID, cursor: int | None) -> RowMapping | None:
        future: asyncio.Future[RowMapping | None] = asyncio.get_running_loop().create_future()
        queue = self.snapshots if cursor is None or cursor < 0 else self.replays
        try:
            queue.put_nowait(Read(order, customer, cursor, future))
            async with asyncio.timeout(READ_TIMEOUT):
                return await future
        except (asyncio.QueueFull, TimeoutError) as exc:
            raise DatabaseTimeout("Tracking read unavailable") from exc

    async def _read_batches(self, queue: asyncio.Queue[Read]) -> None:
        while True:
            batch = [await queue.get()]
            await asyncio.sleep(0.005)
            while len(batch) < 100 and not queue.empty():
                batch.append(queue.get_nowait())
            batch = [item for item in batch if not item.result.cancelled()]
            if not batch:
                continue
            try:
                # This also bounds pool checkout and connection setup.
                async with asyncio.timeout(BATCH_TIMEOUT):
                    results = await self._fetch(batch)
            except (SQLAlchemyError, TimeoutError) as exc:
                logger.warning("Tracking batch of %d failed (%s)", len(batch), type(exc).__name__)
                for item in batch:
                    if not item.result.done():
                        item.result.set_exception(SQLAlchemyError("Tracking read failed"))
                continue
            for i, item in enumerate(batch, start=1):
                if not item.result.done():
                    item.result.set_result(results.get(i))

    async def _fetch(self, batch: list[Read]) -> dict[int, RowMapping]:
        # Join on both IDs on every read. A cursor, role or signal alone grants no access.
        # Snapshot SQL must not reference order_events even in an unused CASE
        # branch, since PostgreSQL takes locks on all referenced relations.
        cursor = batch[0].cursor
        events = REPLAY_EVENTS if cursor is not None and cursor >= 0 else "NULL::jsonb"
        eta, route = tracking_eta("v", self.settings.enable_route_batching)
        async with self.db.connect() as conn:
            await conn.execute(
                text("""
                    SELECT set_config('lock_timeout', '250ms', true),
                           set_config('statement_timeout', '1s', true)
                """)
            )
            result = await conn.execute(
                text(f"""
                    SELECT q.idx, v.id, v.status, v.payment_status, v.version,
                           v.rider_id IS NOT NULL AS assigned, v.lat, v.lng,
                           v.revision, v.received_at, v.stale, {eta},
                           {events} AS events
                    FROM unnest(CAST(:orders AS uuid[]), CAST(:customers AS uuid[]),
                                CAST(:versions AS bigint[]))
                        WITH ORDINALITY q(oid, customer, since, idx)
                    JOIN order_tracking v ON v.id=q.oid AND v.customer_id=q.customer
                    JOIN actors a ON a.id=q.customer AND a.enabled AND a.role='customer'
                    {route}
                    WHERE NOT a.is_eval OR :enable_eval
                """),
                {
                    "orders": [item.order for item in batch],
                    "customers": [item.customer for item in batch],
                    "versions": [item.cursor for item in batch],
                    "limit": MAX_REPLAY,
                    "enable_eval": self.settings.enable_eval,
                },
            )
            return {row["idx"]: row for row in result.mappings()}
