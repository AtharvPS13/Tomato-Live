import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import SQLAlchemyError

from tomato.config import Settings
from tomato.db import check_database, create_engine

logger = logging.getLogger("uvicorn.error")


def create_app() -> FastAPI:
    engine = create_engine(Settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title="Tomato Live", version="0.1.0", lifespan=lifespan, redoc_url=None)

    @app.get("/health/live", tags=["health"])
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"], responses={503: {"description": "Unavailable"}})
    async def ready() -> dict[str, str]:
        try:
            async with asyncio.timeout(5):
                await check_database(engine)
        except (SQLAlchemyError, OSError) as exc:
            logger.warning(json.dumps({"event": "db_unavailable", "error": type(exc).__name__}))
            raise HTTPException(503, "Database unavailable") from exc
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})

    return app
