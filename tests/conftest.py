import copy
import json
import os
import uuid
from collections import deque
from contextlib import asynccontextmanager

import asyncpg
import httpx
import pytest_asyncio

from pprouter.bootstrap import initialize
from pprouter.config import Settings
from pprouter.db import lock_dsn
from pprouter.main import create_app
from pprouter.providers import Result

USAGE = {
    "prompt_tokens": 20,
    "completion_tokens": 10,
    "total_tokens": 30,
    "prompt_cache_hit_tokens": 7,
    "completion_tokens_details": {"reasoning_tokens": 4},
}


class FakeStream:
    upstream_id = "upstream-stream"

    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


class FakeProviders:
    def __init__(self):
        self.calls = []
        self.results = deque()
        self.classification = None
        self.chunks = None
        self.streams = []
        self.available = {"deepseek", "kimi"}

    def configured(self, name, *, model_id=None):
        return name in self.available

    async def complete(self, model, payload, timeout):
        self.calls.append((model.id, copy.deepcopy(payload)))
        if payload["messages"][0].get("role") == "system" and payload["messages"][0].get(
            "content", ""
        ).startswith("You are a routing classifier"):
            data = self.classification or {
                "task": "general",
                "needs_reasoning": False,
                "model": "deepseek-flash",
                "reason": "general_task",
            }
            if isinstance(data, Exception):
                raise data
            return Result(
                {
                    "model": model.id,
                    "choices": [{"message": {"content": json.dumps(data)}}],
                    "usage": USAGE,
                },
                "classifier-id",
            )
        if self.results:
            result = self.results.popleft()
            if isinstance(result, Exception):
                raise result
            return Result(result, "upstream-id")
        return Result(
            {
                "id": "provider-id",
                "object": "chat.completion",
                "created": 1,
                "model": model.id,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Hello",
                            "reasoning_content": "private reasoning",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": USAGE,
            },
            "upstream-id",
        )

    async def stream(self, model, payload, timeout):
        self.calls.append((model.id, payload))
        chunks = self.chunks or [
            {
                "object": "chat.completion.chunk",
                "created": 1,
                "model": model.id,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "Hello"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "object": "chat.completion.chunk",
                "created": 1,
                "model": model.id,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": USAGE,
            },
        ]
        stream = FakeStream(chunks)
        self.streams.append(stream)
        return stream

    async def close(self):
        pass


# Set to a postgresql:// URL (a role allowed to CREATE DATABASE) to run the suite on Postgres.
TEST_DATABASE_URL = os.getenv("PPROUTER_TEST_DATABASE_URL", "").strip()


@asynccontextmanager
async def database_settings(tmp_path, **values):
    """Settings for a fresh database: SQLite in tmp_path, or a new Postgres database."""
    if not TEST_DATABASE_URL:
        yield Settings(database_path=tmp_path / "test.db", **values)
        return
    rest, _, query = TEST_DATABASE_URL.partition("://")[2].partition("?")
    suffix = "?" + query if query else ""  # keep e.g. ssl=require on every test database
    name = "pprouter_test_" + uuid.uuid4().hex[:12]
    admin = await asyncpg.connect(lock_dsn(TEST_DATABASE_URL))
    await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        root = "postgresql://" + (rest.rsplit("/", 1)[0] if "/" in rest else rest)
        yield Settings(
            database_path=tmp_path / "unused.db",
            database_url_override=f"{root}/{name}{suffix}",
            **values,
        )
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()


@pytest_asyncio.fixture
async def env(tmp_path):
    provider = FakeProviders()
    async with database_settings(tmp_path) as settings:
        async with run_app(settings, provider) as running:
            yield running


@asynccontextmanager
async def run_app(settings, provider):
    app = create_app(settings, provider)
    async with app.router.lifespan_context(app):
        credentials = await initialize(app.state.db, "test-password-very-long")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield app, client, provider, credentials


async def admin_login(client, credentials):
    response = await client.post("/admin/v1/auth/login", json=credentials["admin"])
    assert response.status_code == 200, response.text
    client.headers["x-csrf-token"] = response.json()["csrf_token"]


def headers(credentials, code="pp_chat"):
    return {"Authorization": "Bearer " + credentials["applications"][code]["api_key"]}


def chat(model="deepseek-flash", **values):
    return {"model": model, "messages": [{"role": "user", "content": "Hello"}], **values}
