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
from sqlalchemy.ext.asyncio import AsyncEngine

from tomato.config import Settings

logger = logging.getLogger(__name__)
MAX_REPLAY = 64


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
        self.pending: asyncio.Queue[Read] = asyncio.Queue(maxsize=1024)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        async with asyncio.TaskGroup() as tasks:
            listener = tasks.create_task(self._listen())
            reader = tasks.create_task(self._read_batches())
            try:
                yield
            finally:
                listener.cancel()
                reader.cancel()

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
        await self.pending.put(Read(order, customer, cursor, future))
        return await future

    async def _read_batches(self) -> None:
        while True:
            batch = [await self.pending.get()]
            await asyncio.sleep(0.005)
            while len(batch) < 100 and not self.pending.empty():
                batch.append(self.pending.get_nowait())
            try:
                results = await self._fetch(batch)
            except SQLAlchemyError as exc:
                for item in batch:
                    if not item.result.done():
                        item.result.set_exception(exc)
                continue
            for i, item in enumerate(batch, start=1):
                if not item.result.done():
                    item.result.set_result(results.get(i))

    async def _fetch(self, batch: list[Read]) -> dict[int, RowMapping]:
        # Join on both IDs on every read. A cursor, role or signal alone grants no access.
        async with self.db.connect() as conn:
            result = await conn.execute(
                text("""
                    SELECT q.idx, v.id, v.status, v.payment_status, v.version,
                           v.rider_id IS NOT NULL AS assigned, v.lat, v.lng,
                           v.revision, v.received_at, v.stale, v.eta_minutes,
                           CASE WHEN v.version-q.since BETWEEN 1 AND :limit THEN (
                               SELECT jsonb_agg(jsonb_build_object(
                                   'kind', e.kind, 'version', e.version,
                                   'occurred_at', e.occurred_at
                               ) ORDER BY e.version)
                               FROM order_events e WHERE e.order_id=v.id
                                   AND e.version>q.since AND e.version<=v.version
                           ) END AS events
                    FROM unnest(CAST(:orders AS uuid[]), CAST(:customers AS uuid[]),
                                CAST(:versions AS bigint[]))
                        WITH ORDINALITY q(oid, customer, since, idx)
                    JOIN order_tracking v ON v.id=q.oid AND v.customer_id=q.customer
                    JOIN actors a ON a.id=q.customer AND a.enabled AND a.role='customer'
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
