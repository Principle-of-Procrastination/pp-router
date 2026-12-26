import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select

from pprouter.errors import GatewayError
from pprouter.models import Attempt, GatewayRequest, GeminiToolSignature, SafetyEvent, ToolBinding
from pprouter.providers import normalize_usage
from pprouter.security import digest

BILLING_ZONE = ZoneInfo("Asia/Shanghai")


class Records:
    def __init__(self, db):
        self.db = db

    async def start_request(self, caller, req, request_id, trace_id=None):
        now = time.time()
        async with self.db.session.begin() as session:
            session.add(
                GatewayRequest(
                    id=request_id,
                    company_id=caller.company.id,
                    application_id=caller.application.id,
                    grant_id=caller.grant.id,
                    key_id=caller.key.id,
                    environment=caller.key.environment,
                    month=datetime.fromtimestamp(now, BILLING_ZONE).strftime("%Y-%m"),
                    requested_model=req.model,
                    trace_id=trace_id,
                    started_at=now,
                    user_hash=digest(caller.company.id + ":" + req.user) if req.user else None,
                )
            )

    async def routing(self, request_id, info):
        async with self.db.session.begin() as session:
            row = await session.get(GatewayRequest, request_id)
            row.routing = info

    async def start_attempt(self, request_id, ordinal, phase, model):
        async with self.db.session.begin() as session:
            attempt = Attempt(
                request_id=request_id,
                ordinal=ordinal,
                phase=phase,
                provider=model.provider,
                model=model.id,
            )
            session.add(attempt)
            await session.flush()
            return attempt.id

    async def finish_attempt(
        self,
        attempt_id,
        *,
        status,
        usage=None,
        upstream_id=None,
        reported_model=None,
        error_code=None,
        first_token_ms=None,
        caller=None,
        tool_ids=(),
        signatures=None,
        mode=None,
    ):
        async with self.db.session.begin() as session:
            row = await session.get(Attempt, attempt_id)
            if row.status != "running":
                return
            row.status = status
            row.error_code = error_code
            row.finished_at = time.time()
            row.upstream_request_id = upstream_id[:256] if isinstance(upstream_id, str) else None
            row.reported_model = reported_model[:256] if isinstance(reported_model, str) else None
            row.first_token_ms = first_token_ms
            for key, value in normalize_usage(usage, provider=row.provider, model=row.model).items():
                setattr(row, key, value)
            if caller and status == "succeeded":
                for tool_id in set(tool_ids):
                    existing = await session.scalar(
                        select(ToolBinding).where(
                            ToolBinding.grant_id == caller.grant.id,
                            ToolBinding.environment == caller.key.environment,
                            ToolBinding.tool_call_id == tool_id,
                        )
                    )
                    if existing:
                        # Never replace a live binding with a different model/mode.
                        if existing.model != row.model or existing.mode != mode:
                            raise GatewayError(
                                502,
                                "tool_binding_collision",
                                "Upstream reused a tool ID across incompatible models.",
                            )
                    else:
                        session.add(
                            ToolBinding(
                                grant_id=caller.grant.id,
                                environment=caller.key.environment,
                                tool_call_id=tool_id,
                                model=row.model,
                                mode=mode or {},
                                request_id=row.request_id,
                            )
                        )

                if signatures:
                    now = time.time()
                    await session.execute(
                        delete(GeminiToolSignature).where(GeminiToolSignature.expires_at <= now)
                    )
                    for key, signature in signatures.items():
                        previous = await session.get(GeminiToolSignature, key)
                        if previous is None:
                            session.add(
                                GeminiToolSignature(
                                    id=key, signature=signature, expires_at=now + 24 * 3600
                                )
                            )
                        elif previous.signature != signature:
                            raise GatewayError(
                                502, "tool_binding_collision", "Conflicting tool continuation."
                            )

    async def gemini_signatures(self, keys):
        async with self.db.session() as session:
            rows = await session.scalars(
                select(GeminiToolSignature).where(
                    GeminiToolSignature.id.in_(keys),
                    GeminiToolSignature.expires_at > time.time(),
                )
            )
            return {row.id: row.signature for row in rows}

    async def finish_request(self, request_id, status, model=None, error=None):
        async with self.db.session.begin() as session:
            row = await session.get(GatewayRequest, request_id)
            if row.status == "running":
                row.status = status
                row.actual_model = model
                row.error_code = error
                row.finished_at = time.time()

    async def tool_binding(self, caller, ids):
        async with self.db.session() as session:
            bindings = list(
                await session.scalars(
                    select(ToolBinding).where(
                        ToolBinding.grant_id == caller.grant.id,
                        ToolBinding.environment == caller.key.environment,
                        ToolBinding.tool_call_id.in_(ids),
                    )
                )
            )
            if len(bindings) != len(set(ids)):
                return None
            if len({(b.model, str(sorted(b.mode.items()))) for b in bindings}) != 1:
                return None
            return bindings[0]


def subject(caller, req) -> str:
    """Who strikes count against: the named end user only when the grant vouches for its
    `user` ids; otherwise the API key, so rotating `user` cannot reset the count."""
    if req.user and caller.grant.trust_end_user:
        return digest(caller.company.id + ":" + req.user)
    return "key:" + caller.key.id


class SafetyRecords:
    def __init__(self, db):
        self.db = db

    async def event(self, request_id, caller, who, direction, verdict, keyword_version):
        async with self.db.session.begin() as session:
            session.add(
                SafetyEvent(
                    request_id=request_id,
                    company_id=caller.company.id,
                    subject=who,
                    direction=direction,
                    action=(
                        "unavailable"
                        if verdict.source == "outage" and verdict.blocked
                        else "blocked" if verdict.blocked else "degraded"
                    ),
                    source=verdict.source,
                    category=verdict.category,
                    score=verdict.score,
                    keyword_version=keyword_version,
                )
            )

    async def suspended_until(self, who, settings, now=None) -> float | None:
        """End of the suspension this subject is serving, or None.

        Suspended when the last `strikes_in_row` blocked-or-not outcomes of this subject's
        requests were all blocks, or when it had `strikes_per_day` blocks in 24 hours."""
        now = now or time.time()
        window = now - 24 * 3600
        async with self.db.session() as session:
            blocks = list(
                await session.scalars(
                    select(SafetyEvent.created_at)
                    .where(
                        SafetyEvent.subject == who,
                        SafetyEvent.action == "blocked",
                        SafetyEvent.created_at >= now - settings.suspension_seconds - 24 * 3600,
                    )
                    .order_by(SafetyEvent.created_at.desc())
                )
            )
            if not blocks:
                return None
            until = blocks[0] + settings.suspension_seconds
            if until <= now:
                return None
            if sum(1 for t in blocks if t >= window) >= settings.strikes_per_day:
                return until
            if who.startswith("key:"):
                filters = [GatewayRequest.key_id == who[4:]]
            else:
                filters = [GatewayRequest.user_hash == who]
            recent = list(
                await session.scalars(
                    select(GatewayRequest.status)
                    .where(
                        *filters,
                        GatewayRequest.status != "running",
                        # Refusals while suspended are not new outcomes; they must not
                        # break the row that caused the suspension.
                        GatewayRequest.error_code.is_distinct_from("account_suspended"),
                    )
                    .order_by(GatewayRequest.started_at.desc())
                    .limit(settings.strikes_in_row)
                )
            )
            if len(recent) == settings.strikes_in_row and all(s == "blocked" for s in recent):
                return until
            return None

    async def counts(self, company_id=None) -> dict:
        async with self.db.session() as session:
            query = select(SafetyEvent.direction, SafetyEvent.action, func.count()).group_by(
                SafetyEvent.direction, SafetyEvent.action
            )
            if company_id:
                query = query.where(SafetyEvent.company_id == company_id)
            return {f"{d}.{a}": n for d, a, n in (await session.execute(query)).all()}

