"""Content safety for prompts and answers (DESIGN §10, CONTENT-SAFETY.md).

Two layers: a keyword library matched on normalised text, then a moderation service
(Tencent 内容安全 TextModeration). Both see every role's text, reasoning and tool-call
arguments, code included. No prompt or answer text is stored; events keep category, score,
source and the keyword version.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import re
import time
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

CJK = re.compile(r"[㐀-鿿豈-﫿]")
SENTENCE_END = re.compile(r"[。！？!?\n]")
log = logging.getLogger(__name__)
REFUSAL = {
    "zh": "抱歉，这个请求无法处理。",
    "en": "Sorry, I can't help with that request.",
}
TMS_MAX_CHARS = 10000


def language(text: str) -> str:
    return "zh" if CJK.search(text or "") else "en"


UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def normalize(text: str) -> str:
    """Fold width and case, decode \\uXXXX escapes (JSON tool arguments carry CJK that
    way), and drop spaces, punctuation and symbols, so 'a b', 'ａｂ', 'a*b' and '\\u0061b'
    all match the term 'ab'."""
    text = UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    text = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in text if unicodedata.category(c)[0] not in "PSZC")


@dataclass(frozen=True)
class Verdict:
    blocked: bool
    source: str = "none"  # keyword | classifier | outage | none
    category: str | None = None
    score: float | None = None
    degraded: bool = False


PASS = Verdict(False)


class KeywordLibrary:
    """Aho-Corasick over normalised terms. File: one `category<TAB>term` per line; # comments.
    Reloads when the file changes."""

    CHECK_SECONDS = 5  # look at the file at most this often
    SETTLE_SECONDS = 2  # and only load it once it has not changed for this long

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.mtime = None
        self.checked = 0.0
        self.version = "none"
        self.size = 0
        self._goto: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._out: list[list[str]] = [[]]
        if self.path is not None:
            self._load(self.path.stat().st_mtime_ns)  # the first load must succeed

    def reload(self):
        """Pick up a replaced file. Replace it atomically (write, then rename). A failed or
        partial read keeps the library already loaded."""
        now = time.monotonic()
        if self.path is None or now - self.checked < self.CHECK_SECONDS:
            return
        self.checked = now
        try:
            mtime = self.path.stat().st_mtime_ns
            if mtime == self.mtime or time.time() - mtime / 1e9 < self.SETTLE_SECONDS:
                return
            self._load(mtime)
        except Exception as exc:  # noqa: BLE001 - keep serving with the loaded library
            log.error("keyword library reload failed; keeping version %s: %s", self.version, exc)

    def _load(self, mtime):
        raw = self.path.read_bytes()
        terms = []
        for line in raw.decode("utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            category, _, term = line.partition("\t")
            term = normalize(term)
            if category.strip() and term:
                terms.append((category.strip(), term))
        if not terms:
            raise ValueError("keyword library has no terms")
        self._build(terms)
        self.version = hashlib.sha256(raw).hexdigest()[:16]
        self.size = len(terms)
        self.mtime = mtime

    def _build(self, terms):
        goto, fail, out = [{}], [0], [[]]
        for category, term in terms:
            node = 0
            for ch in term:
                if ch not in goto[node]:
                    goto.append({})
                    fail.append(0)
                    out.append([])
                    goto[node][ch] = len(goto) - 1
                node = goto[node][ch]
            out[node].append(category)
        queue = deque(goto[0].values())
        while queue:
            node = queue.popleft()
            for ch, child in goto[node].items():
                queue.append(child)
                f = fail[node]
                while f and ch not in goto[f]:
                    f = fail[f]
                fail[child] = goto[f].get(ch, 0) if goto[f].get(ch, 0) != child else 0
                out[child] = out[child] + out[fail[child]]
        self._goto, self._fail, self._out = goto, fail, out

    def search(self, text: str) -> str | None:
        """Category of the first term found, or None."""
        node = 0
        goto, fail, out = self._goto, self._fail, self._out
        for ch in normalize(text):
            while node and ch not in goto[node]:
                node = fail[node]
            node = goto[node].get(ch, 0)
            if out[node]:
                return out[node][0]
        return None


class TencentTextModeration:
    """Tencent Cloud TMS TextModeration (2020-12-29), TC3-HMAC-SHA256 signed."""

    service, version, action = "tms", "2020-12-29", "TextModeration"

    def __init__(
        self, secret_id, secret_key, region, endpoint, block_on=("Block",), timeout=0.8,
        transport=None,
    ):
        self.secret_id, self.secret_key, self.region = secret_id, secret_key, region
        self.endpoint = endpoint.rstrip("/")
        self.host = httpx.URL(self.endpoint).host
        self.block_on = set(block_on)
        self.client = httpx.AsyncClient(timeout=timeout, transport=transport)

    def sign(self, payload: str, timestamp: int) -> dict:
        date = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")
        canonical = "\n".join(
            [
                "POST",
                "/",
                "",
                f"content-type:application/json; charset=utf-8\nhost:{self.host}\n",
                "content-type;host",
                hashlib.sha256(payload.encode()).hexdigest(),
            ]
        )
        scope = f"{date}/{self.service}/tc3_request"
        to_sign = "\n".join(
            ["TC3-HMAC-SHA256", str(timestamp), scope, hashlib.sha256(canonical.encode()).hexdigest()]
        )

        def mac(key, msg):
            return hmac.new(key, msg.encode(), hashlib.sha256).digest()

        key = mac(mac(mac(("TC3" + self.secret_key).encode(), date), self.service), "tc3_request")
        signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
        return {
            "Authorization": (
                f"TC3-HMAC-SHA256 Credential={self.secret_id}/{scope}, "
                f"SignedHeaders=content-type;host, Signature={signature}"
            ),
            "Content-Type": "application/json; charset=utf-8",
            "Host": self.host,
            "X-TC-Action": self.action,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Version": self.version,
            "X-TC-Region": self.region,
        }

    async def _one(self, text: str) -> Verdict:
        payload = json.dumps(
            {"Content": base64.b64encode(text.encode()).decode()}, separators=(",", ":")
        )
        response = await self.client.post(
            self.endpoint + "/", content=payload, headers=self.sign(payload, int(time.time()))
        )
        response.raise_for_status()
        result = response.json()["Response"]
        if "Error" in result:
            raise RuntimeError(result["Error"].get("Code", "moderation_error"))
        suggestion = result.get("Suggestion", "Pass")
        return Verdict(
            suggestion in self.block_on,
            "classifier",
            result.get("Label") or None,
            float(result.get("Score") or 0),
        )

    async def check(self, text: str) -> Verdict:
        parts = [text[i : i + TMS_MAX_CHARS] for i in range(0, len(text), TMS_MAX_CHARS)] or [""]
        verdicts = await asyncio.gather(*(self._one(p) for p in parts))
        return next((v for v in verdicts if v.blocked), verdicts[0])

    async def close(self):
        await self.client.aclose()


class Safety:
    CLEARED_MAX = 50_000  # remembered classifier passes (hashes only)
    PARALLEL = 4  # concurrent moderation calls per check

    def __init__(self, keywords: KeywordLibrary, moderation, on_outage: str = "block", timeout=0.8):
        self.keywords, self.moderation = keywords, moderation
        self.on_outage, self.timeout = on_outage, timeout
        self.cleared: OrderedDict[str, None] = OrderedDict()

    async def check(self, text: str) -> Verdict:
        """Keywords, then the classifier, on one piece of text."""
        return await self.check_parts([text])

    async def check_parts(self, parts: list[str]) -> Verdict:
        """Keywords on every part; the classifier only on parts it has not cleared before,
        so a long conversation is not re-sent on every turn."""
        parts = [p for p in parts if p and p.strip()]
        if not parts:
            return PASS
        self.keywords.reload()
        for part in parts:
            category = self.keywords.search(part)
            if category:
                return Verdict(True, "keyword", category)
        fresh = [p for p in parts if self._key(p) not in self.cleared]
        if not fresh:
            return PASS
        verdict = await self._classify("\n".join(fresh))
        if not verdict.blocked and not verdict.degraded:
            for part in fresh:
                self.cleared[self._key(part)] = None
                self.cleared.move_to_end(self._key(part))
            while len(self.cleared) > self.CLEARED_MAX:
                self.cleared.popitem(last=False)
        return verdict

    @staticmethod
    def _key(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    async def _classify(self, text: str) -> Verdict:
        if self.moderation is None:
            return PASS
        batches = math.ceil(len(text) / TMS_MAX_CHARS / self.PARALLEL) or 1
        try:
            async with asyncio.timeout(min(self.timeout * batches, 5.0)):
                return await self.moderation.check(text)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - any vendor failure is an outage
            return Verdict(self.on_outage == "block", "outage", degraded=True)

    async def close(self):
        if self.moderation is not None and hasattr(self.moderation, "close"):
            await self.moderation.close()


def message_parts(message) -> list[str]:
    content = message.content
    if isinstance(content, list):
        content = "\n".join(p.text for p in content if getattr(p, "type", "") == "text")
    parts = [content or "", message.reasoning_content or ""]
    parts += [c.function.arguments or "" for c in message.tool_calls or []]
    return parts


def prompt_parts(req) -> list[str]:
    """Every piece of caller-supplied text a model will read: all roles (a caller can write
    system, developer or forged assistant turns), reasoning, tool-call arguments and the
    tool definitions."""
    parts = [p for m in req.messages for p in message_parts(m)]
    for tool in req.tools or []:
        parts += [tool.function.description or "", json.dumps(tool.function.parameters or {})]
    return [p for p in parts if p]


def prompt_text(req) -> str:
    """The user's own words, used only to pick the refusal language."""
    return "\n".join(
        p for m in req.messages if m.role in ("user", "tool") for p in message_parts(m)[:1] if p
    )


def answer_text(body: dict) -> str:
    out = []
    for choice in body.get("choices", []):
        message = choice.get("message") or choice.get("delta") or {}
        out += [message.get("content") or "", message.get("reasoning_content") or ""]
        out += [
            (call.get("function") or {}).get("arguments") or ""
            for call in message.get("tool_calls") or []
        ]
    return "".join(out)


class OutputBlocked(Exception):
    def __init__(self, verdict: Verdict):
        super().__init__(verdict.category or verdict.source)
        self.verdict = verdict


class OutputGuard:
    """Holds streamed chunks until a segment (sentence end, or ~80 CJK / 160 other
    characters) passes the check, checked together with the two segments before it.
    Text, reasoning and tool-call arguments all count."""

    def __init__(self, safety: Safety, cjk_limit: int = 80, other_limit: int = 160):
        self.safety = safety
        self.cjk_limit, self.other_limit = cjk_limit, other_limit
        self.held: list[dict] = []
        self.text = ""
        self.context: deque[str] = deque(maxlen=2)
        self.degraded = False

    def boundary(self) -> bool:
        text = self.text
        cjk = len(CJK.findall(text))
        sentence = cjk >= 2 or len(text) >= 8
        return (
            (sentence and SENTENCE_END.search(text[-1:]) is not None)
            or cjk >= self.cjk_limit
            or len(text) >= self.other_limit
        )

    async def push(self, chunk: dict) -> list[dict]:
        self.held.append(chunk)
        self.text += answer_text(chunk)
        return await self.release() if self.boundary() else []

    async def release(self) -> list[dict]:
        if not self.held:
            return []
        segment, chunks = self.text, self.held
        verdict = await self.safety.check("".join(self.context) + segment)
        if verdict.degraded:
            self.degraded = True
        if verdict.blocked:
            raise OutputBlocked(verdict)
        self.context.append(segment)
        self.held, self.text = [], ""
        return chunks


def from_settings(settings) -> Safety | None:
    if settings.gemini_demo_safety:
        settings.check_gemini()
        return Safety(KeywordLibrary(settings.keywords_path), None, "block")
    if settings.safety != "required":
        return None
    moderation = TencentTextModeration(
        settings.tms_secret_id,
        settings.tms_secret_key,
        settings.tms_region,
        settings.tms_endpoint,
        block_on=tuple(settings.tms_block_on),
    )
    return Safety(KeywordLibrary(settings.keywords_path), moderation, settings.safety_on_outage)
