"""Tests for Settings: database URL scheme normalization for hosted Postgres (spec §11)."""

import pytest

from voicepilot.config import Settings


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)  # pyright: ignore[reportCallIssue]


def test_database_url_normalizes_postgres_scheme():
    settings = _settings(database_url="postgres://u:p@h:5432/db")
    assert settings.database_url == "postgresql+asyncpg://u:p@h:5432/db"


def test_database_url_normalizes_postgresql_scheme():
    settings = _settings(database_url="postgresql://u:p@h/db")
    assert settings.database_url == "postgresql+asyncpg://u:p@h/db"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://u:p@h:5432/db",
        "sqlite+aiosqlite:///./x.db",
    ],
)
def test_database_url_leaves_other_schemes_untouched(url):
    assert _settings(database_url=url).database_url == url


def test_database_url_from_environment_is_normalized(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@render-host:5432/voicepilot")
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert settings.database_url == "postgresql+asyncpg://u:p@render-host:5432/voicepilot"
