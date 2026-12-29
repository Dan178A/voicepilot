import httpx
from fastapi.testclient import TestClient

from voicepilot.db import check_db, make_engine
from voicepilot.main import create_app


def test_health_reports_components(settings_factory):
    app = create_app(settings_factory())
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "service": "voicepilot",
        "components": {
            "database": "ok",
            "llm": "fake",
            "twilio_signature_validation": True,
        },
    }


async def test_health_returns_503_degraded_when_database_check_fails(settings_factory, tmp_path):
    settings = settings_factory(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'missing_dir' / 'x.db'}"
    )
    engine = make_engine(settings.database_url)
    try:
        # The chosen URL really fails the health check's SELECT 1.
        assert await check_db(engine) is False
        app = create_app(settings)
        # ASGITransport does not run the lifespan (which would fail on init_db);
        # wire just what /health reads.
        app.state.settings = settings
        app.state.engine = engine
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/health")
    finally:
        await engine.dispose()
    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "service": "voicepilot",
        "components": {
            "database": "error",
            "llm": "fake",
            "twilio_signature_validation": True,
        },
    }
