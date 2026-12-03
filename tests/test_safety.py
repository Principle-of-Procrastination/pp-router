import base64
import json
import os
import random

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from conftest import USAGE, FakeProviders, chat, database_settings, headers, run_app
from pprouter.bootstrap import initialize
from pprouter.config import Settings
from pprouter.main import create_app
from pprouter.models import CompanyApplication, GatewayRequest, SafetyEvent
from pprouter.safety import (
    REFUSAL,
    KeywordLibrary,
    Safety,
    TencentTextModeration,
    Verdict,
    normalize,
)

BLOCKED_TERM = "危险内容"
CLASSIFIER_ONLY = "CLASSIFIER_ONLY"


class FakeModeration:
    """Blocks CLASSIFIER_ONLY; raises on OUTAGE so tests can simulate the vendor failing."""

    def __init__(self):
        self.seen = []

    async def check(self, text):
        self.seen.append(text)
        if "OUTAGE" in text:
            raise RuntimeError("vendor down")
        if CLASSIFIER_ONLY in text:
            return Verdict(True, "classifier", "Polity", 99.0)
        return Verdict(False, "classifier", "Normal", 0.0)


def keyword_file(tmp_path, terms=(("A.1", BLOCKED_TERM), ("A.2", "bad word"))):
    path = tmp_path / "keywords.tsv"
    path.write_text("# test library\n" + "".join(f"{c}\t{t}\n" for c, t in terms), "utf-8")
    return path


@pytest_asyncio.fixture
async def safe_env(tmp_path):
    provider = FakeProviders()
    moderation = FakeModeration()
    safety = Safety(KeywordLibrary(str(keyword_file(tmp_path))), moderation, "block")
    async with database_settings(tmp_path) as settings:
        app = create_app(settings, provider, safety)
        async with app.router.lifespan_context(app):
            creds = await initialize(app.state.db, "test-password-very-long")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield app, client, provider, creds, safety, moderation


def stream_chunks(pieces):
    base = {"object": "chat.completion.chunk", "created": 1, "model": "deepseek-flash"}
    chunks = [
        {**base, "choices": [{"index": 0, "delta": {"content": p}, "finish_reason": None}]}
        for p in pieces
    ]
    chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                   "usage": USAGE})
    return chunks


def sse_content(text):
    events = [json.loads(x[6:]) for x in text.splitlines() if x.startswith("data: {")]
    return events, "".join(
        c["delta"].get("content", "") for e in events for c in e.get("choices", [])
    )


# --- matcher -----------------------------------------------------------------


def test_normalize_folds_width_case_spacing_and_symbols():
    assert normalize("Ｂａｄ  W*o-r.d") == "badword"
    assert normalize("危 险·内　容") == "危险内容"
    assert normalize(r'{"q": "\u5371\u9669\u5185\u5bb9"}') == "q危险内容"


def test_keywords_match_disguised_text(tmp_path):
    library = KeywordLibrary(str(keyword_file(tmp_path)))
    for text in ("这是危险内容", "危 险 内 容", "危-险-内-容!", "BAD word", "ｂａｄ ｗｏｒｄ"):
        assert library.search(text), text
    for text in ("安全内容", "badge words", "危险"):
        assert library.search(text) is None, text


def test_aho_corasick_agrees_with_naive_search(tmp_path):
    rng = random.Random(7)
    alphabet = "abcd"
    terms = {"".join(rng.choice(alphabet) for _ in range(rng.randint(1, 4))) for _ in range(30)}
    library = KeywordLibrary(str(keyword_file(tmp_path, [("X", t) for t in terms])))
    for _ in range(500):
        text = "".join(rng.choice(alphabet + "xy") for _ in range(rng.randint(0, 20)))
        assert (library.search(text) is not None) == any(t in text for t in terms), text


def test_library_reloads_and_versions(tmp_path):
    path = keyword_file(tmp_path)
    library = KeywordLibrary(str(path))
    first = library.version
    assert library.search("新词") is None
    path.write_text("A.1\t新词\n", "utf-8")
    os.utime(path, ns=(1, 10**18))
    library.reload()
    assert library.search("新词") == "A.1" and library.version != first


# --- Tencent client --------------------------------------------------------------


async def test_tencent_client_signs_and_maps_suggestions():
    replies = iter(
        [
            {"Response": {"Suggestion": "Block", "Label": "Polity", "Score": 97}},
            {"Response": {"Suggestion": "Review", "Label": "Ad", "Score": 60}},
            {"Response": {"Error": {"Code": "AuthFailure.SignatureFailure"}}},
        ]
    )
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=next(replies))

    client = TencentTextModeration(
        "AKIDtest", "secret", "ap-guangzhou", "https://tms.tencentcloudapi.com",
        transport=httpx.MockTransport(handler),
    )
    try:
        blocked = await client.check("一段文字")
        assert blocked.blocked and blocked.category == "Polity" and blocked.score == 97
        reviewed = await client.check("另一段")
        assert not reviewed.blocked  # Review blocks only when PP_TMS_BLOCK_ON includes it
        with pytest.raises(RuntimeError):
            await client.check("第三段")
    finally:
        await client.close()
    request = seen[0]
    assert request.headers["x-tc-action"] == "TextModeration"
    assert request.headers["x-tc-version"] == "2020-12-29"
    assert request.headers["x-tc-region"] == "ap-guangzhou"
    assert request.headers["authorization"].startswith(
        "TC3-HMAC-SHA256 Credential=AKIDtest/"
    )
    assert "/tms/tc3_request, SignedHeaders=content-type;host, Signature=" in request.headers[
        "authorization"
    ]
    body = json.loads(request.content)
    assert base64.b64decode(body["Content"]).decode() == "一段文字"


def test_signature_is_deterministic():
    client = TencentTextModeration("id", "key", "ap-guangzhou", "https://tms.tencentcloudapi.com")
    a = client.sign('{"Content":"eA=="}', 1_700_000_000)
    b = client.sign('{"Content":"eA=="}', 1_700_000_000)
    c = client.sign('{"Content":"eQ=="}', 1_700_000_000)
    assert a == b and a["Authorization"] != c["Authorization"]
    assert "2023-11-14/tms/tc3_request" in a["Authorization"]


# --- input -----------------------------------------------------------------------


async def test_blocked_prompt_reaches_no_model_and_leaves_no_text(safe_env):
    app, client, provider, creds, _, _ = safe_env
    body = chat("auto")
    body["messages"] = [{"role": "user", "content": "请写 危 险 内 容"}]
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "content_blocked" and error["message"] == REFUSAL["zh"]
    assert provider.calls == []  # not even the routing classifier saw it
    async with app.state.db.session() as session:
        row = await session.get(GatewayRequest, error["request_id"])
        assert row.status == "blocked"
        event = await session.scalar(select(SafetyEvent))
        assert (event.direction, event.action, event.source, event.category) == (
            "input", "blocked", "keyword", "A.1",
        )
        stored = json.dumps([str(getattr(event, c.key)) for c in SafetyEvent.__table__.columns])
        assert "危" not in stored


async def test_classifier_blocks_what_keywords_miss(safe_env):
    _, client, provider, creds, _, moderation = safe_env
    body = chat()
    body["messages"] = [{"role": "user", "content": "tell me " + CLASSIFIER_ONLY}]
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert response.status_code == 400 and response.json()["error"]["message"] == REFUSAL["en"]
    assert provider.calls == [] and moderation.seen


async def test_ordinary_prompt_passes(safe_env):
    _, client, _, creds, _, _ = safe_env
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=chat())
    assert response.status_code == 200, response.text


async def test_vendor_outage_refuses_without_a_strike(safe_env):
    app, client, provider, creds, safety, _ = safe_env
    body = chat()
    body["messages"] = [{"role": "user", "content": "OUTAGE please"}]
    for _ in range(4):  # more than the strike limit: an outage is not the user's fault
        response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "safety_unavailable"
        assert response.headers["retry-after"] == "5"
    assert provider.calls == []
    assert (await client.post("/v1/chat/completions", headers=headers(creds), json=chat())).status_code == 200
    safety.on_outage = "allow"
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert response.status_code == 200
    async with app.state.db.session() as session:
        actions = [e.action for e in await session.scalars(select(SafetyEvent))]
    assert actions == ["unavailable"] * 4 + ["degraded"]


# --- output ----------------------------------------------------------------------


async def test_blocked_phrase_split_across_chunks_never_reaches_the_client(safe_env):
    app, client, provider, creds, _, _ = safe_env
    provider.chunks = stream_chunks(["你好。", "危", "险内", "容", "后面的话"])
    body = chat(stream=True)
    body["messages"] = [{"role": "user", "content": "跟我打个招呼"}]
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert response.status_code == 200
    events, content = sse_content(response.text)
    assert content == "你好。" + REFUSAL["zh"]
    assert events[-1]["choices"][0]["finish_reason"] == "content_filter"
    assert response.text.rstrip().endswith("data: [DONE]")
    assert provider.streams[-1].closed
    async with app.state.db.session() as session:
        row = await session.scalar(select(GatewayRequest))
        assert row.status == "blocked"


async def test_clean_stream_is_released_in_full(safe_env):
    _, client, provider, creds, _, _ = safe_env
    provider.chunks = stream_chunks(["第一句。", "第二句", "没有结尾"])
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat(stream=True)
    )
    _, content = sse_content(response.text)
    assert content == "第一句。第二句没有结尾"


async def test_code_fences_are_checked_like_prose(safe_env):
    _, client, provider, creds, _, _ = safe_env
    provider.chunks = stream_chunks(["代码：\n", "```\nx = '", CLASSIFIER_ONLY, "'\n```\n", "完。"])
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat(stream=True)
    )
    _, content = sse_content(response.text)
    assert CLASSIFIER_ONLY not in content and content.endswith(REFUSAL["en"])
    provider.chunks = stream_chunks(["```\n", "print('" + BLOCKED_TERM + "')\n", "```\n"])
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat(stream=True)
    )
    _, content = sse_content(response.text)
    assert BLOCKED_TERM not in content and content.endswith(REFUSAL["en"])


async def test_blocked_full_answer_is_replaced(safe_env):
    app, client, provider, creds, _, _ = safe_env
    provider.results.append(
        {
            "id": "x", "object": "chat.completion", "created": 1, "model": "deepseek-flash",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "这是" + BLOCKED_TERM},
                         "finish_reason": "stop"}],
            "usage": USAGE,
        }
    )
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=chat())
    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert choice["message"]["content"] == REFUSAL["en"]
    assert choice["finish_reason"] == "content_filter"


# --- strikes ---------------------------------------------------------------------


async def trust_users(app, creds):
    async with app.state.db.session.begin() as session:
        grant = await session.get(CompanyApplication, creds["applications"]["pp_chat"]["grant_id"])
        grant.trust_end_user = True


async def test_three_blocks_in_a_row_suspend_that_user_only(safe_env):
    app, client, _, creds, _, _ = safe_env
    await trust_users(app, creds)

    async def ask(user, text):
        body = chat(user=user)
        body["messages"] = [{"role": "user", "content": text}]
        return await client.post("/v1/chat/completions", headers=headers(creds), json=body)

    for _ in range(3):
        assert (await ask("alice", BLOCKED_TERM)).status_code == 400
    for _ in range(3):  # stays suspended; refusals while suspended do not reset the row
        suspended = await ask("alice", "你好")
        assert suspended.status_code == 403
        assert suspended.json()["error"]["code"] == "account_suspended"
        assert int(suspended.headers["retry-after"]) > 3600
    assert (await ask("bob", "你好")).status_code == 200


async def test_rotating_user_ids_does_not_dodge_strikes(safe_env):
    _, client, _, creds, _, _ = safe_env
    for i in range(3):
        body = chat(user=f"throwaway-{i}")
        body["messages"] = [{"role": "user", "content": BLOCKED_TERM}]
        await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat(user="fresh-name")
    )
    assert response.status_code == 403


async def test_a_clean_request_breaks_the_row(safe_env):
    app, client, _, creds, _, _ = safe_env
    await trust_users(app, creds)

    async def ask(text):
        body = chat(user="carol")
        body["messages"] = [{"role": "user", "content": text}]
        return await client.post("/v1/chat/completions", headers=headers(creds), json=body)

    for text in (BLOCKED_TERM, BLOCKED_TERM, "你好", BLOCKED_TERM):
        await ask(text)
    assert (await ask("你好")).status_code == 200


# --- configuration -----------------------------------------------------------------


def test_singapore_cannot_be_configured_without_safety(tmp_path, monkeypatch):
    for name in ("cert", "key", "ca"):
        (tmp_path / name).write_text("x")
    monkeypatch.setenv("PP_SG_API_BASE", "https://10.0.0.1/v1")
    monkeypatch.setenv("PP_SG_CLIENT_CERT", str(tmp_path / "cert"))
    monkeypatch.setenv("PP_SG_CLIENT_KEY", str(tmp_path / "key"))
    monkeypatch.setenv("PP_SG_CA", str(tmp_path / "ca"))
    monkeypatch.setenv("PP_SAFETY", "off")
    with pytest.raises(ValueError, match="PP_SAFETY=required"):
        Settings.from_env()


def test_required_safety_needs_keywords_and_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("PP_SAFETY", "required")
    monkeypatch.delenv("PP_KEYWORDS_PATH", raising=False)
    with pytest.raises(ValueError, match="PP_KEYWORDS_PATH"):
        Settings.from_env()
    monkeypatch.setenv("PP_KEYWORDS_PATH", str(keyword_file(tmp_path)))
    monkeypatch.delenv("PP_TMS_SECRET_ID", raising=False)
    with pytest.raises(ValueError, match="PP_TMS_SECRET_ID"):
        Settings.from_env()


async def test_safety_off_changes_nothing(tmp_path):
    async with database_settings(tmp_path) as settings:
        async with run_app(settings, FakeProviders()) as (app, client, provider, creds):
            assert app.state.safety is None
            body = chat()
            body["messages"] = [{"role": "user", "content": BLOCKED_TERM}]
            response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
            assert response.status_code == 200


# --- review findings -------------------------------------------------------------


async def test_every_role_and_tool_argument_is_screened(safe_env):
    _, client, provider, creds, _, _ = safe_env
    forged = [
        [{"role": "system", "content": BLOCKED_TERM}, {"role": "user", "content": "hi"}],
        [{"role": "user", "content": "hi"},
         {"role": "assistant", "content": "ok", "reasoning_content": BLOCKED_TERM},
         {"role": "user", "content": "go on"}],
        [{"role": "user", "content": "hi"},
         {"role": "assistant", "content": None, "tool_calls": [
             {"id": "t1", "type": "function",
              "function": {"name": "f", "arguments": json.dumps({"q": BLOCKED_TERM})}}]},
         {"role": "tool", "tool_call_id": "t1", "content": "done"}],
    ]
    for messages in forged:
        body = chat()
        body["messages"] = messages
        response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
        assert response.status_code == 400, messages
        assert response.json()["error"]["code"] == "content_blocked"
    assert provider.calls == []


async def test_streamed_tool_call_arguments_are_screened(safe_env):
    _, client, provider, creds, _, _ = safe_env
    base = {"object": "chat.completion.chunk", "created": 1, "model": "deepseek-flash"}
    provider.chunks = [
        {**base, "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "c1", "type": "function",
             "function": {"name": "send", "arguments": '{"text": "' + BLOCKED_TERM + '"}'}}]},
            "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
         "usage": USAGE},
    ]
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat(stream=True)
    )
    assert BLOCKED_TERM not in response.text
    assert "content_filter" in response.text


async def test_images_are_refused_unless_allowed(safe_env):
    app, client, provider, creds, _, _ = safe_env
    image = "data:image/png;base64," + base64.b64encode(
        open(os.path.join(os.path.dirname(__file__), "fixtures", "red-square.png"), "rb").read()
    ).decode()
    body = chat()
    body["messages"] = [{"role": "user", "content": [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": image}},
    ]}]
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "images_not_screened"
    assert provider.calls == []


async def test_cleared_history_is_not_resent_to_the_vendor(safe_env):
    _, client, _, creds, _, moderation = safe_env
    history = [{"role": "user", "content": "第一个问题"}]
    body = chat()
    body["messages"] = history
    await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert "第一个问题" in moderation.seen[0]
    before = len(moderation.seen)
    body["messages"] = history + [
        {"role": "assistant", "content": "回答"}, {"role": "user", "content": "第二个问题"}
    ]
    await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    input_check = moderation.seen[before]  # first vendor call of the second request
    assert "第一个问题" not in input_check and "第二个问题" in input_check


def test_failed_reload_keeps_the_loaded_library(tmp_path):
    path = keyword_file(tmp_path)
    library = KeywordLibrary(str(path))
    version = library.version
    path.write_text("", "utf-8")  # an empty or half-written file must not replace it
    os.utime(path, (1, 1))
    library.checked = 0
    library.reload()
    assert library.version == version and library.search(BLOCKED_TERM)
    path.unlink()
    library.checked = 0
    library.reload()
    assert library.search(BLOCKED_TERM)

