"""Run independent matching, expiration and queue maintenance loops."""

import argparse
import asyncio
import logging
import signal
import time
from collections.abc import Awaitable, Callable
from importlib import import_module
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tomato import dispatch
from tomato.config import Settings
from tomato.db import check_traffic_schema, create_engine
from tomato.idle import Activity
from tomato.progress import Progress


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


async def repeat(
    name: str,
    step: Callable[[], Awaitable[float]],
    progress: Progress,
    activity: Activity | None,
    index: int,
) -> None:
    failures = 0
    drain = False
    while True:
        try:
            if activity and not drain and not failures:
                if not await activity.required(index):
                    # This loop observed a successful empty scan, no transaction needed.
                    progress.tick(name)
                    continue
            delay = await step()
            drain = index < 2 and delay == 0
            if activity and not activity.polling and index < 2:
                drain = drain and activity.backlog
                delay = 0
            progress.tick(name)
            failures = 0
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            failures += 1
            delay = min(0.25 * 2 ** min(failures, 5), 5)
            logging.error("%s failed (%s), retry %d", name, type(exc).__name__, failures)
        await asyncio.sleep(delay)


async def run(
    engine: AsyncEngine,
    *,
    enable_eval: bool = False,
    enable_judging: bool = False,
    enable_surge_wakeups: bool = False,
    enable_pickup_eta: bool = False,
    enable_fleet_traffic: bool = False,
    heartbeat: Path | None = None,
    idle: Settings | None = None,
) -> None:
    next_check = 0.0
    progress = Progress(heartbeat)
    activity = Activity() if idle else None

    async def match() -> float:
        claimed = await dispatch.match_once(
            engine,
            enable_eval=enable_eval,
            enable_judging=enable_judging,
            enable_pickup_eta=enable_pickup_eta,
            enable_fleet_traffic=enable_fleet_traffic,
        )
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
            if activity:
                activity.reconcile_at = next_check
        return 0.25

    logging.info("Worker started")
    async with asyncio.TaskGroup() as tasks:
        if idle and activity:
            tasks.create_task(activity.listen(idle))
        for i, handler in enumerate((match, match, expire, maintain)):
            tasks.create_task(repeat(f"{handler.__name__}-{i}", handler, progress, activity, i))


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
        if settings.enable_fleet_traffic:
            await check_traffic_schema(engine)
        if check:
            await check_worker(engine)
        else:
            task = asyncio.create_task(
                run(
                    engine,
                    enable_eval=settings.enable_eval,
                    enable_judging=settings.enable_judging,
                    enable_surge_wakeups=settings.enable_surge_wakeups,
                    enable_pickup_eta=settings.enable_pickup_eta,
                    enable_fleet_traffic=settings.enable_fleet_traffic,
                    heartbeat=settings.worker_heartbeat,
                    idle=settings if settings.enable_idle_wakeups else None,
                )
            )
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
            try:
                await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
            finally:
                loop.remove_signal_handler(signal.SIGTERM)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    logging.basicConfig(level=logging.INFO)
    try:
        uvloop = import_module("uvloop")
    except ImportError:
        asyncio.run(main(parser.parse_args().check))
    else:
        uvloop.run(main(parser.parse_args().check))
