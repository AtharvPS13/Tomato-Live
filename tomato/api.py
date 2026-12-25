import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp

from tomato import (
    accounts,
    auth,
    catalog,
    evaluation,
    offers,
    operations,
    orders,
    payments,
    riders,
    routes,
    support,
    tracking,
)
from tomato.commands import CommandPool
from tomato.config import Settings
from tomato.db import check_database, check_traffic_schema, create_engine
from tomato.errors import ErrorResponse, install_handlers
from tomato.progress import healthy
from tomato.rate_limits import Buckets
from tomato.support_model import Gemini
from tomato.tracking_hub import TrackingHub

logger = logging.getLogger("uvicorn.error")


class WebAPI(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        stack = super().build_middleware_stack()
        if not self.state.web_origins:
            return stack
        # Include the framework's outer error handler without wrapping response streams.
        return CORSMiddleware(
            stack,
            allow_origins=self.state.web_origins.split(","),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=[
                "Accept",
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "Last-Event-ID",
            ],
            expose_headers=["Retry-After", "Date"],
            allow_credentials=False,
        )


def create_app() -> FastAPI:
    settings = Settings()
    secret = settings.jwt_secret
    if secret is None or len(secret.get_secret_value().strip().encode()) < 32:
        raise ValueError("Set JWT_SECRET to a random signing key of at least 32 bytes")
    # Keep the 10-session budget. Short, atomic statements need neither a
    # client-held transaction nor a wait behind multi-step order processing.
    engine = create_engine(settings, pool_size=4)
    commands = CommandPool(settings)
    # The two tracking readers must not queue behind order and GPS writes.
    tracking_db = create_engine(settings, pool_size=2, tracking=True)
    warmup = asyncio.Lock()
    readers_ready = False
    last_state = ""
    last_report = 0.0

    def report(state: str) -> None:
        nonlocal last_state, last_report
        now = time.monotonic()
        if not settings.worker_heartbeat or (last_state == state and now - last_report < 240):
            return
        last_state, last_report = state, now
        counts = {
            sample.labels["reason"]: int(sample.value)
            for metric in support.FALLBACK.collect()
            for sample in metric.samples
            if sample.name == "support_fallback_total"
        }
        logger.info(json.dumps({"event": "readiness", "state": state, "fallbacks": counts}))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        key = settings.gemini_api_key
        if key and key.get_secret_value().strip():
            app.state.support_model = Gemini(key.get_secret_value(), settings.gemini_model)
        try:
            if settings.enable_demo_store:
                async with engine.begin() as conn:
                    await accounts.seed_demo(conn)
            await commands.pool.open()
            async with app.state.tracking.running():
                yield
        finally:
            await app.state.locations.drain()
            await asyncio.gather(engine.dispose(), commands.pool.close(), tracking_db.dispose())
            if app.state.support_model:
                await app.state.support_model.close()

    app = WebAPI(title="Tomato Live", version="0.1.0", lifespan=lifespan, redoc_url=None)

    app.state.web_origins = settings.web_origins
    # Each Argon2 verification uses 19 MiB, independent of the per-IP budget.
    app.state.login_slots = asyncio.Semaphore(2)
    app.state.commands = commands
    app.state.locations = riders.LocationWriter(commands, settings.enable_eval)
    app.state.login_proxy = settings.login_proxy
    app.state.login_limits = Buckets(10) if settings.enable_rate_limits else None
    app.state.support_limits = Buckets(5) if settings.enable_rate_limits else None
    app.state.support_model = None
    app.state.support_slots = asyncio.Semaphore(4)
    app.state.operations_lock = asyncio.Lock()
    app.state.engine = engine
    app.state.tracking = TrackingHub(tracking_db, settings)
    app.state.jwt_secret = secret
    app.state.enable_eval = settings.enable_eval
    app.state.enable_demo_store = settings.enable_demo_store
    app.state.enable_route_batching = settings.enable_route_batching
    app.state.enable_fleet_traffic = settings.enable_fleet_traffic
    app.state.enable_handoff_code = settings.enable_handoff_code
    app.state.webhook_secret = settings.webhook_secret
    app.state.webhook_tolerance_seconds = settings.webhook_tolerance_seconds
    install_handlers(app)
    for router in (
        accounts.router,
        auth.router,
        catalog.router,
        orders.router,
        payments.router,
        riders.router,
        offers.router,
        tracking.router,
        support.router,
        operations.router,
    ):
        app.include_router(router, responses={422: {"model": ErrorResponse}})
    if settings.enable_route_batching:
        app.include_router(routes.router, responses={422: {"model": ErrorResponse}})
    if settings.enable_eval:
        app.include_router(evaluation.router, responses={422: {"model": ErrorResponse}})

    @app.get("/health/live", tags=["health"])
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"], responses={503: {"model": ErrorResponse}})
    async def ready() -> dict[str, str]:
        nonlocal readers_ready
        if settings.worker_heartbeat and not healthy(settings.worker_heartbeat):
            report("worker_unavailable")
            raise HTTPException(503, "Worker unavailable")
        try:
            async with asyncio.timeout(5):
                await check_database(engine)
                if settings.enable_fleet_traffic:
                    await check_traffic_schema(engine)
                # Avoid charging a cold connection to the first tracking deadline.
                async with warmup:
                    if not readers_ready:
                        async with tracking_db.connect(), tracking_db.connect():
                            await commands.query("SELECT 1", {})
                            readers_ready = True
        except (SQLAlchemyError, OSError, psycopg.Error) as exc:
            if settings.worker_heartbeat:
                report("db_unavailable")
            else:
                logger.warning(json.dumps({"event": "db_unavailable", "error": type(exc).__name__}))
            raise HTTPException(503, "Database unavailable") from exc
        report("ready")
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})

    return app
