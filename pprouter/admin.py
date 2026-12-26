import asyncio
import secrets
import time
from typing import Literal, get_args

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field
from sqlalchemy import delete, select

from pprouter.catalog import DEFAULT_POLICY, GEMINI_NEON, GRANT_MODEL_IDS, MODEL_IDS
from pprouter.db import insert
from pprouter.errors import GatewayError
from pprouter.limits import CONTEXT_TOKENS, OUTPUT_TOKENS
from pprouter.models import (
    AccessKey,
    AdminSession,
    Alias,
    AdminUser,
    Application,
    Attempt,
    AuditLog,
    Company,
    CompanyApplication,
    GatewayRequest,
    Model,
)
from pprouter.schemas import ChatRequest, StrictModel
from pprouter.security import (
    COOKIE,
    Caller,
    access_key,
    admin_actor,
    check_origin,
    digest,
    new_key,
    provisioning_actor,
    verify_password,
)

admin = APIRouter(prefix="/admin/v1", dependencies=[Depends(admin_actor)])
internal = APIRouter(prefix="/internal/v1", dependencies=[Depends(provisioning_actor)])
auth = APIRouter(prefix="/admin/v1/auth")


def public(row):
    blocked = {"password_hash", "digest", "csrf_token"}
    return {
        c.name: getattr(row, c.name)
        for c in row.__table__.columns
        if c.name not in blocked
    }


async def actor(request):
    if request.url.path.startswith("/internal/"):
        return await provisioning_actor(request)
    return f"admin:{request.state.admin_user.id}"


def audit(session, who, action, target, details=None):
    session.add(
        AuditLog(actor=who, action=action, target=target, details=details or {})
    )


async def get(session, cls, id):
    row = await session.get(cls, id)
    if row is None:
        raise GatewayError(404, "not_found", "Record not found.")
    return row


class Login(StrictModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


@auth.post("/login")
async def login(body: Login, request: Request, response: Response):
    check_origin(request)
    await request.app.state.limits.rate(
        "login:" + (request.client.host if request.client else "local"), 10
    )
    db = request.app.state.db
    async with db.session.begin() as session:
        user = await session.scalar(
            select(AdminUser).where(AdminUser.username == body.username)
        )
        encoded = user.password_hash if user else request.app.state.dummy_hash
        valid = await asyncio.to_thread(verify_password, encoded, body.password)
        if not user or not valid or not user.enabled:
            raise GatewayError(
                401, "invalid_credentials", "Username or password is incorrect."
            )
        await session.execute(
            delete(AdminSession).where(AdminSession.expires_at <= time.time())
        )
        old = request.cookies.get(COOKIE)
        if old:
            await session.execute(
                delete(AdminSession).where(AdminSession.digest == digest(old))
            )
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        session.add(
            AdminSession(
                user_id=user.id,
                digest=digest(token),
                csrf_token=csrf,
                expires_at=time.time() + request.app.state.settings.session_seconds,
            )
        )
        audit(session, f"admin:{user.id}", "login", user.id)
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=request.app.state.settings.cookie_secure,
        max_age=request.app.state.settings.session_seconds,
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"username": user.username, "csrf_token": csrf}


@admin.get("/auth/me")
async def me(request: Request):
    return {
        "username": request.state.admin_user.username,
        "csrf_token": request.state.admin_session.csrf_token,
    }


@admin.post("/auth/logout")
async def logout(request: Request, response: Response):
    async with request.app.state.db.session.begin() as session:
        await session.execute(
            delete(AdminSession).where(
                AdminSession.id == request.state.admin_session.id
            )
        )
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


class CompanyInput(StrictModel):
    code: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=160)
    external_id: str | None = Field(default=None, min_length=1, max_length=160)


class Enabled(StrictModel):
    enabled: bool


@admin.get("/companies")
async def companies(request: Request):
    async with request.app.state.db.session() as session:
        return [
            public(x)
            for x in await session.scalars(select(Company).order_by(Company.created_at))
        ]


@admin.post("/companies")
@internal.post("/companies")
async def create_company(body: CompanyInput, request: Request):
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        if body.external_id:
            row = await session.scalar(
                insert(session, Company)
                .values(**body.model_dump())
                .on_conflict_do_nothing(index_elements=[Company.external_id])
                .returning(Company)
            )
            if row is None:
                row = await session.scalar(
                    select(Company).where(Company.external_id == body.external_id)
                )
                return public(row)
        else:
            row = Company(**body.model_dump())
            session.add(row)
            await session.flush()
        audit(session, who, "company.create", row.id)
        return public(row)


@admin.patch("/companies/{id}")
@internal.patch("/companies/{id}")
async def update_company(id: str, body: Enabled, request: Request):
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        row = await get(session, Company, id)
        if (row.external_id or "").startswith("pp-suite-production:"):
            raise GatewayError(
                409,
                "suite_managed",
                "Manage this company in the PP Suite platform console.",
            )
        row.enabled = body.enabled
        audit(session, who, "company.update", id, body.model_dump())
        return public(row)


class Residency(StrictModel):
    residency: Literal["cn_only", "allow_sg"]
    country: str = Field(pattern=r"^[A-Z]{2}$")


@admin.put("/companies/{id}/residency")
async def set_residency(id: str, body: Residency, request: Request):
    # Admin only: a compliance decision, so it also applies to Suite-managed companies.
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        row = await get(session, Company, id)
        before = {"residency": row.residency, "country": row.country}
        row.residency, row.country = body.residency, body.country
        audit(session, who, "company.residency", id, {"before": before, "after": body.model_dump()})
        return public(row)


class AppInput(StrictModel):
    code: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=2000)


@admin.get("/applications")
async def applications(request: Request):
    async with request.app.state.db.session() as session:
        return [public(x) for x in await session.scalars(select(Application))]


@admin.post("/applications")
async def create_application(body: AppInput, request: Request):
    async with request.app.state.db.session.begin() as session:
        row = Application(**body.model_dump())
        session.add(row)
        await session.flush()
        audit(session, await actor(request), "application.create", row.id)
        return public(row)


@admin.patch("/applications/{id}")
async def update_application(id: str, body: Enabled, request: Request):
    async with request.app.state.db.session.begin() as session:
        row = await get(session, Application, id)
        row.enabled = body.enabled
        audit(
            session, await actor(request), "application.update", id, body.model_dump()
        )
        return public(row)


class Policy(StrictModel):
    classifier_model: Literal["deepseek-flash"] = "deepseek-flash"
    default_model: str = "deepseek-flash"
    fallback_order: list[str] = Field(
        default_factory=lambda: list(MODEL_IDS), min_length=1, max_length=3
    )
    task_routes: dict[str, str] = Field(
        default_factory=lambda: dict(DEFAULT_POLICY["task_routes"])
    )


class GrantSettings(StrictModel):
    enabled: bool = True
    allowed_models: list[str] = Field(
        default_factory=lambda: list(MODEL_IDS), min_length=1, max_length=len(GRANT_MODEL_IDS)
    )
    rpm: int = Field(default=60, ge=1, le=10000)
    concurrency: int = Field(default=4, ge=1, le=128)
    max_output_tokens: int = Field(default=OUTPUT_TOKENS, ge=256, le=OUTPUT_TOKENS)
    policy: Policy = Field(default_factory=Policy)
    allowed_aliases: list[str] = Field(default_factory=list, max_length=16)
    expose_raw_models: bool = True
    trust_end_user: bool = False

    def checked(self):
        if any(v not in GRANT_MODEL_IDS for v in self.allowed_models):
            raise GatewayError(400, "invalid_model", "Unknown grant model.")
        values = [
            self.policy.default_model,
            self.policy.classifier_model,
        ]
        values += self.policy.fallback_order + list(self.policy.task_routes.values())
        if any(v not in MODEL_IDS for v in values):
            raise GatewayError(
                400, "invalid_model", "Policy contains an unknown model."
            )
        if self.policy.default_model not in self.allowed_models:
            raise GatewayError(
                400, "invalid_policy", "Default model must be authorized."
            )
        if set(self.policy.task_routes) - set(DEFAULT_POLICY["task_routes"]):
            raise GatewayError(
                400, "invalid_policy", "Policy contains an unknown task category."
            )
        return self.model_dump()


async def check_aliases(session, names):
    known = set(await session.scalars(select(Alias.id).where(Alias.id.in_(names)))) if names else set()
    if set(names) - known:
        raise GatewayError(400, "invalid_alias", "Grant names an alias that does not exist.")


class AliasInput(StrictModel):
    description: str = Field(default="", max_length=600)
    enabled: bool = True
    deployments: list[str] = Field(min_length=1, max_length=8)
    identity_prompt: str | None = Field(default=None, max_length=2000)


ALIAS_NAME = r"[a-z0-9][a-z0-9-]{1,63}"


@admin.get("/aliases")
async def aliases(request: Request):
    async with request.app.state.db.session() as session:
        return [public(x) for x in await session.scalars(select(Alias).order_by(Alias.id))]


@admin.put("/aliases/{id}")
async def put_alias(id: str, body: AliasInput, request: Request):
    import re

    if not re.fullmatch(ALIAS_NAME, id) or id in ("auto", GEMINI_NEON):
        raise GatewayError(400, "invalid_alias", "Alias names use a-z, 0-9 and '-'.")
    if len(set(body.deployments)) != len(body.deployments):
        raise GatewayError(400, "invalid_alias", "Each deployment may appear once.")
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        if await session.get(Model, id) is not None:
            raise GatewayError(400, "invalid_alias", "An alias cannot reuse a model id.")
        known = set(await session.scalars(select(Model.id).where(Model.id.in_(body.deployments))))
        if set(body.deployments) - known:
            raise GatewayError(400, "invalid_alias", "Deployments must be existing model ids.")
        row = await session.get(Alias, id)
        values = body.model_dump()
        if row is None:
            row = Alias(id=id, **values)
            session.add(row)
            action = "alias.create"
        else:
            for key, value in values.items():
                setattr(row, key, value)
            action = "alias.update"
        await session.flush()
        audit(session, who, action, id, values)
        return public(row)


class GrantInput(GrantSettings):
    company_id: str
    application_id: str


@admin.get("/grants")
async def grants(request: Request):
    async with request.app.state.db.session() as session:
        return [public(x) for x in await session.scalars(select(CompanyApplication))]


@admin.post("/grants")
@internal.post("/grants")
async def create_grant(body: GrantInput, request: Request):
    values = body.checked()
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        await get(session, Company, body.company_id)
        await get(session, Application, body.application_id)
        await check_aliases(session, values["allowed_aliases"])
        row = await session.scalar(
            insert(session, CompanyApplication)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[
                    CompanyApplication.company_id,
                    CompanyApplication.application_id,
                ]
            )
            .returning(CompanyApplication)
        )
        if row is None:
            row = await session.scalar(
                select(CompanyApplication).where(
                    CompanyApplication.company_id == body.company_id,
                    CompanyApplication.application_id == body.application_id,
                )
            )
            return public(row)
        audit(session, who, "grant.create", row.id)
        return public(row)


@admin.put("/grants/{id}")
@internal.put("/grants/{id}")
async def update_grant(id: str, body: GrantSettings, request: Request):
    values = body.checked()
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        row = await get(session, CompanyApplication, id)
        company = await get(session, Company, row.company_id)
        await check_aliases(session, values["allowed_aliases"])
        if (company.external_id or "").startswith(
            "pp-suite-production:"
        ) and row.enabled != body.enabled:
            raise GatewayError(
                409,
                "suite_managed",
                "Manage this product in the PP Suite platform console.",
            )
        for key, value in values.items():
            setattr(row, key, value)
        row.policy_version += 1
        audit(session, who, "grant.update", id, values)
        return public(row)


class KeyInput(StrictModel):
    grant_id: str | None = None
    name: str = Field(min_length=1, max_length=80)
    environment: str = Field(default="local", pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    expires_at: float | None = None


@admin.get("/keys")
async def keys(request: Request):
    async with request.app.state.db.session() as session:
        return [
            public(x)
            for x in await session.scalars(
                select(AccessKey).order_by(AccessKey.created_at.desc())
            )
        ]


@admin.post("/keys")
@internal.post("/keys")
async def issue_key(body: KeyInput, request: Request):
    who = await actor(request)
    if who.startswith("service:") and body.grant_id is None:
        raise GatewayError(
            403, "forbidden", "Only admins may issue provisioning credentials."
        )
    if body.expires_at is not None and body.expires_at <= time.time():
        raise GatewayError(400, "invalid_expiry", "Expiry must be in the future.")
    async with request.app.state.db.session.begin() as session:
        if body.grant_id:
            await get(session, CompanyApplication, body.grant_id)
        raw = new_key("application" if body.grant_id else "provisioning")
        row = access_key(raw, **body.model_dump())
        session.add(row)
        await session.flush()
        audit(session, who, "key.issue", row.id)
        return {**public(row), "secret": raw}


@admin.post("/keys/{id}/revoke")
@internal.post("/keys/{id}/revoke")
async def revoke(id: str, request: Request):
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        row = await get(session, AccessKey, id)
        if who.startswith("service:") and row.kind != "application":
            raise GatewayError(
                403, "forbidden", "Only admins may revoke provisioning credentials."
            )
        row.enabled = False
        audit(session, who, "key.revoke", id)
    return {"ok": True}


@admin.post("/keys/{id}/rotate")
async def rotate(id: str, request: Request):
    async with request.app.state.db.session.begin() as session:
        row = await get(session, AccessKey, id)
        row.enabled = False
        raw = new_key(row.kind)
        replacement = access_key(
            raw,
            name=row.name,
            grant_id=row.grant_id,
            environment=row.environment,
            expires_at=row.expires_at,
        )
        session.add(replacement)
        await session.flush()
        audit(
            session,
            await actor(request),
            "key.rotate",
            id,
            {"replacement_id": replacement.id},
        )
        return {**public(replacement), "secret": raw}


@admin.get("/models")
async def models(request: Request):
    async with request.app.state.db.session() as session:
        return [
            {
                **public(x),
                "vision": x.vision and not (
                    x.provider == "gemini" and request.app.state.settings.gemini_demo_safety
                ),
                "configured": request.app.state.providers.configured(x.provider, model_id=x.id),
            }
            for x in await session.scalars(select(Model))
        ]


@admin.patch("/models/{id}")
async def update_model(id: str, body: Enabled, request: Request):
    async with request.app.state.db.session.begin() as session:
        row = await get(session, Model, id)
        row.enabled = body.enabled
        audit(session, await actor(request), "model.update", id, body.model_dump())
        return public(row)


class SgModelInput(StrictModel):
    vision: bool = False
    tools: bool = True
    formats: list[Literal["text", "json_object", "json_schema"]] = Field(
        default_factory=lambda: ["text", "json_object"], min_length=1
    )
    context_tokens: int = Field(default=CONTEXT_TOKENS, ge=4096, le=CONTEXT_TOKENS)
    max_output_tokens: int = Field(default=OUTPUT_TOKENS, ge=256, le=OUTPUT_TOKENS)


@admin.put("/models/{id}/sg")
async def register_sg_model(id: str, body: SgModelInput, request: Request):
    """Register or update a Singapore deployment. The id is the served model name on
    sg-gateway. New entries are class A (self-hosted open weights) and start disabled."""
    import re

    if id == GEMINI_NEON or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,63}", id):
        raise GatewayError(400, "invalid_model", "Use a-z, 0-9, '.', '_' and '-'.")
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        if await session.get(Alias, id) is not None:
            raise GatewayError(400, "invalid_model", "A model cannot reuse an alias name.")
        row = await session.get(Model, id)
        values = body.model_dump()
        if row is None:
            row = Model(id=id, provider="sg", enabled=False, access_class="A", **values)
            session.add(row)
            action = "model.create"
        elif row.provider != "sg":
            raise GatewayError(409, "conflict", "Only Singapore models are managed here.")
        else:
            for key, value in values.items():
                setattr(row, key, value)
            action = "model.update"
        await session.flush()
        audit(session, who, action, id, values)
        return public(row)


class ModelAccess(StrictModel):
    access_class: Literal["A", "B", "C", "D"]
    permitted_countries: list[str] = Field(min_length=1, max_length=64)


@admin.put("/models/{id}/access")
async def set_model_access(id: str, body: ModelAccess, request: Request):
    import re

    if any(c != "*" and not re.fullmatch(r"[A-Z]{2}", c) for c in body.permitted_countries):
        raise GatewayError(400, "invalid_country", "Use ISO country codes such as CN, or *.")
    if body.access_class == "C" and ("*" in body.permitted_countries or "CN" in body.permitted_countries):
        raise GatewayError(
            400, "invalid_access", "Class C models can never be permitted for China."
        )
    who = await actor(request)
    async with request.app.state.db.session.begin() as session:
        row = await get(session, Model, id)
        if row.provider == "gemini" and body.access_class != "C":
            raise GatewayError(400, "invalid_access", "Gemini requires access class C.")
        before = {"access_class": row.access_class, "permitted_countries": row.permitted_countries}
        row.access_class, row.permitted_countries = body.access_class, body.permitted_countries
        audit(session, who, "model.access", id, {"before": before, "after": body.model_dump()})
        return public(row)


@admin.get("/requests")
async def requests(
    request: Request,
    company_id: str | None = None,
    application_id: str | None = None,
    status: str | None = None,
    offset: int = 0,
):
    query = select(GatewayRequest)
    for key, value in {
        "company_id": company_id,
        "application_id": application_id,
        "status": status,
    }.items():
        if value:
            query = query.where(getattr(GatewayRequest, key) == value)
    async with request.app.state.db.session() as session:
        return [
            public(x)
            for x in await session.scalars(
                query.order_by(GatewayRequest.started_at.desc())
                .limit(50)
                .offset(max(0, offset))
            )
        ]


@admin.get("/requests/{id}")
async def request_detail(id: str, request: Request):
    async with request.app.state.db.session() as session:
        row = await get(session, GatewayRequest, id)
        attempts = await session.scalars(
            select(Attempt).where(Attempt.request_id == id).order_by(Attempt.ordinal)
        )
        return {**public(row), "attempts": [public(x) for x in attempts]}


@admin.get("/audit")
async def audits(request: Request):
    async with request.app.state.db.session() as session:
        return [
            public(x)
            for x in await session.scalars(
                select(AuditLog).order_by(AuditLog.created_at.desc()).limit(200)
            )
        ]


class Playground(StrictModel):
    key_id: str
    request: ChatRequest


async def playground_caller(body: Playground, request: Request):
    async with request.app.state.db.session() as session:
        key = await get(session, AccessKey, body.key_id)
        if (
            key.kind != "application"
            or not key.enabled
            or (key.expires_at and key.expires_at <= time.time())
        ):
            raise GatewayError(
                403, "invalid_api_key", "Select an active application key."
            )
        grant = await get(session, CompanyApplication, key.grant_id)
        company = await get(session, Company, grant.company_id)
        application = await get(session, Application, grant.application_id)
        if not (grant.enabled and company.enabled and application.enabled):
            raise GatewayError(
                403, "access_disabled", "Company or application access is disabled."
            )
        return Caller(key, grant, company, application)


@admin.post("/playground")
async def playground(body: Playground, request: Request):
    caller = await playground_caller(body, request)
    return await request.app.state.gateway.handle(request, body.request, caller)


@admin.post("/routing/preview")
async def routing_preview(body: Playground, request: Request):
    caller = await playground_caller(body, request)
    return await request.app.state.gateway.handle(
        request, body.request, caller, routing_only=True
    )


SuiteProduct = Literal["pp_chat", "pp_code", "pp_sheets", "pp_cad"]


class SuiteCompany(StrictModel):
    name: str = Field(min_length=1, max_length=160)
    enabled: bool
    # Only hashes cross this control API. The Suite retains each encrypted plaintext key.
    grants: dict[SuiteProduct, str]


@internal.put("/suite/companies/{code}")
async def apply_suite_company(code: str, body: SuiteCompany, request: Request):
    import re

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", code) or any(
        not re.fullmatch(r"[0-9a-f]{64}", value) for value in body.grants.values()
    ):
        raise GatewayError(
            400, "invalid_company", "Invalid company or credential digest."
        )
    who = await actor(request)
    external = "pp-suite-production:" + code
    async with request.app.state.db.session.begin() as session:
        # Start with a write so concurrent transactions serialize before inspecting state.
        await session.execute(
            insert(session, Company)
            .values(code=code, name=body.name, external_id=external)
            .on_conflict_do_nothing()
        )
        company = await session.scalar(
            select(Company).where(Company.external_id == external)
        )
        if company is None or company.code != code:
            raise GatewayError(
                409,
                "company_conflict",
                "Company identity already belongs to another record.",
            )
        company.enabled, company.name = body.enabled, body.name
        for product in get_args(SuiteProduct):
            app = await session.scalar(
                select(Application).where(Application.code == product)
            )
            if app is None and product not in body.grants:
                continue
            if app is None:
                raise GatewayError(
                    409, "unknown_application", "Register the Suite product first."
                )
            grant = await session.scalar(
                select(CompanyApplication).where(
                    CompanyApplication.company_id == company.id,
                    CompanyApplication.application_id == app.id,
                )
            )
            wanted = body.grants.get(product)
            if not wanted:
                if grant is not None:
                    grant.enabled = False
                continue
            if grant is None:
                grant = CompanyApplication(
                    company_id=company.id,
                    application_id=app.id,
                    **GrantSettings().checked(),
                )
                session.add(grant)
                await session.flush()
            grant.enabled = True
            key = await session.scalar(
                select(AccessKey).where(AccessKey.digest == wanted)
            )
            if key is None:
                session.add(
                    AccessKey(
                        name="Suite production " + product,
                        kind="application",
                        grant_id=grant.id,
                        environment="production",
                        prefix="suite-managed",
                        digest=wanted,
                    )
                )
            elif (
                key.grant_id != grant.id
                or key.environment != "production"
                or not key.enabled
            ):
                raise GatewayError(
                    409,
                    "key_conflict",
                    "The configured key is revoked or has another owner.",
                )
        audit(
            session,
            who,
            "suite.company.sync",
            company.id,
            {"products": sorted(body.grants)},
        )
        return {"id": company.id, "code": company.code, "enabled": company.enabled}
