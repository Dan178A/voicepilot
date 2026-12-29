"""FastAPI application entrypoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from voicepilot import twilio_webhooks
from voicepilot.config import Settings, get_settings
from voicepilot.db import init_db


def create_app(
    settings: Settings | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_async_engine(settings.database_url)
        await init_db(engine)
        app.state.settings = settings
        app.state.engine = engine
        app.state.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
        yield
        await engine.dispose()

    app = FastAPI(title="VoicePilot", lifespan=lifespan)
    app.state.http_transport = http_transport
    app.include_router(twilio_webhooks.router)

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        db_ok = True
        try:
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        s = request.app.state.settings
        return {
            "status": "ok" if db_ok else "degraded",
            "service": s.app_name,
            "components": {
                "database": "ok" if db_ok else "error",
                "llm": "fake" if (s.llm_use_fake or not s.llm_api_key) else "configured",
                "twilio_signature_validation": s.twilio_validate_signature,
            },
        }

    return app


app = create_app()
