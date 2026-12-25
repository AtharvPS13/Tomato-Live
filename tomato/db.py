from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tomato.config import Settings


def create_engine(settings: Settings, *, pool_size: int = 10) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        # Reuse warm sessions and their prepared statements between bursts.
        pool_use_lifo=True,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
        hide_parameters=True,
    )


async def check_database(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.execute(
            text(
                "SELECT postgis_version(), 'dispatch_jobs'::regclass, "
                "'actors'::regclass, 'rider_slots'::regclass, 'orders'::regclass, "
                "'order_requests'::regclass, 'order_events'::regclass, 'offers'::regclass, "
                "'payment_events'::regclass, 'rider_locations'::regclass, "
                "'dispatch_wakeups'::regclass, (SELECT basket FROM orders LIMIT 0), "
                "(SELECT is_demo FROM actors LIMIT 0), (SELECT menu_key FROM actors LIMIT 0), "
                "'reserve_dispatch(bigint,integer)'::regprocedure, 'order_tracking'::regclass, "
                "'transition_order(uuid,uuid,text,boolean,text,text)'::regprocedure, "
                "'resolve_offer(uuid,uuid)'::regprocedure, 'screen_rider_fix()'::regprocedure"
            )
        )
