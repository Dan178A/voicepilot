import pytest

from voicepilot.config import Settings


@pytest.fixture
def settings_factory(tmp_path):
    def _make(**overrides):
        base = {
            "database_url": f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
            "twilio_auth_token": "test-auth-token",
            "public_base_url": "https://example.test",
        }
        base.update(overrides)
        return Settings(_env_file=None, **base)  # pyright: ignore[reportCallIssue]

    return _make
