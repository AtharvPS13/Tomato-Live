import asyncio
import os
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import text

from tests.fleet import Fleet
from tomato import idle, worker
from tomato.config import Settings
from tomato.idle import Activity

pytestmark = pytest.mark.anyio


async def test_busy_loop_does_not_lose_wakeup_or_spin(monkeypatch: pytest.MonkeyPatch) -> None:
    # Relative deadlines are measured from the last sweep, not the last notice.
    now = time.monotonic()
    monkeypatch.setattr(idle, "time", SimpleNamespace(monotonic=lambda: now))
    gate = Activity()
    gate.reconcile_at = time.monotonic() + 15
    assert gate.schedule(None, None, None) == 1
    assert not await gate.required(0)
    assert gate.schedule(0, 0.4, 8) == 0.1
    gate.schedule(0, None, None)
    gate.schedule(None, None, None)
    assert all([await gate.required(i) for i in (0, 1, 2)])
    assert not await gate.required(3)
    assert gate.schedule(0.7, 0.3, 1) == 0.3
    assert gate.schedule(None, None, 0.12) == 0.12
    assert gate.schedule(None, None, 5) == 0.5
    gate.polling = True
    assert all([await gate.required(i) for i in range(4)])


@pytest.mark.integration
@pytest.mark.skipif(os.getenv("RUN_INTEGRATION") != "1", reason="requires PostGIS")
@pytest.mark.parametrize("client", [True], indirect=True)
class TestIdleWorker:
    async def test_cross_session_commit_and_rollback(self, fleet: Fleet) -> None:
        s = Settings()
        async with await psycopg.AsyncConnection.connect(
            host=s.postgres_host,
            port=s.postgres_port,
            dbname=s.postgres_db,
            user=s.postgres_user,
            password=s.postgres_password.get_secret_value(),
            autocommit=True,
        ) as listener:
            await listener.execute("LISTEN tomato_dispatch")
            # Changes to the same supply signal are coalesced. Other tests do not run
            # against this database in parallel, but a Compose probe can still arrive.
            change = text("UPDATE dispatch_wakeups SET due_at=now() WHERE rider_id=:id")
            params = {"id": fleet.riders[0]}
            async with fleet.db.connect() as conn:
                sender = await conn.scalar(text("SELECT pg_backend_pid()"))
                await conn.execute(change, params)
                await conn.rollback()
                assert not [n async for n in listener.notifies(timeout=0.1) if n.pid == sender]
                await conn.execute(change, params)
                await conn.execute(change, params)
                await conn.commit()
                notices = [n async for n in listener.notifies(timeout=0.2) if n.pid == sender]
                assert [n.payload for n in notices] == [""]

    async def test_first_offer_and_silent_loss(
        self, fleet: Fleet, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Use the real socket and query path but discard every NOTIFY.
        original = psycopg.AsyncConnection.notifies

        async def silent(
            self: psycopg.AsyncConnection, **kwargs: float
        ) -> AsyncIterator[psycopg.Notify]:
            async for note in original(self, timeout=kwargs.get("timeout")):
                if note.channel != "tomato_dispatch":
                    yield note

        monkeypatch.setattr(psycopg.AsyncConnection, "notifies", silent)
        settings = Settings()
        running = asyncio.create_task(worker.run(fleet.db, enable_eval=True, idle=settings))
        try:
            await asyncio.sleep(1.25)
            order = await fleet.ready()
            async with asyncio.timeout(2):
                while not await fleet.value(  # noqa: ASYNC110 - database observation
                    "SELECT count(*) FROM offers WHERE order_id=:o", o=order
                ):
                    await asyncio.sleep(0.025)
            assert await fleet.value("SELECT count(*) FROM offers WHERE order_id=:o", o=order) == 1
            assert await fleet.value(
                "SELECT offered_at-ready_at < interval '2s' FROM orders o "
                "JOIN offers f ON f.order_id=o.id WHERE o.id=:o",
                o=order,
            )
        finally:
            running.cancel()
            with suppress(asyncio.CancelledError):
                await running


async def test_single_claim_and_burst_keep_sweep_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr(idle, "time", SimpleNamespace(monotonic=lambda: now))
    gate = Activity()
    gate.reconcile_at = now + 15
    gate.schedule(0, None, 10, backlog=False)
    assert await gate.required(0)
    assert not await gate.required(1)
    assert await gate.required(2)
    now += 0.25
    assert gate.schedule(None, None, 10, backlog=False) == 0.25
    assert not await gate.required(2)
    gate.schedule(0, None, 10, backlog=True)
    assert await gate.required(0) and await gate.required(1)
    assert not await gate.required(2)
    now += 0.25
    gate.schedule(None, None, 10, backlog=False)
    assert await gate.required(2)
    # An actual expiry bypasses the coalescing window.
    gate.schedule(None, None, -0.01, backlog=False)
    assert await gate.required(2)
