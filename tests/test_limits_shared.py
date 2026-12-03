import asyncio
import os
import time
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from conftest import TEST_DATABASE_URL, FakeProviders, chat, database_settings, headers, run_app
from pprouter.errors import GatewayError
from pprouter.main import create_app
from pprouter.models import GatewayRequest
from pprouter.shared_limits import RedisLimits

TEST_REDIS_URL = os.getenv("PPROUTER_TEST_REDIS_URL", "").strip()
redis_only = pytest.mark.skipif(
    not TEST_REDIS_URL, reason="set PPROUTER_TEST_REDIS_URL to run against Redis"
)


def caller(rpm=60, concurrency=4, grant="g1"):
    return SimpleNamespace(grant=SimpleNamespace(id=grant, rpm=rpm, concurrency=concurrency))


def pair(maximum=16, lease=30):
    prefix = "pprouter-test:" + uuid.uuid4().hex[:8]
    return (
        RedisLimits(TEST_REDIS_URL, maximum, lease, prefix=prefix),
        RedisLimits(TEST_REDIS_URL, maximum, lease, prefix=prefix),
    )


@redis_only
async def test_two_processes_share_one_rate_window():
    a, b = pair()
    try:
        admitted = 0
        for i in range(10):
            limits = a if i % 2 else b
            try:
                release = await limits.acquire(caller(rpm=6))
                admitted += 1
                await release()
            except GatewayError as exc:
                assert exc.code == "rate_limit_exceeded" and exc.retry_after >= 1
        assert admitted == 6
    finally:
        await a.close()
        await b.close()


@redis_only
async def test_concurrency_is_shared_and_released():
    a, b = pair()
    try:
        held = [await a.acquire(caller(concurrency=2)), await b.acquire(caller(concurrency=2))]
        with pytest.raises(GatewayError) as blocked:
            await a.acquire(caller(concurrency=2))
        assert blocked.value.code == "concurrency_limit"
        await held[0]()
        await held[0]()  # releasing twice frees one slot only
        again = await b.acquire(caller(concurrency=2))
        with pytest.raises(GatewayError):
            await a.acquire(caller(concurrency=2))
        await again()
        await held[1]()
        assert await a.active() == 0
    finally:
        await a.close()
        await b.close()


@redis_only
async def test_global_maximum_applies_across_grants():
    a, b = pair(maximum=2)
    try:
        first = await a.acquire(caller(grant="g1"))
        second = await b.acquire(caller(grant="g2"))
        with pytest.raises(GatewayError):
            await a.acquire(caller(grant="g3"))
        await first()
        await second()
    finally:
        await a.close()
        await b.close()


@redis_only
async def test_lease_of_a_crashed_process_expires():
    a, b = pair(lease=1)
    try:
        await a.acquire(caller(concurrency=1))  # never released: the process "crashed"
        with pytest.raises(GatewayError):
            await b.acquire(caller(concurrency=1))
        await asyncio.sleep(1.2)
        release = await b.acquire(caller(concurrency=1))
        await release()
    finally:
        await a.close()
        await b.close()


async def test_unreachable_redis_refuses_requests():
    limits = RedisLimits("redis://127.0.0.1:1/0", 16, 30)
    try:
        with pytest.raises(GatewayError) as refused:
            await limits.acquire(caller())
        assert refused.value.status == 503 and refused.value.code == "limits_unavailable"
    finally:
        await limits.close()


async def test_gateway_refuses_to_start_without_redis(tmp_path):
    async with database_settings(tmp_path, redis_url="redis://127.0.0.1:1/0") as settings:
        app = create_app(settings, FakeProviders())
        with pytest.raises(RuntimeError, match="Redis is unreachable"):
            async with app.router.lifespan_context(app):
                pass


@redis_only
@pytest.mark.skipif(not TEST_DATABASE_URL, reason="multi-process needs Postgres")
async def test_two_gateways_share_postgres_and_redis(tmp_path):
    async with database_settings(tmp_path, redis_url=TEST_REDIS_URL) as settings:
        assert settings.multi_process
        async with run_app(settings, FakeProviders()) as (app_a, client_a, _, credentials):
            second = create_app(settings, FakeProviders())
            async with second.router.lifespan_context(second):
                import httpx

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=second), base_url="http://test"
                ) as client_b:
                    for client in (client_a, client_b):
                        response = await client.post(
                            "/v1/chat/completions", json=chat(), headers=headers(credentials)
                        )
                        assert response.status_code == 200, response.text


@redis_only
@pytest.mark.skipif(not TEST_DATABASE_URL, reason="multi-process needs Postgres")
async def test_startup_recovery_spares_requests_another_process_is_running(tmp_path):
    async with database_settings(tmp_path, redis_url=TEST_REDIS_URL) as settings:
        async with run_app(settings, FakeProviders()) as (app, client, _, credentials):
            response = await client.post(
                "/v1/chat/completions", json=chat(), headers=headers(credentials)
            )
            request_id = response.headers["x-request-id"]
            async with app.state.db.session.begin() as session:
                row = await session.get(GatewayRequest, request_id)
                row.status, row.finished_at = "running", None
                old = GatewayRequest(**{
                    c.key: getattr(row, c.key) for c in GatewayRequest.__table__.columns
                    if c.key not in ("id",)
                })
                old.started_at = time.time() - settings.max_request_seconds - 5
                session.add(old)
            await app.state.db.recover(settings.max_request_seconds)
            async with app.state.db.session() as session:
                statuses = dict(
                    (await session.execute(select(GatewayRequest.id, GatewayRequest.status))).all()
                )
            assert statuses[request_id] == "running"
            assert statuses[old.id] == "interrupted"
