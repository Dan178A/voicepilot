"""FastAPI application entrypoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from voicepilot import api, dashboard, relay, twilio_webhooks
from voicepilot.config import Settings, get_settings
from voicepilot.db import init_db
from voicepilot.followups import FollowupService
from voicepilot.llm import build_llm
from voicepilot.twilio_client import FakeTwilioClient, TwilioRestClient
from voicepilot.webhooks import WebhookDispatcher


def create_app(
    settings: Settings | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_async_engine(settings.database_url)
        http = httpx.AsyncClient(transport=http_transport)
        try:
            await init_db(engine)
            app.state.settings = settings
            app.state.engine = engine
            app.state.sessionmaker = async_sessionmaker(engine, expire_on_commit=False)
            app.state.http = http
            app.state.llm = build_llm(settings, http)
            app.state.twilio_client = (
                TwilioRestClient(settings.twilio_account_sid, settings.twilio_auth_token)
                if settings.twilio_account_sid and settings.twilio_auth_token
                else FakeTwilioClient()
            )
            app.state.dispatcher = WebhookDispatcher(app.state.sessionmaker, settings, http)
            app.state.followup_service = FollowupService(
                app.state.sessionmaker, settings, app.state.twilio_client
            )
            yield
        finally:
            await http.aclose()
            await engine.dispose()

    app = FastAPI(title="VoicePilot", lifespan=lifespan)
    app.state.http_transport = http_transport
    app.include_router(twilio_webhooks.router)
    app.include_router(relay.router)
    app.include_router(api.router)
    app.include_router(dashboard.router)

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        db_ok = True
        try:
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        s = request.app.state.settings
        body: dict[str, Any] = {
            "status": "ok" if db_ok else "degraded",
            "service": s.app_name,
            "components": {
                "database": "ok" if db_ok else "error",
                "llm": "fake" if (s.llm_use_fake or not s.llm_api_key) else "configured",
                "twilio_signature_validation": s.twilio_validate_signature,
            },
        }
        return JSONResponse(status_code=200 if db_ok else 503, content=body)

    return app


app = create_app()
