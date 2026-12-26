import json

import httpx
import pytest
import pytest_asyncio

from conftest import admin_login, chat, database_settings, headers, run_app
from pprouter.bootstrap import register_gemini
from pprouter.catalog import GEMINI_NEON, MODEL_IDS
from pprouter.config import Settings
from pprouter.providers import normalize_usage
from pprouter.safety import TencentTextModeration
from test_aliases import setup_alias
from test_residency import set_access, set_residency
from test_safety import FakeModeration, keyword_file, sse_content

MODEL = GEMINI_NEON
PATH = f"/admin/v1/models/{MODEL}"
KEY = "test-gemini-key"
USAGE = {"prompt_tokens": 38, "completion_tokens": 2, "total_tokens": 60}


def test_neon_usage_is_scoped_and_avoids_double_counting():
    def normalize(raw):
        return normalize_usage(raw, provider="gemini", model=MODEL)

    assert not normalize_usage(USAGE, provider="kimi", model=MODEL)["usage_known"]
    assert not normalize_usage(USAGE, provider="gemini", model="other")["usage_known"]
    for total in (None, True, -1, 39, 40000):
        assert not normalize(dict(USAGE, total_tokens=total))["usage_known"]
    assert not normalize({"prompt_tokens": 38, "total_tokens": 60})["usage_known"]
    assert not normalize(dict(USAGE, reasoning_tokens=17))["usage_known"]
    for count in (2, 22):
        usage = normalize(dict(USAGE, completion_tokens=count, reasoning_tokens=20))
        assert usage["output_tokens"] == 22 and usage["reasoning_tokens"] == 20
        assert usage["total_tokens"] == 60


@pytest_asyncio.fixture(params=["off", "required"])
async def neon(tmp_path, monkeypatch, request):
    moderation = FakeModeration()
    monkeypatch.setattr(TencentTextModeration, "check", moderation.check)
    options = {}
    if request.param == "required":
        options = dict(
            safety="required",
            keywords_path=str(keyword_file(tmp_path)),
            tms_secret_id="test",
            tms_secret_key="test",
        )
    async with database_settings(tmp_path, gemini_api_key=KEY, **options) as settings:
        async with run_app(settings, None) as (app, client, _, creds):
            assert (app.state.safety is None) == (request.param == "off")
            await admin_login(client, creds)
            yield app, client, creds, moderation


async def grant_neon(client, creds):
    gid = creds["applications"]["pp_chat"]["grant_id"]
    response = await client.put(
        f"/admin/v1/grants/{gid}", json={"allowed_models": [*MODEL_IDS, MODEL]}
    )
    assert response.status_code == 200, response.text


async def enable(client, creds):
    await grant_neon(client, creds)
    await set_access(client, MODEL, "C", ["KR"])
    await set_residency(client, creds, "allow_sg", "KR")
    assert (await client.patch(PATH, json={"enabled": True})).status_code == 200


async def listed(client, creds):
    return [
        m["id"] for m in (await client.get("/v1/models", headers=headers(creds))).json()["data"]
    ]


def test_neon_accepts_default_config_without_moderation(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.delenv("PP_SAFETY", raising=False)
    monkeypatch.setattr("pprouter.config.load_dotenv", lambda *_: None)
    settings = Settings.from_env()
    assert settings.configured("gemini") and settings.safety == "off"
    monkeypatch.setenv("PP_SAFETY", "required")
    monkeypatch.setenv("PP_KEYWORDS_PATH", "")
    with pytest.raises(ValueError, match="PP_KEYWORDS_PATH"):
        Settings.from_env()
    assert KEY not in repr(Settings(gemini_api_key=KEY))
    assert not Settings(moonshot_api_key="other").configured("gemini")


async def test_unconfigured_neon_is_absent(env):
    _, client, _, creds = env
    await admin_login(client, creds)
    assert not (await client.get("/health")).json()["providers"]["gemini"]
    assert MODEL not in [m["id"] for m in (await client.get("/admin/v1/models")).json()]
    assert (await client.put(PATH + "/sg", json={})).status_code == 400


async def test_default_mode_limits_raw_and_alias_access_to_korea(neon):
    app, client, creds, _ = neon
    await enable(client, creds)
    await setup_alias(client, creds, deployments=[MODEL])
    await set_access(client, MODEL, "C", ["KR", "JP"])
    assert set(await listed(client, creds)) == {MODEL, "pp-model"}
    await set_residency(client, creds, "allow_sg", "JP")
    if app.state.settings.safety == "required":
        assert set(await listed(client, creds)) == {MODEL, "pp-model"}
    else:
        assert not await listed(client, creds)
        for name in (MODEL, "pp-model"):
            r = await client.post("/v1/chat/completions", headers=headers(creds), json=chat(name))
            assert r.status_code == 400


async def test_neon_permissions_survive_startup_and_do_not_expand_auto(neon):
    app, client, creds, _ = neon
    response = await client.get("/health")
    assert response.json()["providers"]["gemini"] and KEY not in response.text
    row = next(m for m in (await client.get("/admin/v1/models")).json() if m["id"] == MODEL)
    assert row["configured"] and not row["enabled"] and row["access_class"] == "C"
    assert not row["permitted_countries"] and not row["tools"]
    assert not app.state.providers.configured("gemini", model_id="gemini-other")
    for access, countries in (("D", ["*"]), ("B", ["KR"]), ("C", ["CN"]), ("C", ["*"])):
        r = await client.put(
            PATH + "/access", json={"access_class": access, "permitted_countries": countries}
        )
        assert r.status_code == 400
    await set_access(client, MODEL, "C", ["KR"])
    await set_residency(client, creds, "allow_sg", "KR")
    await client.patch(PATH, json={"enabled": True})
    assert not await listed(client, creds)
    await grant_neon(client, creds)
    await register_gemini(app.state.db)
    assert await listed(client, creds) == [MODEL]
    r = await client.post("/v1/chat/completions", headers=headers(creds), json=chat("auto"))
    assert r.json()["error"]["code"] == "no_eligible_model"
    for residency, country in (("cn_only", "KR"), ("allow_sg", "SG"), ("allow_sg", "CN")):
        await set_residency(client, creds, residency, country)
        assert not await listed(client, creds)
        r = await client.post("/v1/chat/completions", headers=headers(creds), json=chat(MODEL))
        assert r.json()["error"]["code"] == "model_unavailable"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [200, 402])
async def test_neon_sdk_request_and_accounting(neon, monkeypatch, stream, status):
    app, client, creds, moderation = neon
    await enable(client, creds)
    calls = []

    async def respond(transport, request):
        assert (
            str(request.url)
            == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        )
        assert request.headers["Authorization"] == "Bearer " + KEY
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["model"] == MODEL and payload["max_tokens"] == 128
        assert payload["reasoning_effort"] == "medium"
        assert "thinking" not in payload and "user_id" not in payload and "user" not in payload
        assert not {"safetySettings", "safety_settings", "extra_body", "google"} & payload.keys()
        assert payload["messages"] == [{"role": "user", "content": "Hello"}]
        if status == 402:
            return httpx.Response(402, json=[{"error": {"code": 402, "message": KEY}}])
        body = {
            "id": "completion-id",
            "model": MODEL,
            "object": "chat.completion.chunk" if stream else "chat.completion",
            "created": 1,
            "usage": USAGE,
            "choices": [
                {
                    "index": 0,
                    "delta" if stream else "message": {"role": "assistant", "content": "OK"},
                    "finish_reason": "stop",
                }
            ],
        }
        if stream:
            assert payload["stream"] and payload["stream_options"]["include_usage"]
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    body = chat(MODEL, stream=stream, max_tokens=128, reasoning_effort="medium", user="external")
    if stream:
        body["stream_options"] = {"include_usage": True}
    r = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert len(calls) == 1 and KEY not in r.text
    detail = await client.get("/admin/v1/requests/" + r.headers["x-request-id"])
    assert KEY not in detail.text
    (attempt,) = detail.json()["attempts"]
    assert attempt["provider"] == "gemini"
    if status == 402:
        assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_payment_required"
        assert attempt["status"] == "failed" and not attempt["usage_known"]
        return
    assert r.status_code == 200 and attempt["raw_usage"] == USAGE
    assert attempt["usage_known"] and attempt["reasoning_tokens"] is None
    report = await client.get("/admin/v1/reports/monthly", params={"provider": "gemini"})
    summary = report.json()["summary"]
    assert summary["input_tokens"] == 38 and summary["output_tokens"] == 22
    assert summary["total_tokens"] == 60 and summary["usage_unknown"] == 0
    if app.state.settings.safety == "required":
        assert any("Hello" in v for v in moderation.seen) and "OK" in moderation.seen
    else:
        assert not moderation.seen
    if stream:
        events, content = sse_content(r.text)
        assert content == "OK" and events[-1]["usage"] == USAGE
    else:
        assert r.json()["choices"][0]["message"]["content"] == "OK"


async def test_neon_rejects_incompatible_modes_and_tools(neon):
    _, client, creds, _ = neon
    await enable(client, creds)
    for params in (
        {"reasoning_effort": "none"},
        {"reasoning_effort": "minimal"},
        {"reasoning_effort": "max"},
        {"thinking": {"type": "disabled"}},
        {"tools": [{"type": "function", "function": {"name": "example"}}]},
        {"messages": [{"role": "tool", "tool_call_id": "t1", "content": "hello"}]},
    ):
        r = await client.post(
            "/v1/chat/completions", headers=headers(creds), json=chat(MODEL, **params)
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "model_unavailable"
