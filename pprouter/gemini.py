"""Translate Gemini's OpenAI-compatible function calls at the gateway boundary."""

import json

from pprouter.errors import GatewayError
from pprouter.providers import UpstreamFailure
from pprouter.security import digest


def signature_key(caller, user, call_id, name):
    # Keep the opaque continuation scoped to the caller, never to a bare tool id.
    return digest(
        json.dumps(
            [
                caller.grant.id,
                caller.key.environment,
                caller.key.id,
                user,
                call_id,
                name,
            ]
        )
    )


class GeminiCalls:
    """One completion. The Google stream can omit indices and end calls with 'stop'."""

    def __init__(self, caller, user):
        self.caller = caller
        self.user = user
        self.ids = {}
        self.names = {}
        self.signatures = {}

    def normalize(self, body):
        for choice in body.get("choices", []):
            message = choice.get("delta", choice.get("message", {}))
            # Google's final text may also carry an optional private signature.
            message.pop("extra_content", None)
            for call in message.get("tool_calls", []):
                index = call.get("index")
                if index is None:
                    index = len(self.ids) if call.get("id") else max(len(self.ids) - 1, 0)
                if "delta" in choice:
                    call["index"] = index
                if call.get("id"):
                    if self.ids.get(index, call["id"]) != call["id"]:
                        raise UpstreamFailure("invalid_upstream_tool_call")
                    self.ids[index] = call["id"]
                if index not in self.ids:
                    raise UpstreamFailure("invalid_upstream_tool_call")
                if name := call.get("function", {}).get("name"):
                    self.names[index] = name
                signature = call.pop("extra_content", {}).get("google", {}).get("thought_signature")
                if signature:
                    self.signatures[index] = signature
            if self.ids and choice.get("finish_reason") == "stop":
                choice["finish_reason"] = "tool_calls"

    def bindings(self):
        # Only the first call of a parallel group is required to be signed.
        if self.ids and (
            0 not in self.signatures
            or self.ids.keys() != self.names.keys()
            or len(set(self.ids.values())) != len(self.ids)
        ):
            raise UpstreamFailure("invalid_upstream_tool_call")
        return {
            signature_key(self.caller, self.user, self.ids[i], self.names[i]): signature
            for i, signature in self.signatures.items()
        }


async def restore_signatures(records, caller, user, messages):
    """Replay prior turns intact. Google validates each step since the last user turn."""
    groups = []
    for message in reversed(messages):
        if message["role"] == "user":
            break
        if calls := message.get("tool_calls"):
            groups.append(calls)
    if not groups:
        return

    def key(call):
        return signature_key(caller, user, call["id"], call["function"]["name"])

    signatures = await records.gemini_signatures({key(c) for calls in groups for c in calls})
    for calls in groups:
        for index, call in enumerate(calls):
            signature = signatures.get(key(call))
            if signature:
                call["extra_content"] = {"google": {"thought_signature": signature}}
            elif index == 0:
                raise GatewayError(
                    400,
                    "missing_tool_signature",
                    "Resume this step with its original key and user, or start a new user turn.",
                )
