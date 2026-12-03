import json

from sqlalchemy import select

from conftest import USAGE, admin_login, chat, headers
from pprouter.models import Attempt, CompanyApplication, GatewayRequest
from pprouter.providers import UpstreamFailure

IDENTITY = "你是 PP 模型，由懒人原则提供。"
VENDOR_WORDS = ("deepseek", "kimi", "moonshot", "fingerprint", "service_tier")


async def setup_alias(client, creds, *, expose_raw=True, grant="pp_chat", deployments=None):
    await admin_login(client, creds)
    response = await client.put(
        "/admin/v1/aliases/pp-model",
        json={
            "description": "PP 模型",
            "deployments": deployments or ["kimi-k3.1-pro", "deepseek-flash"],
            "identity_prompt": IDENTITY,
        },
    )
    assert response.status_code == 200, response.text
    grant_id = creds["applications"][grant]["grant_id"]
    current = next(
        g for g in (await client.get("/admin/v1/grants")).json() if g["id"] == grant_id
    )
    settings = {
        key: current[key]
        for key in ("enabled", "allowed_models", "rpm", "concurrency", "max_output_tokens", "policy")
    }
    response = await client.put(
        f"/admin/v1/grants/{grant_id}",
        json={**settings, "allowed_aliases": ["pp-model"], "expose_raw_models": expose_raw},
    )
    assert response.status_code == 200, response.text


def vendor_body(model):
    return {
        "id": "provider-id",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "system_fingerprint": "fp_deepseek_build_42",
        "service_tier": "default",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "你好"},
                "finish_reason": "stop",
            }
        ],
        "usage": USAGE,
    }


def vendor_chunks(model):
    base = {"object": "chat.completion.chunk", "created": 1, "model": model,
            "system_fingerprint": "fp_kimi_build_7"}
    return [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "你"},
                              "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {"content": "好"}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": USAGE},
    ]


async def test_alias_answer_names_the_alias_and_carries_no_vendor_fields(env):
    app, client, provider, creds = env
    await setup_alias(client, creds)
    provider.results.append(vendor_body("kimi-k3.1-pro"))
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model"] == "pp-model"
    assert set(body) <= {"id", "object", "created", "model", "choices", "usage"}
    assert not any(word in response.text.lower() for word in VENDOR_WORDS)
    model_id, payload = provider.calls[-1]
    assert model_id == "kimi-k3.1-pro"
    assert payload["messages"][0] == {"role": "system", "content": IDENTITY}
    async with app.state.db.session() as session:
        row = await session.get(GatewayRequest, response.headers["x-request-id"])
        assert row.requested_model == "pp-model" and row.actual_model == "kimi-k3.1-pro"
        assert row.routing["alias"] == "pp-model"


async def test_alias_stream_names_the_alias_in_every_chunk(env):
    _, client, provider, creds = env
    await setup_alias(client, creds)
    provider.chunks = vendor_chunks("kimi-k3.1-pro")
    response = await client.post(
        "/v1/chat/completions",
        headers=headers(creds),
        json=chat("pp-model", stream=True, stream_options={"include_usage": True}),
    )
    assert response.status_code == 200, response.text
    events = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert events and all(e["model"] == "pp-model" for e in events)
    assert all(set(e) <= {"id", "object", "created", "model", "choices", "usage"} for e in events)
    assert "".join(
        c["delta"].get("content", "") for e in events for c in e["choices"]
    ) == "你好"
    assert not any(word in response.text.lower() for word in VENDOR_WORDS)


async def test_alias_falls_back_to_its_next_deployment(env):
    app, client, provider, creds = env
    await setup_alias(client, creds)
    provider.results.append(UpstreamFailure("upstream_rate_limit", 429, True))
    provider.results.append(vendor_body("deepseek-flash"))
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 200, response.text
    assert response.json()["model"] == "pp-model"
    assert [c[0] for c in provider.calls] == ["kimi-k3.1-pro", "deepseek-flash"]
    async with app.state.db.session() as session:
        attempts = list(
            await session.scalars(
                select(Attempt)
                .where(Attempt.request_id == response.headers["x-request-id"])
                .order_by(Attempt.ordinal)
            )
        )
    assert [a.model for a in attempts] == ["kimi-k3.1-pro", "deepseek-flash"]


async def test_hidden_raw_models_expose_only_aliases(env):
    _, client, _, creds = env
    await setup_alias(client, creds, expose_raw=False)
    listing = await client.get("/v1/models", headers=headers(creds))
    assert [m["id"] for m in listing.json()["data"]] == ["pp-model"]
    assert listing.json()["data"][0]["owned_by"] == "pp"
    assert not any(word in listing.text.lower() for word in VENDOR_WORDS)
    for model in ("deepseek-flash", "kimi-k3.1-pro", "auto"):
        response = await client.post(
            "/v1/chat/completions", headers=headers(creds), json=chat(model)
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "model_unavailable"
        assert not any(word in response.text.lower() for word in VENDOR_WORDS[2:])


async def test_existing_grants_keep_raw_models_and_auto(env):
    _, client, _, creds = env
    await setup_alias(client, creds, expose_raw=True)
    ids = [m["id"] for m in (await client.get("/v1/models", headers=headers(creds))).json()["data"]]
    assert ids[0] == "pp-model" and "auto" in ids and "deepseek-flash" in ids
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("deepseek-flash")
    )
    assert response.json()["model"] == "deepseek-flash"


async def test_alias_needs_a_grant(env):
    _, client, _, creds = env
    await setup_alias(client, creds, grant="pp_chat")
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds, "pp_code"), json=chat("pp-model")
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "model_unavailable"


async def test_admin_validates_aliases(env):
    app, client, _, creds = env
    await admin_login(client, creds)
    bad = [
        ("pp-model", {"deployments": ["no-such-model"]}),
        ("deepseek-flash", {"deployments": ["kimi-k3.1-pro"]}),
        ("auto", {"deployments": ["kimi-k3.1-pro"]}),
        ("Bad Name", {"deployments": ["kimi-k3.1-pro"]}),
        ("pp-model", {"deployments": ["kimi-k3.1-pro", "kimi-k3.1-pro"]}),
    ]
    for name, body in bad:
        response = await client.put(f"/admin/v1/aliases/{name}", json=body)
        assert response.status_code == 400, (name, response.text)
    grant_id = creds["applications"]["pp_chat"]["grant_id"]
    response = await client.put(
        f"/admin/v1/grants/{grant_id}", json={"allowed_aliases": ["missing-alias"]}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_alias"
    ok = await client.put("/admin/v1/aliases/pp-fast", json={"deployments": ["deepseek-flash"]})
    assert ok.status_code == 200
    audit = (await client.get("/admin/v1/audit")).json()
    assert any(a["action"] == "alias.create" and a["target"] == "pp-fast" for a in audit)
    async with app.state.db.session() as session:
        grant = await session.get(CompanyApplication, grant_id)
        assert grant.allowed_aliases == []


async def test_scrub_reaches_inside_choices_and_usage(env):
    _, client, provider, creds = env
    await setup_alias(client, creds)
    body = vendor_body("kimi-k3.1-pro")
    body["choices"][0]["logprobs"] = {"content": [{"token": "x"}]}
    body["choices"][0]["message"]["reasoning_content"] = "internal chain"
    body["usage"] = {**body["usage"], "prompt_cache_hit_tokens": 7,
                     "completion_tokens_details": {"reasoning_tokens": 4}}
    provider.results.append(body)
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    out = response.json()
    assert set(out["choices"][0]) <= {"index", "message", "finish_reason"}
    assert set(out["choices"][0]["message"]) <= {"role", "content", "tool_calls"}
    assert set(out["usage"]) == {"prompt_tokens", "completion_tokens", "total_tokens"}
    assert "cache" not in response.text and "internal chain" not in response.text
