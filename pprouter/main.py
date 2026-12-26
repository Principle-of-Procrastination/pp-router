import asyncio
import re
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from pprouter.admin import admin, auth, internal
from pprouter.bootstrap import register_gemini
from pprouter.config import Settings
from pprouter.db import Database, acquire_single_writer, migrate
from pprouter.errors import GatewayError
from pprouter.gateway import Gateway
from pprouter.limits import CONTEXT_TOKENS, OUTPUT_TOKENS
from pprouter.models import Alias, Model
from pprouter.providers import ProviderPool
from pprouter.routing import permitted
from pprouter import reports  # noqa: F401  register report routes
from pprouter.schemas import ChatRequest
from pprouter.security import Limits, authenticate_key, hash_password
from pprouter.safety import from_settings as safety_from_settings
from pprouter.shared_limits import RedisLimits


class BodyLimit:
    def __init__(self, app, maximum):
        self.app, self.maximum = app, maximum

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        parts, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > self.maximum:
                response = JSONResponse(
                    GatewayError(
                        413, "request_too_large", "Request body exceeds 20 MiB."
                    ).payload(),
                    status_code=413,
                )
                return await response(scope, receive, send)
            parts.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": b"".join(parts), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def create_app(settings=None, providers=None, safety=None):
    settings = settings or Settings.from_env()
    settings.check_gemini()

    @asynccontextmanager
    async def lifespan(app):
        release = await acquire_single_writer(settings)
        db = None
        pool = None
        limits = Limits(settings.max_concurrent)
        try:
            await asyncio.to_thread(migrate, settings)
            db = Database(settings)
            if settings.gemini_api_key:
                await register_gemini(db)
            await db.recover(settings.max_request_seconds if settings.multi_process else None)
            pool = providers or ProviderPool(settings)
            if hasattr(pool, "start"):
                await pool.start()
            app.state.settings, app.state.db, app.state.providers = settings, db, pool
            if settings.shared_limits:
                limits = RedisLimits(
                    settings.redis_url, settings.max_concurrent, settings.max_request_seconds
                )
                await limits.ping()
            app.state.limits = limits
            app.state.dummy_hash = await hash_password("invalid-login-placeholder")
            guard = safety
            if guard is None or settings.gemini_demo_safety:
                guard = safety_from_settings(settings)
            app.state.safety = guard
            app.state.gateway = Gateway(db, settings, pool, app.state.limits, guard)
            yield
        finally:
            if pool:
                await pool.close()
            if db:
                await db.close()
            if isinstance(limits, RedisLimits):
                await limits.close()
            if getattr(app.state, "safety", None) is not None:
                await app.state.safety.close()
            await release()

    app = FastAPI(title="pp-router", version="1.0.0", lifespan=lifespan)
    app.add_middleware(BodyLimit, maximum=settings.max_body_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH"],
        allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Trace-ID"],
        expose_headers=["X-Request-ID", "Retry-After"],
    )

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(GatewayError)
    async def gateway_error(request, exc):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        if exc.request_id:
            headers["X-Request-ID"] = exc.request_id
        return JSONResponse(exc.payload(), status_code=exc.status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Never echo a request body, inline image, prompt or secret in an error response.
        fields = ", ".join(".".join(str(x) for x in error["loc"]) for error in exc.errors()[:5])
        return JSONResponse(
            GatewayError(400, "invalid_request", "Invalid fields: " + fields).payload(),
            status_code=400,
        )

    @app.exception_handler(IntegrityError)
    async def conflict(request, exc):
        return JSONResponse(
            GatewayError(409, "conflict", "Record already exists or conflicts.").payload(),
            status_code=409,
        )

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request, exc):
        return JSONResponse(
            GatewayError(
                503,
                "storage_unavailable",
                "Storage is unavailable; new upstream calls are blocked.",
            ).payload(),
            status_code=503,
        )

    @app.get("/health")
    async def health():
        async with app.state.db.session() as session:
            await session.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "providers": {
                p: app.state.providers.configured(p) for p in ("deepseek", "kimi", "sg", "gemini")
            },
        }

    @app.get("/v1/models")
    async def models(caller=Depends(authenticate_key)):
        async with app.state.db.session() as session:
            models = list(await session.scalars(select(Model).where(Model.enabled.is_(True))))
            aliases = list(
                await session.scalars(
                    select(Alias)
                    .where(Alias.enabled.is_(True), Alias.id.in_(caller.grant.allowed_aliases or []))
                    .order_by(Alias.id)
                )
            )
        by_id = {m.id: m for m in models}
        public = []
        for alias in aliases:
            served = [
                by_id[d]
                for d in alias.deployments
                if d in by_id
                and app.state.providers.configured(by_id[d].provider, model_id=d)
                and permitted(by_id[d], caller.company, settings)
            ]
            if served:
                public.append(
                    {
                        "id": alias.id,
                        "object": "model",
                        "created": 0,
                        "owned_by": "pp",
                        "context_tokens": min(
                            min(m.context_tokens for m in served), CONTEXT_TOKENS
                        ),
                        "max_output_tokens": min(
                            min(m.max_output_tokens for m in served),
                            caller.grant.max_output_tokens,
                            OUTPUT_TOKENS,
                        ),
                    }
                )
        if not caller.grant.expose_raw_models:
            return {"object": "list", "data": public}
        items = [
            {
                "id": m.id,
                "object": "model",
                "created": 0,
                "owned_by": m.provider,
                "input_modalities": ["text", "image"]
                if m.vision and not (m.provider == "gemini" and settings.gemini_demo_safety)
                else ["text"],
                "context_tokens": min(m.context_tokens, CONTEXT_TOKENS),
                "max_output_tokens": min(
                    m.max_output_tokens, caller.grant.max_output_tokens, OUTPUT_TOKENS
                ),
            }
            for m in models
            if m.id in caller.grant.allowed_models
            and app.state.providers.configured(m.provider, model_id=m.id)
            and permitted(m, caller.company, settings)
        ]
        automatic = [m for m in items if m["owned_by"] != "gemini"]
        if automatic:
            items.insert(
                0,
                {
                    "id": "auto",
                    "object": "model",
                    "created": 0,
                    "owned_by": "pp-router",
                    "context_tokens": min(m["context_tokens"] for m in automatic),
                    "max_output_tokens": min(m["max_output_tokens"] for m in automatic),
                },
            )
        return {"object": "list", "data": public + items}

    @app.post("/v1/chat/completions")
    async def completions(body: ChatRequest, request: Request, caller=Depends(authenticate_key)):
        trace = request.headers.get("x-trace-id")
        if trace and not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", trace):
            raise GatewayError(400, "invalid_trace_id", "Trace ID must be a short identifier.")
        return await app.state.gateway.handle(request, body, caller, trace)

    app.include_router(auth)
    app.include_router(admin)
    app.include_router(internal)
    return app


app = create_app()
