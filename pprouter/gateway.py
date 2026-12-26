import asyncio
import json
import time
import uuid

import anyio
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from pprouter.errors import GatewayError
from pprouter.providers import UpstreamFailure, payload_for
from pprouter.records import Records, SafetyRecords, subject
from pprouter.routing import choose
from pprouter.safety import (
    REFUSAL,
    OutputBlocked,
    OutputGuard,
    Verdict,
    answer_text,
    language,
    prompt_parts,
    prompt_text,
)


def sse(data):
    return "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n\n"


def tools_in(body):
    return [
        tool["id"]
        for c in body.get("choices", [])
        for tool in c.get("message", {}).get("tool_calls", [])
        if tool.get("id")
    ]


class MeteredStreamResponse(StreamingResponse):
    def __init__(self, *args, cleanup, **kwargs):
        super().__init__(*args, **kwargs)
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    await self.cleanup()


# What an alias response may carry, at every level; anything else a vendor adds is dropped.
PUBLIC_FIELDS = {"id", "object", "created", "model", "choices", "usage"}
CHOICE_FIELDS = {"index", "message", "delta", "finish_reason"}
MESSAGE_FIELDS = {"role", "content", "tool_calls"}
TOOL_CALL_FIELDS = {"index", "id", "type", "function"}
USAGE_FIELDS = {"prompt_tokens", "completion_tokens", "total_tokens"}


def scrub_usage(usage, public_name):
    if public_name is None or not isinstance(usage, dict):
        return usage
    return {k: v for k, v in usage.items() if k in USAGE_FIELDS}


def scrub(body: dict, public_name: str | None) -> dict:
    """Alias responses keep only standard fields, so no vendor build id, cache counters,
    logprobs or reasoning fields (system_fingerprint, prompt_cache_hit_tokens, ...) reach
    the caller. Raw-model responses pass through unchanged."""
    if public_name is None:
        return dict(body)
    out = {k: v for k, v in body.items() if k in PUBLIC_FIELDS}
    if "usage" in out:
        out["usage"] = scrub_usage(out["usage"], public_name)
    choices = []
    for choice in out.get("choices") or []:
        clean = {k: v for k, v in choice.items() if k in CHOICE_FIELDS}
        for key in ("message", "delta"):
            if isinstance(clean.get(key), dict):
                message = {k: v for k, v in clean[key].items() if k in MESSAGE_FIELDS}
                if message.get("tool_calls"):
                    message["tool_calls"] = [
                        {k: v for k, v in call.items() if k in TOOL_CALL_FIELDS}
                        for call in message["tool_calls"]
                    ]
                clean[key] = message
        choices.append(clean)
    if "choices" in out:
        out["choices"] = choices
    return out


class Gateway:
    def __init__(self, db, settings, providers, limits, safety=None):
        self.db, self.settings, self.providers, self.limits = db, settings, providers, limits
        self.records = Records(db)
        self.safety = safety
        self.safety_records = SafetyRecords(db)

    async def screen_prompt(self, req, caller, request_id, identity_prompt=None):
        """Suspension and input check, before any model (classifier included) sees the text."""
        who = subject(caller, req)
        until = await self.safety_records.suspended_until(who, self.settings)
        if until:
            raise GatewayError(
                403,
                "account_suspended",
                "This account is suspended after repeated blocked requests.",
                retry_after=max(1, int(until - time.time())),
            )
        if req.has_images and (
            self.settings.gemini_demo_safety or self.settings.safety_images != "allow"
        ):
            raise GatewayError(
                400, "images_not_screened", "Images are not accepted on this service."
            )
        parts = prompt_parts(req)
        if identity_prompt:
            parts.append(identity_prompt)
        if self.settings.gemini_demo_safety and req.response_format:
            parts.append(req.response_format.model_dump_json(by_alias=True, exclude_none=True))
        verdict = await self.safety.check_parts(parts)
        await self.note(request_id, caller, who, "input", verdict)
        if verdict.blocked:
            raise GatewayError(400, "content_blocked", REFUSAL[language(prompt_text(req))])

    async def note(self, request_id, caller, who, direction, verdict):
        """Record a safety outcome and stop the request if it was refused."""
        if verdict.blocked or verdict.degraded:
            await self.safety_records.event(
                request_id, caller, who, direction, verdict, self.safety.keywords.version
            )
        if verdict.blocked and verdict.source == "outage":
            # Not the user's doing: no strike, and a retryable error rather than a refusal.
            raise GatewayError(
                503, "safety_unavailable", "Content checks are unavailable; try again.",
                retry_after=5,
            )

    async def screen_answer(self, req, caller, request_id, body):
        """Check a complete answer; a blocked one is replaced by the refusal."""
        if (
            self.settings.gemini_demo_safety
            and body["choices"][0].get("finish_reason") == "content_filter"
        ):
            verdict = Verdict(True, "classifier", "google")
        else:
            verdict = await self.safety.check(answer_text(body))
        await self.note(request_id, caller, subject(caller, req), "output", verdict)
        if not verdict.blocked:
            return body, False
        refusal = REFUSAL[language(prompt_text(req))]
        body = dict(body)
        body["choices"] = [
            {
                "index": 0,
                "message": {"role": "assistant", "content": refusal},
                "finish_reason": "content_filter",
            }
        ]
        return body, True

    async def handle(self, request, req, caller, trace_id=None, *, routing_only=False):
        # Starlette does not cancel a non-streaming handler when its client leaves.
        # Watch the ASGI disconnect until a response (or stream owner) is ready.
        async def disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        operation = self.preview if routing_only else self.call
        work = asyncio.create_task(operation(req, caller, trace_id))
        watcher = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({work, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                return work.result()
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            raise GatewayError(499, "client_disconnected", "Client disconnected before response.")
        finally:
            watcher.cancel()
            if not work.done():
                work.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(work, watcher, return_exceptions=True)

    async def preview(self, req, caller, trace_id=None):
        if req.model != "auto" or req.stream:
            raise GatewayError(
                400, "invalid_preview", "Routing preview requires auto and stream=false."
            )
        release = await self.limits.acquire(caller)
        request_id = uuid.uuid4().hex
        started = False
        try:
            await self.records.start_request(caller, req, request_id, trace_id)
            started = True
            selected, _, _, info, _ = await choose(self, req, caller, request_id)
            info.update(purpose="routing_preview", execution_skipped=True)
            await self.records.routing(request_id, info)
            # Selection is not execution: actual_model remains null on this root request.
            await self.records.finish_request(request_id, "succeeded")
            return JSONResponse(
                {"request_id": request_id, "selected_model": selected.id, "routing": info},
                headers={"X-Request-ID": request_id},
            )
        except BaseException as exc:
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            code = exc.code if isinstance(exc, GatewayError) else "preview_interrupted"
            if started:
                with anyio.CancelScope(shield=True):
                    await self.records.finish_request(request_id, status, error=code)
            if isinstance(exc, GatewayError):
                exc.request_id = request_id
            raise
        finally:
            with anyio.CancelScope(shield=True):
                await release()

    async def call(self, req, caller, trace_id=None):
        release = await self.limits.acquire(caller)
        request_id = uuid.uuid4().hex
        started = False
        active_attempt = None
        result = None
        upstream_stream = None
        selected = None
        try:
            await self.records.start_request(caller, req, request_id, trace_id)
            started = True
            if self.safety is not None and not self.settings.gemini_demo_safety:
                await self.screen_prompt(req, caller, request_id)
            selected, candidates, binding, info, alias = await choose(
                self, req, caller, request_id
            )
            public_name = alias.id if alias else None
            for ordinal in (1, 2):
                # Re-evaluate the deployment on alias fallback. Only Neon uses the
                # Korean demo guard, and it must never run without that guard.
                guard = self.safety
                if self.settings.gemini_demo_safety:
                    if selected.provider != "gemini":
                        guard = None
                    elif guard is None or not guard.keywords.size:
                        raise GatewayError(503, "safety_unavailable", "Missing Gemini safety checks.")
                    else:
                        await self.screen_prompt(
                            req, caller, request_id, alias.identity_prompt if alias else None
                        )
                payload, mode = payload_for(
                    selected, req, caller, binding.mode if binding else None
                )
                if alias and alias.identity_prompt:
                    payload["messages"] = [
                        {"role": "system", "content": alias.identity_prompt},
                        *payload["messages"],
                    ]
                active_attempt = await self.records.start_attempt(
                    request_id, ordinal, "completion", selected
                )
                begin = time.monotonic()
                try:
                    async with asyncio.timeout(self.settings.timeout_seconds):
                        if req.stream:
                            upstream_stream = await self.providers.stream(
                                selected, payload, self.settings.timeout_seconds
                            )
                            iterator = upstream_stream.__aiter__()
                            try:
                                first = await anext(iterator)
                            except StopAsyncIteration:
                                raise UpstreamFailure("empty_upstream_stream") from None

                            async def cleanup(
                                stream=upstream_stream, attempt=active_attempt, model=selected
                            ):
                                try:
                                    await stream.aclose()
                                    await self.records.finish_attempt(
                                        attempt,
                                        status="cancelled",
                                        error_code="client_disconnected",
                                    )
                                    await self.records.finish_request(
                                        request_id, "cancelled", model.id, "client_disconnected"
                                    )
                                finally:
                                    with anyio.CancelScope(shield=True):
                                        await release()

                            response = MeteredStreamResponse(
                                self._stream(
                                    req,
                                    caller,
                                    selected,
                                    mode,
                                    request_id,
                                    active_attempt,
                                    upstream_stream,
                                    iterator,
                                    first,
                                    begin,
                                    release,
                                    public_name,
                                    OutputGuard(guard) if guard else None,
                                ),
                                cleanup=cleanup,
                                media_type="text/event-stream",
                                headers={
                                    "X-Request-ID": request_id,
                                    "Cache-Control": "no-cache",
                                    "X-Accel-Buffering": "no",
                                },
                            )
                            # Generator owns the connection and concurrency lease from here.
                            active_attempt = None
                            return response
                        result = await self.providers.complete(
                            selected, payload, self.settings.timeout_seconds
                        )
                    if not result.body.get("choices") or "message" not in result.body["choices"][0]:
                        raise UpstreamFailure("invalid_upstream_response")
                    if any(
                        c.get("finish_reason") in ("aborted", "insufficient_system_resource")
                        for c in result.body["choices"]
                    ):
                        raise UpstreamFailure("upstream_generation_aborted")
                    await self.records.finish_attempt(
                        active_attempt,
                        status="succeeded",
                        usage=result.body.get("usage"),
                        upstream_id=result.upstream_id,
                        reported_model=result.body.get("model"),
                        caller=caller,
                        tool_ids=tools_in(result.body),
                        mode=mode,
                    )
                    active_attempt = None
                    body, blocked = scrub(result.body, public_name), False
                    if guard is not None:
                        body, blocked = await self.screen_answer(req, caller, request_id, body)
                    await self.records.finish_request(
                        request_id,
                        "blocked" if blocked else "succeeded",
                        selected.id,
                        "content_blocked" if blocked else None,
                    )
                    body.update(id="chatcmpl-" + request_id, model=public_name or selected.id)
                    return JSONResponse(body, headers={"X-Request-ID": request_id})
                except TimeoutError:
                    raise UpstreamFailure("upstream_timeout", 504) from None
                except UpstreamFailure as exc:
                    if upstream_stream:
                        await upstream_stream.aclose()
                        upstream_stream = None
                    await self.records.finish_attempt(
                        active_attempt,
                        status="failed",
                        error_code=exc.code,
                        upstream_id=exc.upstream_id,
                        usage=result.body.get("usage") if result else None,
                    )
                    active_attempt = None
                    if ordinal == 2 or not exc.retryable:
                        raise
                    if alias is not None and not binding:
                        # Next deployment of the same alias, in its configured order.
                        later = candidates[candidates.index(selected) + 1 :]
                        selected = later[0] if later else selected
                    elif req.model == "auto" and not binding:
                        order = caller.grant.policy.get("fallback_order", [])
                        selected = next(
                            (
                                m
                                for name in order
                                for m in candidates
                                if m.id == name and m.id != selected.id
                            ),
                            selected,
                        )
                    info.update(execution_retry=True, actual_model=selected.id)
                    await self.records.routing(request_id, info)
        except BaseException as exc:
            code = (
                exc.code
                if isinstance(exc, (UpstreamFailure, GatewayError))
                else "request_interrupted"
            )
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            if code == "content_blocked":
                status = "blocked"
            with anyio.CancelScope(shield=True):
                if upstream_stream:
                    await upstream_stream.aclose()
                if active_attempt:
                    await self.records.finish_attempt(
                        active_attempt,
                        status=status,
                        error_code=code,
                        usage=result.body.get("usage") if result else None,
                        upstream_id=result.upstream_id if result else None,
                    )
                if started:
                    await self.records.finish_request(
                        request_id, status, selected.id if selected else None, code
                    )
            if isinstance(exc, UpstreamFailure):
                error = GatewayError(
                    exc.status,
                    exc.code,
                    "Upstream call failed. See the request record for diagnostics.",
                )
                error.request_id = request_id
                raise error from None
            if isinstance(exc, GatewayError):
                exc.request_id = request_id
            raise
        finally:
            if not req.stream or upstream_stream is None or active_attempt is not None:
                with anyio.CancelScope(shield=True):
                    await release()

    async def _stream(
        self,
        req,
        caller,
        model,
        mode,
        request_id,
        attempt_id,
        upstream,
        iterator,
        first,
        begin,
        release,
        public_name=None,
        guard=None,
    ):
        usage, reported_model = None, None
        tool_ids, finish_seen = set(), False
        terminal_error = False
        first_token_ms = None
        pending = None
        final_recorded = False
        status, error = "cancelled", "client_disconnected"
        deadline = begin + self.settings.timeout_seconds
        try:
            chunk = first
            while True:
                if chunk.get("usage") is not None:
                    usage = chunk["usage"]
                reported_model = chunk.get("model", reported_model)
                choices = chunk.get("choices", [])
                for choice in choices:
                    delta = choice.get("delta", {})
                    if first_token_ms is None and (
                        delta.get("content")
                        or delta.get("tool_calls")
                        or delta.get("reasoning_content")
                    ):
                        first_token_ms = (time.monotonic() - begin) * 1000
                    for tool in delta.get("tool_calls", []):
                        if tool.get("id"):
                            tool_ids.add(tool["id"])
                    if choice.get("finish_reason"):
                        if (
                            self.settings.gemini_demo_safety
                            and model.provider == "gemini"
                            and choice["finish_reason"] == "content_filter"
                        ):
                            raise OutputBlocked(Verdict(True, "classifier", "google"))
                        finish_seen = True
                        if choice["finish_reason"] in ("aborted", "insufficient_system_resource"):
                            terminal_error = True
                if choices:
                    body = scrub({k: v for k, v in chunk.items() if k != "usage"}, public_name)
                    body.update(id="chatcmpl-" + request_id, model=public_name or model.id)
                    if guard is None:
                        yield sse(body)
                    else:
                        for released in await guard.push(body):
                            yield sse(released)
                pending = asyncio.create_task(anext(iterator))
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise UpstreamFailure("upstream_timeout", 504)
                    done, _ = await asyncio.wait({pending}, timeout=min(15, remaining))
                    if done:
                        break
                    yield ": heartbeat\n\n"
                try:
                    chunk = pending.result()
                except StopAsyncIteration:
                    break
                finally:
                    pending = None
            if terminal_error:
                raise UpstreamFailure("upstream_generation_aborted")
            if not finish_seen:
                raise UpstreamFailure("incomplete_upstream_stream")
            if guard is not None:
                for released in await guard.release():
                    yield sse(released)
                if guard.degraded:
                    await self.safety_records.event(
                        request_id, caller, subject(caller, req), "output",
                        Verdict(False, "outage", degraded=True), self.safety.keywords.version,
                    )
            status, error = "succeeded", None
            await self.records.finish_attempt(
                attempt_id,
                status=status,
                usage=usage,
                upstream_id=upstream.upstream_id,
                reported_model=reported_model,
                first_token_ms=first_token_ms,
                caller=caller,
                tool_ids=tool_ids,
                mode=mode,
            )
            await self.records.finish_request(request_id, status, model.id)
            final_recorded = True
            if req.stream_options and req.stream_options.include_usage and usage is not None:
                yield sse(
                    {
                        "id": "chatcmpl-" + request_id,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": public_name or model.id,
                        "choices": [],
                        "usage": scrub_usage(usage, public_name),
                    }
                )
            yield "data: [DONE]\n\n"
        except OutputBlocked as blocked:
            if blocked.verdict.source == "outage":
                status, error = "failed", "safety_unavailable"
                with anyio.CancelScope(shield=True):
                    await self.safety_records.event(
                        request_id, caller, subject(caller, req), "output", blocked.verdict,
                        self.safety.keywords.version,
                    )
                yield sse(
                    GatewayError(
                        503, error, "Content checks are unavailable; try again."
                    ).payload(request_id)
                )
                return
            status, error = "blocked", "content_blocked"
            with anyio.CancelScope(shield=True):
                await self.safety_records.event(
                    request_id, caller, subject(caller, req), "output", blocked.verdict,
                    self.safety.keywords.version,
                )
                await self.records.finish_attempt(
                    attempt_id,
                    status="succeeded",
                    usage=usage,
                    upstream_id=upstream.upstream_id,
                    reported_model=reported_model,
                    first_token_ms=first_token_ms,
                )
                await self.records.finish_request(request_id, status, model.id, error)
                final_recorded = True
            yield sse(
                {
                    "id": "chatcmpl-" + request_id,
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": public_name or model.id,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": REFUSAL[language(prompt_text(req))]},
                            "finish_reason": "content_filter",
                        }
                    ],
                }
            )
            yield "data: [DONE]\n\n"
        except (UpstreamFailure, TimeoutError) as exc:
            status, error = (
                "failed",
                exc.code if isinstance(exc, UpstreamFailure) else "upstream_timeout",
            )
            yield sse(
                GatewayError(502, error, "Upstream stream was interrupted.").payload(request_id)
            )
        except Exception as exc:
            status = "failed"
            error = (
                "storage_unavailable"
                if isinstance(exc, SQLAlchemyError)
                else "invalid_upstream_stream"
            )
            yield sse(
                GatewayError(502, error, "Stream could not be completed.").payload(request_id)
            )
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    if pending:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                    await upstream.aclose()
                    if not final_recorded:
                        await self.records.finish_attempt(
                            attempt_id,
                            status=status,
                            error_code=error,
                            usage=usage,
                            upstream_id=upstream.upstream_id,
                            reported_model=reported_model,
                            first_token_ms=first_token_ms,
                        )
                        await self.records.finish_request(request_id, status, model.id, error)
                finally:
                    with anyio.CancelScope(shield=True):
                        await release()
