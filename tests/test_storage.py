import importlib.util
from pathlib import Path

import httpx
import pytest

from conftest import TEST_DATABASE_URL, FakeProviders, chat, database_settings, headers, run_app
from pprouter.bootstrap import initialize
from pprouter.config import Settings, postgres_url
from pprouter.main import create_app

postgres_only = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set PPROUTER_TEST_DATABASE_URL to run against Postgres"
)


def test_postgres_url_is_normalised_to_asyncpg():
    assert postgres_url("postgres://u:p@h:5432/db", "asyncpg") == "postgresql+asyncpg://u:p@h:5432/db"
    assert postgres_url("postgresql+psycopg://u@h/db", "asyncpg") == "postgresql+asyncpg://u@h/db"
    with pytest.raises(ValueError):
        postgres_url("mysql://u@h/db", "asyncpg")


def test_lock_connection_understands_the_ssl_url():
    from pprouter.db import lock_dsn

    assert lock_dsn("postgresql://u:p@10.0.0.5:5432/db?ssl=require") == (
        "postgresql://u:p@10.0.0.5:5432/db?sslmode=require"
    )
    assert lock_dsn("postgres://u@h/db") == "postgresql://u@h/db"
    assert lock_dsn("postgresql+asyncpg://u@h/db?ssl=verify-full&application_name=gw") == (
        "postgresql://u@h/db?sslmode=verify-full&application_name=gw"
    )


def test_sqlite_remains_the_default(tmp_path):
    settings = Settings(database_path=tmp_path / "x.db")
    assert settings.is_sqlite
    assert settings.database_url.startswith("sqlite+aiosqlite:///")


async def test_second_gateway_on_same_database_refuses_to_start(tmp_path):
    async with database_settings(tmp_path) as settings:
        first = create_app(settings, FakeProviders())
        async with first.router.lifespan_context(first):
            second = create_app(settings, FakeProviders())
            with pytest.raises(RuntimeError, match="already has a running gateway"):
                async with second.router.lifespan_context(second):
                    pass


@postgres_only
async def test_chat_and_report_on_postgres(env):
    app, client, provider, credentials = env
    assert app.state.settings.database_url.startswith("postgresql+asyncpg://")
    response = await client.post(
        "/v1/chat/completions", json=chat(), headers=headers(credentials)
    )
    assert response.status_code == 200, response.text
    health = await client.get("/health")
    assert health.json()["status"] == "ok"


def load_copy_script():
    path = Path(__file__).resolve().parent.parent / "scripts" / "migrate_sqlite_to_pg.py"
    spec = importlib.util.spec_from_file_location("migrate_sqlite_to_pg", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@postgres_only
async def test_copy_script_moves_every_row(tmp_path):
    source = Settings(database_path=tmp_path / "source.db")
    app = create_app(source, FakeProviders())
    async with app.router.lifespan_context(app):
        credentials = await initialize(app.state.db, "test-password-very-long")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(3):
                response = await client.post(
                    "/v1/chat/completions", json=chat(), headers=headers(credentials)
                )
                assert response.status_code == 200
    script = load_copy_script()
    async with database_settings(tmp_path / "pg") as target:
        copied = await script.copy(
            source.database_path, target.database_url_override, replace=False
        )
        assert copied["requests"] == 3
        assert copied["companies"] >= 1
        # A second copy into the now-populated database is refused.
        with pytest.raises(SystemExit):
            await script.copy(source.database_path, target.database_url_override, replace=False)
        # The copied database serves the same keys.
        async with run_app(target, FakeProviders()) as (_, client, _, _):
            response = await client.post(
                "/v1/chat/completions", json=chat(), headers=headers(credentials)
            )
            assert response.status_code == 200, response.text
