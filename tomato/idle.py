"""A single session waits for hints. Only the durable tables determine what runs."""

import asyncio
import logging
import time

import psycopg

from tomato.config import Settings

# Prepared on the listener itself to avoid pool checkout, BEGIN and ROLLBACK on quiet ticks.
# Return relative deadlines from the database clock, never compare clocks across hosts.
DEADLINES = """
WITH next_jobs AS MATERIALIZED (
    SELECT j.run_at FROM dispatch_jobs j
    JOIN orders o ON o.id=j.order_id JOIN actors a ON a.id=o.restaurant_id
    WHERE j.kind='match' AND j.failed_at IS NULL AND (%(eval)s OR NOT a.is_eval)
    ORDER BY j.run_at,j.id LIMIT 2
)
SELECT
    extract(epoch FROM ((SELECT min(run_at) FROM next_jobs) - statement_timestamp()))::float8,
    extract(epoch FROM (least(
        (SELECT min(run_at) FROM dispatch_jobs WHERE kind='probe'),
        (SELECT w.due_at FROM dispatch_wakeups w JOIN actors a ON a.id=w.rider_id
         WHERE %(eval)s OR NOT a.is_eval ORDER BY w.due_at LIMIT 1)
    ) - statement_timestamp()))::float8,
    extract(epoch FROM ((
        SELECT min(CASE WHEN NOT a.enabled OR l.received_at IS NULL
                        THEN statement_timestamp()
                        ELSE least(f.expires_at, l.received_at + interval '60 seconds') END)
        FROM offers f JOIN actors a ON a.id=f.rider_id
        LEFT JOIN rider_locations l USING (rider_id)
        WHERE f.state='PENDING' AND (%(eval)s OR NOT a.is_eval)
    ) - statement_timestamp()))::float8,
    (SELECT count(*)=2 FROM next_jobs WHERE run_at<=statement_timestamp())
"""


class Activity:
    def __init__(self) -> None:
        self.events = [asyncio.Event() for _ in range(4)]
        self.due: set[int] = set()
        self.polling = False
        self.reconcile_at = 0.0
        self.backlog = False

    def publish(self) -> None:
        for event in self.events:
            event.set()

    async def required(self, index: int) -> bool:
        if self.polling:
            return True
        event = self.events[index]
        await event.wait()
        event.clear()
        if self.polling or index in self.due:
            self.due.discard(index)
            return True
        return False

    def schedule(
        self,
        match: float | None,
        maintenance: float | None,
        pending: float | None,
        *,
        backlog: bool = True,
    ) -> float:
        self.polling = False
        # A future scan must not clear a signal a busy loop hasn't consumed.
        now = time.monotonic()
        self.backlog = backlog
        delay = 1.0
        if match is not None:
            if match <= 0:
                # A single scheduled order needs one claim, not two claims
                # followed by another empty drain. Bursts still use both loops.
                self.due.add(0)
                if backlog:
                    self.due.add(1)
            delay = min(delay, match if match > 0 else 0.1)
        if pending is not None:
            # The scan already checked GPS age and disabled riders. Schedule
            # the locking sweep only for work, preserving the 500 ms recheck.
            if pending <= 0:
                self.due.add(2)
            delay = min(delay, pending if pending > 0 else 0.5, 0.5)
        until_check = self.reconcile_at - now
        if until_check <= 0 or (maintenance is not None and maintenance <= 0):
            self.due.add(3)
            delay = min(delay, 0.25)
        else:
            delay = min(delay, until_check)
        if maintenance is not None and maintenance > 0:
            delay = min(delay, maintenance)
        self.publish()
        return delay

    async def listen(self, settings: Settings) -> None:
        backoff = 0.25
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
                    application_name="dispatch_listener",
                ) as conn:
                    await conn.execute("SET statement_timeout='2s'")
                    # Autocommit LISTEN before scanning. Psycopg buffers notifications
                    # received during execute, and the socket queues any after it.
                    await conn.execute("LISTEN tomato_dispatch")
                    logging.info("Dispatch listener connected")
                    while True:
                        start = time.monotonic()
                        async with asyncio.timeout(3):
                            cursor = await conn.execute(
                                DEADLINES, {"eval": settings.enable_eval}, prepare=True, binary=True
                            )
                            row = await cursor.fetchone()
                        assert row is not None
                        delay = self.schedule(row[0], row[1], row[2], backlog=row[3])
                        backoff = 0.25
                        # Consume the whole batch, releasing the connection lock before
                        # scanning again. Never clear a wake flag after the scan.
                        timeout = max(0.0, start + delay - time.monotonic())
                        async for _ in conn.notifies(timeout=timeout, stop_after=1):
                            pass
            except (psycopg.Error, OSError, TimeoutError) as exc:
                self.polling = True
                self.publish()
                logging.warning("Dispatch listener failed (%s), polling", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(5, backoff * 2)
