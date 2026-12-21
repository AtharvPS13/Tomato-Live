import os
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from tomato.config import Settings
from tomato.db import create_engine
from tomato.worker import take_job

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("RUN_INTEGRATION") != "1",
        reason="set RUN_INTEGRATION=1 to test a migrated PostGIS database",
    ),
]


async def test_readiness(client: AsyncClient) -> None:
    assert (await client.get("/health/ready")).json() == {"status": "ready"}


async def test_concurrent_claims_and_rollback() -> None:
    engine = create_engine(Settings())
    params = {"kind": f"test-{uuid4()}"}
    try:
        async with engine.begin() as conn:
            first = await conn.scalar(
                text("INSERT INTO dispatch_jobs (kind) VALUES (:kind) RETURNING id"), params
            )
            second = await conn.scalar(
                text("INSERT INTO dispatch_jobs (kind) VALUES (:kind) RETURNING id"), params
            )
            await conn.execute(
                text(
                    "INSERT INTO dispatch_jobs (kind, run_at) "
                    "VALUES (:kind, now() + '1 day'::interval)"
                ),
                params,
            )

        async with engine.connect() as worker_a:
            assert await take_job(worker_a, params["kind"]) == first
            async with engine.begin() as worker_b:
                await worker_b.execute(text("SET LOCAL lock_timeout = '1s'"))
                assert await take_job(worker_b, params["kind"]) == second
                assert await take_job(worker_b, params["kind"]) is None
            await worker_a.rollback()

        async with engine.begin() as retry:
            assert await take_job(retry, params["kind"]) == first
            assert await take_job(retry, params["kind"]) is None
    finally:
        async with engine.begin() as cleanup:
            await cleanup.execute(text("DELETE FROM dispatch_jobs WHERE kind = :kind"), params)
        await engine.dispose()
