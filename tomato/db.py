from sqlalchemy import event, text
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

from tomato.config import Settings


def create_engine(
    settings: Settings, *, pool_size: int = 10, tracking: bool = False
) -> AsyncEngine:
    engine = create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        # Reuse warm sessions and their prepared statements between bursts.
        pool_use_lifo=True,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
        hide_parameters=True,
        isolation_level="AUTOCOMMIT" if tracking else None,
        skip_autocommit_rollback=tracking,
    )
    if tracking:
        event.listen(engine.sync_engine, "connect", configure_tracking_session)
    return engine


def configure_tracking_session(conn: DBAPIConnection, _: ConnectionPoolEntry) -> None:
    # These sessions serve only tracking reads. Set limits when each session
    # opens so a batch needs just its SELECT, even when a connection is replaced.
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT set_config('lock_timeout', '250ms', false),
                   set_config('statement_timeout', '1s', false),
                   set_config('default_transaction_read_only', 'on', false)
        """)
    finally:
        cursor.close()


async def check_traffic_schema(engine: AsyncEngine) -> None:
    # Prevent older schemas from silently falling back to distance-only matching.
    async with engine.connect() as conn:
        await conn.execute(
            text("""
            SELECT 'fleet_cells(geography,integer,uuid,timestamptz)'::regprocedure,
                   'fleet_seconds(float8,float8,float8)'::regprocedure
        """)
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
                "(SELECT pickup_kmh FROM rider_locations LIMIT 0), "
                "'reserve_dispatch(bigint,integer)'::regprocedure, 'order_tracking'::regclass, "
                "'transition_order(uuid,uuid,text,boolean,text,text)'::regprocedure, "
                "'resolve_offer(uuid,uuid)'::regprocedure, 'screen_rider_fix()'::regprocedure"
            )
        )
