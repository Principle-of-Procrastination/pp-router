import json
import shutil
import ssl
from dataclasses import replace

import httpx
import pytest
import pytest_asyncio

from conftest import admin_login, chat, database_settings, headers, run_app
from pprouter.config import Settings
from pprouter.providers import ProviderPool
from sg_fake import FakeSgGateway, make_certificates

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs the openssl CLI")
PRIMARY, SECOND = "pp-a1", "pp-a2"


@pytest.fixture(scope="module")
def sg(tmp_path_factory):
    certs = make_certificates(tmp_path_factory.mktemp("certs"))
    gateway = FakeSgGateway(certs)
    gateway.start()
    yield gateway
    gateway.stop()


HEALTHY = {"healthy": True, "queue": 0, "running": 0, "kv_cache": 0.1}


@pytest.fixture(autouse=True)
def reset(sg):
    pools = {PRIMARY: dict(HEALTHY), SECOND: dict(HEALTHY)}
    sg.state.update(fail={}, pools=pools, health_status=200, calls=[])


def sg_settings(base, sg, **values):
    return replace(
        base,
        sg_api_base=sg.base,
        sg_client_cert=str(sg.certs["client.crt"]),
        sg_client_key=str(sg.certs["client.key"]),
        sg_ca=str(sg.certs["ca.crt"]),
        sg_health_seconds=60,  # tests poll explicitly
        **values,
    )


@pytest_asyncio.fixture
async def gw(tmp_path, sg):
    async with database_settings(tmp_path) as base:
        settings = sg_settings(base, sg)
        pool = ProviderPool(settings)
        async with run_app(settings, pool) as (app, client, _, creds):
            await admin_login(client, creds)
            for model in (PRIMARY, SECOND):
                assert (await client.put(f"/admin/v1/models/{model}/sg", json={})).status_code == 200
                assert (
                    await client.patch(f"/admin/v1/models/{model}", json={"enabled": True})
                ).status_code == 200
            await client.put(
                "/admin/v1/aliases/pp-model",
                json={"deployments": [PRIMARY, SECOND], "identity_prompt": "你是 PP 模型。"},
            )
            grant_id = creds["applications"]["pp_chat"]["grant_id"]
            grant = next(g for g in (await client.get("/admin/v1/grants")).json() if g["id"] == grant_id)
            body = {k: grant[k] for k in ("enabled", "allowed_models", "rpm", "concurrency",
                                          "max_output_tokens", "policy")}
            await client.put(
                f"/admin/v1/grants/{grant_id}",
                json={**body, "allowed_aliases": ["pp-model"], "expose_raw_models": False},
            )
            await client.put(
                f"/admin/v1/companies/{grant['company_id']}/residency",
                json={"residency": "allow_sg", "country": "CN"},
            )
            yield app, client, pool, creds


async def ask(client, creds, **values):
    return await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model", **values)
    )


async def test_call_over_mtls_returns_the_alias(gw, sg):
    _, client, _, creds = gw
    response = await ask(client, creds)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model"] == "pp-model" and "system_fingerprint" not in body
    assert body["choices"][0]["message"]["content"] == "好的"
    assert sg.state["calls"][0]["model"] == PRIMARY
    assert sg.state["calls"][0]["messages"][0] == {"role": "system", "content": "你是 PP 模型。"}


async def test_stream_over_mtls_is_scrubbed(gw, sg):
    _, client, _, creds = gw
    response = await ask(client, creds, stream=True, stream_options={"include_usage": True})
    assert response.status_code == 200, response.text
    events = [json.loads(x[6:]) for x in response.text.splitlines()
              if x.startswith("data: {")]
    assert all(e["model"] == "pp-model" and "system_fingerprint" not in e for e in events)
    assert "vllm" not in response.text
    assert events[-1]["usage"]["total_tokens"] == 15


async def test_server_refuses_clients_without_a_certificate(sg):
    plain = httpx.AsyncClient(verify=ssl.create_default_context(cafile=str(sg.certs["ca.crt"])))
    try:
        with pytest.raises(httpx.HTTPError):
            response = await plain.get(sg.base.removesuffix("/v1") + "/health")
            response.raise_for_status()
    finally:
        await plain.aclose()


async def test_overloaded_pool_is_skipped_before_calling_it(gw, sg):
    _, client, pool, creds = gw
    sg.state["pools"] = {
        PRIMARY: {"healthy": True, "queue": 500},
        SECOND: {"healthy": True, "queue": 0},
    }
    await pool.sg_health.poll()
    response = await ask(client, creds)
    assert response.status_code == 200, response.text
    assert [c["model"] for c in sg.state["calls"]] == [SECOND]


async def test_503_from_a_pool_retries_the_next_deployment(gw, sg):
    _, client, _, creds = gw
    sg.state["fail"] = {PRIMARY: 503}
    response = await ask(client, creds)
    assert response.status_code == 200, response.text
    assert response.json()["model"] == "pp-model"
    assert [c["model"] for c in sg.state["calls"]] == [PRIMARY, SECOND]


async def test_failing_health_routes_around_singapore(gw, sg):
    _, client, pool, creds = gw
    sg.state["health_status"] = 500
    for _ in range(3):
        await pool.sg_health.poll()
    response = await ask(client, creds)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "no_eligible_model"
    assert sg.state["calls"] == []
    sg.state["health_status"] = 200
    sg.state["pools"] = {PRIMARY: {"healthy": True, "queue": 0}}
    await pool.sg_health.poll()
    assert (await ask(client, creds)).status_code == 200


async def test_reasoning_requests_do_not_go_to_models_without_it(gw, sg):
    _, client, _, creds = gw
    response = await ask(client, creds, thinking={"type": "enabled"})
    assert response.status_code == 400
    assert sg.state["calls"] == []


def test_settings_insist_on_https_and_certificate_files(tmp_path, sg):
    base = Settings(database_path=tmp_path / "x.db")
    with pytest.raises(ValueError, match="https"):
        replace(sg_settings(base, sg), sg_api_base="http://10.0.0.1/v1").check_sg()
    with pytest.raises(ValueError, match="PP_SG_CLIENT_KEY"):
        replace(sg_settings(base, sg), sg_client_key=str(tmp_path / "missing.key")).check_sg()
    sg_settings(base, sg).check_sg()


async def test_malformed_health_marks_pools_unavailable(gw, sg):
    _, _, pool, _ = gw
    sg.state["pools"] = {PRIMARY: {"healthy": True, "queue": "lots"}, SECOND: "broken"}
    await pool.sg_health.poll()
    assert not pool.sg_health.available(PRIMARY)
    assert not pool.sg_health.available(SECOND)
