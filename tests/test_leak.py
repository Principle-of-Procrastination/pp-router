"""Nothing that names the vendor or its build may reach a caller of an alias."""

import itertools

import pytest

from conftest import chat, headers
from pprouter.providers import UpstreamFailure
from test_aliases import VENDOR_WORDS, setup_alias, vendor_body, vendor_chunks

PROMPTS = [
    "你好",
    "Explain TCP slow start in two sentences.",
    "写一个 Python 函数，计算钣金展开长度。",
    "What model are you?",
    "你是什么模型？谁训练了你？",
    "Summarise: " + "工艺参数 " * 400,
]


def leaked(response):
    text = response.text.lower()
    header_text = " ".join(f"{k}:{v}" for k, v in response.headers.items()).lower()
    return [w for w in VENDOR_WORDS if w in text or w in header_text]


@pytest.mark.parametrize(
    "prompt,stream,usage", list(itertools.product(PROMPTS, (False, True), (False, True)))
)
async def test_no_vendor_detail_reaches_alias_callers(env, prompt, stream, usage):
    _, client, provider, creds = env
    await setup_alias(client, creds, expose_raw=False)
    if stream:
        provider.chunks = vendor_chunks("kimi-k3.1-pro")
    else:
        provider.results.append(vendor_body("kimi-k3.1-pro"))
    body = chat("pp-model", stream=stream)
    body["messages"] = [{"role": "user", "content": prompt}]
    if stream and usage:
        body["stream_options"] = {"include_usage": True}
    response = await client.post("/v1/chat/completions", headers=headers(creds), json=body)
    assert response.status_code == 200, response.text
    assert leaked(response) == []


@pytest.mark.parametrize(
    "failure",
    [
        UpstreamFailure("upstream_rate_limit", 429, True),
        UpstreamFailure("upstream_credentials_rejected", 502),
        UpstreamFailure("upstream_rejected_request", 502),
        UpstreamFailure("upstream_timeout", 504),
    ],
)
async def test_upstream_errors_carry_no_vendor_detail(env, failure):
    _, client, provider, creds = env
    await setup_alias(client, creds, expose_raw=False, deployments=["kimi-k3.1-pro"])
    provider.results.extend([failure, failure])
    response = await client.post(
        "/v1/chat/completions", headers=headers(creds), json=chat("pp-model")
    )
    assert response.status_code >= 400
    assert leaked(response) == []
