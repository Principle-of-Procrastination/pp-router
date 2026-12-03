from conftest import admin_login, chat, headers
from test_aliases import setup_alias

SG_MODEL = "kimi-k3.1-pro"  # stands in for a Singapore-hosted class A deployment
DOMESTIC = "deepseek-flash"


async def company_id(client, creds):
    grant_id = creds["applications"]["pp_chat"]["grant_id"]
    grants = (await client.get("/admin/v1/grants")).json()
    return next(g["company_id"] for g in grants if g["id"] == grant_id)


async def set_access(client, model, access_class, countries=("*",)):
    response = await client.put(
        f"/admin/v1/models/{model}/access",
        json={"access_class": access_class, "permitted_countries": list(countries)},
    )
    assert response.status_code == 200, response.text


async def set_residency(client, creds, residency, country="CN"):
    cid = await company_id(client, creds)
    response = await client.put(
        f"/admin/v1/companies/{cid}/residency", json={"residency": residency, "country": country}
    )
    assert response.status_code == 200, response.text


def upstream_models(provider):
    return [m for m, payload in provider.calls if not is_classifier(payload)]


def is_classifier(payload):
    first = payload["messages"][0]
    return first.get("role") == "system" and str(first.get("content", "")).startswith(
        "You are a routing classifier"
    )


async def test_cn_only_skips_non_domestic_deployments(env):
    app, client, provider, creds = env
    await setup_alias(client, creds, deployments=[SG_MODEL, DOMESTIC])
    await set_access(client, SG_MODEL, "A")
    for _ in range(20):
        response = await client.post(
            "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
        )
        assert response.status_code == 200, response.text
        assert response.json()["model"] == "pp-model"
    assert set(upstream_models(provider)) == {DOMESTIC}
    detail = await client.get(f"/admin/v1/requests/{response.headers['x-request-id']}")
    routing = detail.json()["routing"]
    assert routing["residency"] == "cn_only" and routing["access_class"] == "D"


async def test_cn_only_never_reaches_singapore_even_when_it_is_the_only_deployment(env):
    _, client, provider, creds = env
    await setup_alias(client, creds, deployments=[SG_MODEL])
    await set_access(client, SG_MODEL, "A")
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "no_eligible_model"
    assert SG_MODEL not in upstream_models(provider)


async def test_cn_only_refuses_an_explicit_non_domestic_model(env):
    _, client, provider, creds = env
    await admin_login(client, creds)
    await set_access(client, SG_MODEL, "A")
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=chat(SG_MODEL))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "model_unavailable"
    assert provider.calls == []


async def test_allow_sg_uses_singapore_first(env):
    _, client, provider, creds = env
    await setup_alias(client, creds, deployments=[SG_MODEL, DOMESTIC])
    await set_access(client, SG_MODEL, "A")
    await set_residency(client, creds, "allow_sg")
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 200, response.text
    assert upstream_models(provider) == [SG_MODEL]


async def test_class_c_is_never_served_to_china(env):
    _, client, provider, creds = env
    await setup_alias(client, creds, deployments=[SG_MODEL])
    await set_access(client, SG_MODEL, "C", ["SG", "JP"])
    await set_residency(client, creds, "allow_sg", "CN")
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 400 and provider.calls == []
    await set_residency(client, creds, "allow_sg", "SG")
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 200, response.text
    assert upstream_models(provider) == [SG_MODEL]


async def test_class_b_needs_the_company_country_on_its_list(env):
    _, client, provider, creds = env
    await setup_alias(client, creds, deployments=[SG_MODEL])
    await set_access(client, SG_MODEL, "B", ["SG"])
    await set_residency(client, creds, "allow_sg", "CN")
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 400 and provider.calls == []
    await set_access(client, SG_MODEL, "B", ["SG", "CN"])
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code == 200, response.text


async def test_classifier_is_bound_by_residency(env):
    _, client, provider, creds = env
    await admin_login(client, creds)
    await set_access(client, DOMESTIC, "A")  # the classifier model is now non-domestic
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=chat("auto"))
    assert response.status_code == 200, response.text
    assert not any(is_classifier(payload) for _, payload in provider.calls)
    assert DOMESTIC not in upstream_models(provider)


async def test_admin_rejects_unsafe_access_settings(env):
    _, client, _, creds = env
    await admin_login(client, creds)
    for body in (
        {"access_class": "C", "permitted_countries": ["CN"]},
        {"access_class": "C", "permitted_countries": ["*"]},
        {"access_class": "B", "permitted_countries": ["china"]},
        {"access_class": "E", "permitted_countries": ["SG"]},
    ):
        response = await client.put(f"/admin/v1/models/{SG_MODEL}/access", json=body)
        assert response.status_code == 400, body
    cid = await company_id(client, creds)
    bad = await client.put(
        f"/admin/v1/companies/{cid}/residency", json={"residency": "anywhere", "country": "CN"}
    )
    assert bad.status_code == 400
    await set_residency(client, creds, "allow_sg", "CN")
    audit = (await client.get("/admin/v1/audit")).json()
    entry = next(a for a in audit if a["action"] == "company.residency")
    assert entry["details"]["before"]["residency"] == "cn_only"
    assert entry["details"]["after"]["residency"] == "allow_sg"


async def test_models_list_hides_aliases_a_company_cannot_use(env):
    _, client, _, creds = env
    await setup_alias(client, creds, deployments=[SG_MODEL])
    await set_access(client, SG_MODEL, "A")
    listing = (await client.get("/v1/models", headers=headers(creds))).json()["data"]
    assert "pp-model" not in [m["id"] for m in listing]
    assert SG_MODEL not in [m["id"] for m in listing]
    await set_residency(client, creds, "allow_sg")
    listing = (await client.get("/v1/models", headers=headers(creds))).json()["data"]
    assert "pp-model" in [m["id"] for m in listing]


def test_unknown_access_class_is_refused():
    from types import SimpleNamespace

    from pprouter.routing import permitted

    company = SimpleNamespace(residency="allow_sg", country="SG")
    for access_class in ("A", "D"):
        assert permitted(SimpleNamespace(access_class=access_class, permitted_countries=["*"]), company)
    assert not permitted(SimpleNamespace(access_class="Z", permitted_countries=["*"]), company)
