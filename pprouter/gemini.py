"""Native Gemini transport for the Korean demo's explicit per-request safety filters."""

import json
import time
from contextlib import contextmanager

import httpx

from pprouter.catalog import GEMINI_NEON
from pprouter.errors import UpstreamFailure

BASE = "https://generativelanguage.googleapis.com/v1beta/models/"
CATEGORIES = ("HARASSMENT", "HATE_SPEECH", "SEXUALLY_EXPLICIT", "DANGEROUS_CONTENT")


def request_body(payload):
    config = {"maxOutputTokens": payload["max_tokens"]}
    for field, name in (("top_p", "topP"), ("temperature", "temperature")):
        if field in payload:
            config[name] = payload[field]
    if stop := payload.get("stop"):
        config["stopSequences"] = [stop] if isinstance(stop, str) else stop
    if effort := payload.get("reasoning_effort"):
        config["thinkingConfig"] = {"thinkingLevel": effort.upper()}
    fmt = payload.get("response_format", {})
    if fmt.get("type") in ("json_object", "json_schema"):
        config["responseMimeType"] = "application/json"
        if fmt["type"] == "json_schema":
            config["responseJsonSchema"] = fmt["json_schema"]["schema"]

    contents, system = [], []
    for msg in payload["messages"]:
        text = msg["content"]
        parts = [{"text": text}] if isinstance(text, str) else [{"text": p["text"]} for p in text]
        if msg["role"] == "system":
            system.extend(parts)
        else:
            role = "model" if msg["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": parts})
    body = {
        "contents": contents,
        "generationConfig": config,
        "safetySettings": [
            {"category": "HARM_CATEGORY_" + kind, "threshold": "BLOCK_MEDIUM_AND_ABOVE"}
            for kind in CATEGORIES
        ],
    }
    if system:
        body["systemInstruction"] = {"parts": system}
    return body


def response_body(data, *, stream):
    if "error" in data:
        raise UpstreamFailure("upstream_error")
    candidate = (data.get("candidates") or [{}])[0]
    reason = candidate.get("finishReason")
    blocked = data.get("promptFeedback", {}).get("blockReason") or reason in (
        "SAFETY",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "RECITATION",
    )
    if blocked:
        finish, text = "content_filter", ""
    else:
        finish = {"STOP": "stop", "MAX_TOKENS": "length"}.get(reason)
        if (reason or not stream) and not finish:
            raise UpstreamFailure("invalid_upstream_response")
        parts = candidate.get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    choice = {
        "index": 0,
        "delta" if stream else "message": {"role": "assistant", "content": text},
        "finish_reason": finish,
    }
    body = {
        "model": data.get("modelVersion", GEMINI_NEON),
        "object": "chat.completion.chunk" if stream else "chat.completion",
        "created": int(time.time()),
        "choices": [choice] if text or finish else [],
    }
    meta = data.get("usageMetadata", {})
    if meta:
        usage = {
            "prompt_tokens": meta.get("promptTokenCount"),
            "completion_tokens": meta.get("candidatesTokenCount"),
            "total_tokens": meta.get("totalTokenCount"),
        }
        if "thoughtsTokenCount" in meta:
            usage["completion_tokens_details"] = {"reasoning_tokens": meta["thoughtsTokenCount"]}
        if "cachedContentTokenCount" in meta:
            usage["prompt_tokens_details"] = {"cached_tokens": meta["cachedContentTokenCount"]}
        body["usage"] = usage
    return body


@contextmanager
def translate_errors():
    try:
        yield
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        code = {
            400: "upstream_rejected_request",
            401: "upstream_credentials_rejected",
            402: "upstream_payment_required",
            403: "upstream_credentials_rejected",
            429: "upstream_rate_limit",
        }.get(status, "upstream_error")
        raise UpstreamFailure(code, 429 if status == 429 else 502, status == 429) from None
    except httpx.TimeoutException:
        raise UpstreamFailure("upstream_timeout", 504) from None
    except httpx.HTTPError as exc:
        raise UpstreamFailure(
            "upstream_connection_error", 502, isinstance(exc, httpx.ConnectError)
        ) from None
    except (AttributeError, KeyError, ValueError, TypeError):
        raise UpstreamFailure("invalid_upstream_response") from None


class GeminiStream:
    def __init__(self, response):
        self.response = response
        self.upstream_id = response.headers.get("x-request-id")

    async def __aiter__(self):
        with translate_errors():
            lines = []
            async for line in self.response.aiter_lines():
                if line.startswith("data:"):
                    lines.append(line[5:].lstrip())
                elif not line and lines:
                    yield response_body(json.loads("\n".join(lines)), stream=True)
                    lines.clear()
            if lines:
                yield response_body(json.loads("\n".join(lines)), stream=True)

    async def aclose(self):
        await self.response.aclose()


class GeminiDemo:
    def __init__(self, key):
        self.http = httpx.AsyncClient(base_url=BASE, headers={"x-goog-api-key": key})

    async def generate(self, payload, timeout, *, stream):
        method = "streamGenerateContent?alt=sse" if stream else "generateContent"
        with translate_errors():
            request = self.http.build_request(
                "POST", f"/{GEMINI_NEON}:{method}", json=request_body(payload), timeout=timeout
            )
            response = await self.http.send(request, stream=stream)
            if not response.is_success:
                await response.aclose()
                response.raise_for_status()
            if stream:
                return GeminiStream(response)
            data = response.json()
            return response_body(data, stream=False), data.get("responseId")

    async def close(self):
        await self.http.aclose()
