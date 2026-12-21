"""Consume queue probes until the first dispatch handlers are installed."""

import argparse
import asyncio
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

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


async def run(engine: AsyncEngine) -> None:
    logging.info("Worker started")
    while True:
        async with engine.begin() as conn:
            job_id = await take_job(conn, "probe")
        if job_id is None:
            await asyncio.sleep(0.5)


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
    engine = create_engine(Settings())
    try:
        if check:
            await check_worker(engine)
        else:
            await run(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main(parser.parse_args().check))
