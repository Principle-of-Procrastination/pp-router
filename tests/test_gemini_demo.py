import json
from dataclasses import replace

import httpx
import pytest
import pytest_asyncio

from conftest import admin_login, chat, database_settings, headers, run_app
from pprouter.config import Settings
from pprouter.gemini import request_body
from pprouter.main import create_app
from test_aliases import setup_alias
from test_gemini import MODEL, enable, listed
from test_residency import set_access, set_residency
from test_safety import BLOCKED_TERM, keyword_file, sse_content


def test_demo_needs_valid_mode_key_and_keyword_file(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "example")
    monkeypatch.setenv("PP_GEMINI_DEMO_SAFETY", "local_google")
    monkeypatch.setenv("PP_SAFETY", "off")
    monkeypatch.setenv("PP_KEYWORDS_PATH", "")
    with pytest.raises(ValueError, match="PP_KEYWORDS_PATH"):
        Settings.from_env()
    monkeypatch.setenv("PP_KEYWORDS_PATH", str(keyword_file(tmp_path)))
    settings = Settings.from_env()
    assert settings.gemini_demo_safety == "local_google"
    for kwargs in (
        {"gemini_demo_safety": "unknown"},
        {"gemini_api_key": ""},
        {"safety": "required"},
        {"sg_api_base": "https://example.com"},
        {"keywords_path": ""},
    ):
        with pytest.raises(ValueError):
            create_app(replace(settings, **kwargs))


async def test_empty_keyword_file_blocks_startup(tmp_path):
    async with database_settings(
        tmp_path,
        gemini_api_key="test",
        gemini_demo_safety="local_google",
        keywords_path=str(keyword_file(tmp_path, ())),
    ) as settings:
        with pytest.raises(ValueError, match="no terms"):
            async with run_app(settings, None):
                pytest.fail("Started without any keywords")


@pytest_asyncio.fixture
async def demo(tmp_path, monkeypatch):
    calls = []
    state = {"text": "OK", "finish": "STOP", "status": 200}

    async def mock(transport, request):
        raw = json.loads(request.content)
        calls.append(request.url.host)
        if request.url.host == "api.moonshot.cn":
            assert "safetySettings" not in raw and "x-goog-api-key" not in request.headers
            if state.get("retry"):
                return httpx.Response(429, json={"error": {"message": "rate limited"}})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": BLOCKED_TERM},
                            "finish_reason": "stop",
                        }
                    ],
                    "model": "kimi-k3.1-pro",
                    "id": "demo",
                    "created": 1,
                    "object": "chat.completion",
                },
            )
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.headers["x-goog-api-key"] == "test-key"
        assert "authorization" not in request.headers
        assert {s["category"] for s in raw["safetySettings"]} == {
            "HARM_CATEGORY_HARASSMENT",
            "HARM_CATEGORY_HATE_SPEECH",
            "HARM_CATEGORY_SEXUALLY_EXPLICIT",
            "HARM_CATEGORY_DANGEROUS_CONTENT",
        }
        assert all(s["threshold"] == "BLOCK_MEDIUM_AND_ABOVE" for s in raw["safetySettings"])
        stream = request.url.params.get("alt") == "sse"
        method = "streamGenerateContent" if stream else "generateContent"
        assert request.url.path == f"/v1beta/models/{MODEL}:{method}"
        assert raw["contents"] == [{"role": "user", "parts": [{"text": "Hello"}]}]
        if state["status"] == "timeout":
            raise httpx.ReadTimeout("test-key")
        if state["status"] != 200:
            return httpx.Response(state["status"], json={"error": {"message": "test-key"}})
        candidate = {
            "content": {"parts": [{"thought": True, "text": "internal"}, {"text": state["text"]}]},
            "finishReason": state["finish"],
        }
        data = {
            "candidates": [candidate],
            "usageMetadata": {
                "promptTokenCount": 38,
                "candidatesTokenCount": 2,
                "thoughtsTokenCount": 19,
                "totalTokenCount": 59,
            },
        }
        if stream:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps(data) + "\n\n",
            )
        return httpx.Response(200, json=data)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    async with database_settings(
        tmp_path,
        gemini_api_key="test-key",
        gemini_demo_safety="local_google",
        keywords_path=str(keyword_file(tmp_path)),
        moonshot_api_key="another-key",
    ) as settings:
        async with run_app(settings, None) as (app, client, _, creds):
            await admin_login(client, creds)
            await enable(client, creds)
            yield app, client, creds, state, calls


async def ask(client, creds, model=MODEL, **params):
    return await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat(model, **params)
    )


async def test_demo_is_kr_only_for_direct_models_and_aliases(demo):
    _, client, creds, _, calls = demo
    await setup_alias(client, creds, deployments=[MODEL])
    await set_access(client, MODEL, "C", ["KR", "JP"])
    assert set(await listed(client, creds)) >= {MODEL, "pp-model"}
    await set_residency(client, creds, "allow_sg", "JP")
    assert not set(await listed(client, creds)) & {MODEL, "pp-model"}
    for name in (MODEL, "pp-model"):
        assert (await ask(client, creds, name)).status_code == 400
    assert not calls


async def test_only_neon_has_demo_checks(demo):
    app, client, creds, _, calls = demo
    messages = [{"role": "user", "content": BLOCKED_TERM}]
    assert (await ask(client, creds, messages=messages)).json()["error"][
        "code"
    ] == "content_blocked"
    assert not calls
    domestic = await ask(client, creds, "kimi-k3.1-pro", messages=messages)
    assert domestic.status_code == 200 and BLOCKED_TERM in domestic.text
    assert calls == ["api.moonshot.cn"]
    app.state.gateway.safety = None
    assert (await ask(client, creds)).status_code == 503
    assert calls == ["api.moonshot.cn"]


async def test_demo_checks_apply_to_alias_fallback(demo):
    _, client, creds, state, calls = demo
    state["retry"] = True
    await setup_alias(client, creds, deployments=["kimi-k3.1-pro", MODEL])
    messages = [{"role": "user", "content": BLOCKED_TERM}]
    response = await ask(client, creds, "pp-model", messages=messages)
    assert response.json()["error"]["code"] == "content_blocked"
    assert calls == ["api.moonshot.cn"]


def test_demo_maps_native_json_and_reasoning():
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    body = request_body(
        {
            "messages": [
                {"role": "system", "content": "JSON only"},
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "OK"},
                {"role": "user", "content": [{"type": "text", "text": "go"}]},
            ],
            "max_tokens": 64,
            "reasoning_effort": "low",
            "response_format": {"type": "json_schema", "json_schema": {"schema": schema}},
        }
    )
    assert body["systemInstruction"] == {"parts": [{"text": "JSON only"}]}
    assert [part["role"] for part in body["contents"]] == ["user", "model", "user"]
    assert body["generationConfig"] == {
        "maxOutputTokens": 64,
        "responseMimeType": "application/json",
        "responseJsonSchema": schema,
        "thinkingConfig": {"thinkingLevel": "LOW"},
    }


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("blocked", ["keyword", "provider", None])
async def test_demo_native_response_and_moderation(demo, stream, blocked):
    _, client, creds, state, calls = demo
    if blocked == "keyword":
        state["text"] = BLOCKED_TERM
    if blocked == "provider":
        state.update(finish="SAFETY", text="filtered content")
    response = await ask(client, creds, stream=stream)
    assert response.status_code == 200
    assert calls == ["generativelanguage.googleapis.com"]
    assert all(
        s not in response.text for s in ["test-key", "internal", "filtered content", BLOCKED_TERM]
    )
    if stream:
        events, text = sse_content(response.text)
        assert "[DONE]" in response.text
        reason = events[-1]["choices"][0]["finish_reason"]
    else:
        choice = response.json()["choices"][0]
        reason = choice["finish_reason"]
        text = choice["message"]["content"]
    assert reason == ("content_filter" if blocked else "stop")
    assert (text == "OK") == (not blocked)
    summary = (await client.get("/admin/v1/reports/monthly")).json()["summary"]
    assert summary["total_tokens"] == 59 and summary["reasoning_tokens"] == 19


@pytest.mark.parametrize(
    "status,code", [(402, "upstream_payment_required"), ("timeout", "upstream_timeout")]
)
async def test_demo_upstream_errors_are_sanitized(demo, status, code):
    _, client, creds, state, calls = demo
    state["status"] = status
    response = await ask(client, creds, stream=True)
    assert response.json()["error"]["code"] == code and "test-key" not in response.text
    assert len(calls) == 1
