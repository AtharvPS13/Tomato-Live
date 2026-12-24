"""Bounded PostgreSQL pool for commands that commit in one server-side statement."""

from typing import Any, LiteralString

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from tomato.config import Settings


async def configure(conn: psycopg.AsyncConnection[tuple[Any, ...]]) -> None:
    # The pool owns each session. Bound waits before the first statement,
    # including inserts that contend over a customer's idempotency key.
    await conn.execute("SET lock_timeout = '1s'")


class CommandPool:
    def __init__(self, settings: Settings) -> None:
        self.pool: AsyncConnectionPool[psycopg.AsyncConnection[tuple[Any, ...]]] = (
            AsyncConnectionPool(
                open=False,
                min_size=0,
                max_size=6,
                configure=configure,
                max_waiting=64,
                timeout=3,
                kwargs={
                    "host": settings.postgres_host,
                    "port": settings.postgres_port,
                    "user": settings.postgres_user,
                    "password": settings.postgres_password.get_secret_value(),
                    "dbname": settings.postgres_db,
                    "connect_timeout": 3,
                    "autocommit": True,
                    "application_name": "tomato_commands",
                },
            )
        )

    async def query(
        self, statement: LiteralString, params: dict[str, object]
    ) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(statement, params, prepare=True, binary=True)
                return await cursor.fetchall()
