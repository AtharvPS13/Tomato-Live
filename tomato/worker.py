"""Run independent matching, expiration and queue maintenance loops."""

import argparse
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tomato import dispatch
from tomato.config import Settings
from tomato.db import create_engine


async def take_job(conn: AsyncConnection, kind: str) -> int | None:
    # Deleting under the handler's transaction puts the job back on rollback.
    job_id: int | None = await conn.scalar(
        text("""
            DELETE FROM dispatch_jobs WHERE id = (
                SELECT id FROM dispatch_jobs
                WHERE kind = :kind AND run_at <= now()
                ORDER BY run_at, id
                LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            RETURNING id
        """),
        {"kind": kind},
    )
    return job_id


async def repeat(name: str, step: Callable[[], Awaitable[float]]) -> None:
    failures = 0
    while True:
        try:
            delay = await step()
            failures = 0
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            failures += 1
            delay = min(0.25 * 2 ** min(failures, 5), 5)
            logging.error("%s failed (%s), retry %d", name, type(exc).__name__, failures)
        await asyncio.sleep(delay)


async def run(
    engine: AsyncEngine, *, enable_eval: bool = False, enable_surge_wakeups: bool = False
) -> None:
    next_check = 0.0

    async def match() -> float:
        claimed = await dispatch.match_once(engine, enable_eval=enable_eval)
        return 0 if claimed else 0.1

    async def expire() -> float:
        start = time.monotonic()
        await dispatch.sweep(engine, enable_eval=enable_eval)
        return max(0, 0.5 - (time.monotonic() - start))

    async def maintain() -> float:
        nonlocal next_check
        async with engine.begin() as conn:
            await dispatch.limits(conn)
            await take_job(conn, "probe")
            await dispatch.wake_waiters(
                conn, enable_eval=enable_eval, enable_surge_wakeups=enable_surge_wakeups
            )
        if time.monotonic() >= next_check:
            async with engine.begin() as conn:
                await dispatch.limits(conn)
                await dispatch.reconcile(conn, enable_eval=enable_eval)
            next_check = time.monotonic() + 15
        return 0.25

    logging.info("Worker started")
    async with asyncio.TaskGroup() as tasks:
        for handler in (match, match, expire, maintain):
            tasks.create_task(repeat(handler.__name__, handler))


async def check_worker(engine: AsyncEngine) -> None:
    """Verify a separate worker consumes this specific probe."""
    async with engine.begin() as conn:
        probe_id = await conn.scalar(
            text("INSERT INTO dispatch_jobs (kind) VALUES ('probe') RETURNING id")
        )
    params = {"id": probe_id}
    try:
        async with asyncio.timeout(5):
            while True:
                await asyncio.sleep(0.2)
                async with engine.connect() as conn:
                    if not await conn.scalar(
                        text("SELECT 1 FROM dispatch_jobs WHERE id = :id"), params
                    ):
                        return
    except TimeoutError:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM dispatch_jobs WHERE id = :id"), params)
        raise


async def main(check: bool) -> None:
    settings = Settings()
    engine = create_engine(settings, pool_size=4)
    try:
        if check:
            await check_worker(engine)
        else:
            await run(
                engine,
                enable_eval=settings.enable_eval,
                enable_surge_wakeups=settings.enable_surge_wakeups,
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main(parser.parse_args().check))
