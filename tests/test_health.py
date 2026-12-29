from fastapi.testclient import TestClient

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
