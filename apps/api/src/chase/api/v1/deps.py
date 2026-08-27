"""The request pipeline, as dependencies (API 1.3).

    CORS -> RequestID -> Logging -> RateLimit -> AuthN -> UserProjection
         -> OrgResolution -> AuthZ -> Handler

The first three are middleware (``main.py``); everything from ``RateLimit``
onward needs a resolved identity and so lives here.

The ordering is not cosmetic. ``AuthZ`` runs as a **route dependency**, never as
an ``if`` inside a handler -- a handler that forgets its check looks exactly like
one that does not need it, and there is a test that enumerates the router and
fails on any route declaring neither an auth dependency nor membership of an
explicit public allowlist (SECURITY 5).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

import httpx
from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from chase.config import Settings, get_settings
from chase.core.context import ActorContext
from chase.core.errors import (
    InvalidTokenError,
    OnboardingRequiredError,
    PermissionDeniedError,
    UnauthenticatedError,
)
from chase.core.jwks import JwksCache
from chase.core.logging import bind_request_context
from chase.core.ratelimit import Limit, RateLimiter
from chase.db.session import (
    async_session_scope,
    set_organization_scope_async,
    set_user_scope_async,
)
from chase.models.enums import MemberRole
from chase.models.membership import Membership
from chase.models.user import User
from chase.repositories.accounting_connections import AccountingConnectionRepository
from chase.repositories.audit_logs import AuditLogRepository
from chase.repositories.invitations import InvitationRepository
from chase.repositories.memberships import MembershipRepository
from chase.repositories.organizations import OrganizationRepository
from chase.repositories.users import UserRepository
from chase.services.audit import AuditService
from chase.services.identity import ClerkClaims, IdentityService
from chase.services.integration import IntegrationService
from chase.services.organization import OrganizationService
from chase.services.receivables import ReceivablesService

# ---------------------------------------------------------------------------
# Infrastructure
# ---------------------------------------------------------------------------


def get_app_settings() -> Settings:
    return get_settings()


SettingsDep = Annotated[Settings, Depends(get_app_settings)]


async def get_redis(request: Request) -> Redis:
    """The connection pool created once in the app lifespan.

    Taken from ``app.state`` rather than constructed per request: a new pool per
    request exhausts file descriptors under load, and the JWKS cache would lose
    its point if every request opened its own connection.
    """
    redis: Redis = request.app.state.redis
    return redis


RedisDep = Annotated[Redis, Depends(get_redis)]


async def get_http_client(request: Request) -> httpx.AsyncClient:
    client: httpx.AsyncClient = request.app.state.http_client
    return client


HttpClientDep = Annotated[httpx.AsyncClient, Depends(get_http_client)]


async def get_session() -> AsyncIterator[AsyncSession]:
    async for session in async_session_scope():
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_rate_limiter(redis: RedisDep) -> RateLimiter:
    return RateLimiter(redis)


RateLimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]


def get_request_id(request: Request) -> str:
    request_id: str = request.state.request_id
    return request_id


RequestIdDep = Annotated[str, Depends(get_request_id)]


async def get_jwks_cache(settings: SettingsDep, redis: RedisDep, http: HttpClientDep) -> JwksCache:
    return JwksCache(
        redis=redis,
        jwks_url=settings.jwks_url,
        cache_seconds=settings.clerk_jwks_cache_seconds,
        client=http,
    )


JwksDep = Annotated[JwksCache, Depends(get_jwks_cache)]


# ---------------------------------------------------------------------------
# AuthN
# ---------------------------------------------------------------------------


def _bearer_token(request: Request) -> str:
    header = request.headers.get("Authorization")
    if not header:
        raise UnauthenticatedError
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise InvalidTokenError
    return token.strip()


async def get_identity_service(
    settings: SettingsDep, jwks: JwksDep, session: SessionDep
) -> IdentityService:
    return IdentityService(settings=settings, jwks=jwks, users=UserRepository(session))


IdentityServiceDep = Annotated[IdentityService, Depends(get_identity_service)]


async def get_clerk_claims(request: Request, identity: IdentityServiceDep) -> ClerkClaims:
    """AuthN. Verifies the JWT per API 1.2; raises 401 on anything it cannot."""
    return await identity.verify_token(_bearer_token(request))


ClaimsDep = Annotated[ClerkClaims, Depends(get_clerk_claims)]


async def get_current_user(
    claims: ClaimsDep,
    identity: IdentityServiceDep,
    session: SessionDep,
    request_id: RequestIdDep,
) -> User:
    """UserProjection. Loads or just-in-time creates the ``users`` row.

    Commits immediately, and that is not incidental. The projection is
    infrastructure, not part of whatever the handler is about to do: a
    ``GET`` endpoint never commits, so without this the just-in-time INSERT is
    rolled back when the session closes -- and the row is re-created, and rolled
    back, on every single request. The user would appear to exist during the
    request and never afterwards, ``last_seen_at`` would never move, and the
    Clerk webhook would keep finding no row to converge on.

    Committing mid-request is safe here specifically because the ``after_begin``
    listener in ``db.session`` re-applies the organization GUC to the next
    transaction. Without that listener this commit would silently unscope the
    rest of the request.
    """
    user = await identity.get_or_create_user(claims)
    await session.commit()

    # Bind the user GUC for the rest of the request. The `memberships_self_select`
    # policy reads it, and org resolution -- the very next dependency -- depends
    # on that policy to find the caller's membership at all.
    await set_user_scope_async(session, user.id)

    bind_request_context(request_id=request_id, user_id=str(user.id))
    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]


# ---------------------------------------------------------------------------
# Rate limiting (general, per user)
# ---------------------------------------------------------------------------


async def enforce_api_rate_limit(
    user: CurrentUserDep, limiter: RateLimiterDep, settings: SettingsDep
) -> None:
    """The blanket authenticated limit, keyed by the tightest identity we have.

    Deliberately after AuthN: keying on IP would punish everyone behind one NAT
    and would be trivially evaded by anyone who cared.
    """
    await limiter.enforce(f"api:user:{user.id}", Limit.per_minute(settings.rate_limit_api_per_min))


# ---------------------------------------------------------------------------
# OrgResolution
# ---------------------------------------------------------------------------


async def get_current_membership(user: CurrentUserDep, session: SessionDep) -> Membership:
    """OrgResolution.

    **V1 has no ``X-Organization-Id`` header.** With one organization per user,
    accepting a client-supplied org id would create an attack surface that buys
    nothing -- so the organization is read from the caller's single membership
    and there is no client-controlled value to tamper with (API 1.3).

    Binding the session to that organization here is what activates row-level
    security for the rest of the request. Every query after this point is
    filtered by the database itself, independently of whether the repository
    remembered its ``WHERE`` clause.
    """
    memberships = MembershipRepository(session)
    membership = await memberships.get_for_user_across_orgs(user.id)
    if membership is None:
        # 409, not 403: this is a state the client resolves by routing to
        # /onboarding, not a permission failure.
        raise OnboardingRequiredError

    await set_organization_scope_async(session, membership.organization_id)
    bind_request_context(organization_id=str(membership.organization_id))
    return membership


MembershipDep = Annotated[Membership, Depends(get_current_membership)]


async def get_actor(
    request: Request,
    user: CurrentUserDep,
    membership: MembershipDep,
    request_id: RequestIdDep,
) -> ActorContext:
    """The only thing a service learns about the caller."""
    return ActorContext(
        user_id=user.id,
        organization_id=membership.organization_id,
        role=membership.role,
        request_id=request_id,
        ip=request.client.host if request.client else None,
    )


ActorDep = Annotated[ActorContext, Depends(get_actor)]


async def get_actor_without_org(
    request: Request, user: CurrentUserDep, request_id: RequestIdDep
) -> ActorContext:
    """For the two endpoints that legitimately precede a membership.

    ``POST /organizations`` and ``POST /memberships/invitations/accept`` are the
    only routes that may run without one -- by definition, since they are how a
    user acquires one.
    """
    return ActorContext(
        user_id=user.id,
        organization_id=None,
        role=None,
        request_id=request_id,
        ip=request.client.host if request.client else None,
    )


ActorWithoutOrgDep = Annotated[ActorContext, Depends(get_actor_without_org)]


# ---------------------------------------------------------------------------
# AuthZ
# ---------------------------------------------------------------------------


def require_role(minimum: MemberRole) -> Callable[[ActorContext], Awaitable[ActorContext]]:
    """Route-level authorization (API 1.4).

    Returns a dependency rather than doing the check inline so that the
    requirement is visible in the route decorator and discoverable by the test
    that audits every route for one.
    """

    async def dependency(actor: ActorDep) -> ActorContext:
        if not actor.has_at_least(minimum):
            raise PermissionDeniedError
        return actor

    return dependency


RequireAdmin = Annotated[ActorContext, Depends(require_role(MemberRole.ADMIN))]
RequireOwner = Annotated[ActorContext, Depends(require_role(MemberRole.OWNER))]
RequireMember = Annotated[ActorContext, Depends(require_role(MemberRole.MEMBER))]


# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------


async def get_audit_service(session: SessionDep) -> AuditService:
    return AuditService(AuditLogRepository(session))


AuditServiceDep = Annotated[AuditService, Depends(get_audit_service)]


async def get_organization_service(
    session: SessionDep, audit: AuditServiceDep, settings: SettingsDep
) -> OrganizationService:
    return OrganizationService(
        session=session,
        organizations=OrganizationRepository(session),
        memberships=MembershipRepository(session),
        invitations=InvitationRepository(session),
        audit=audit,
        invitation_ttl_hours=settings.invitation_ttl_hours,
    )


OrganizationServiceDep = Annotated[OrganizationService, Depends(get_organization_service)]


async def get_integration_service(
    session: SessionDep, redis: RedisDep, audit: AuditServiceDep, settings: SettingsDep
) -> IntegrationService:
    return IntegrationService(
        session=session,
        redis=redis,
        connections=AccountingConnectionRepository(session),
        audit=audit,
        settings=settings,
    )


IntegrationServiceDep = Annotated[IntegrationService, Depends(get_integration_service)]


async def get_audit_repository(session: SessionDep) -> AuditLogRepository:
    return AuditLogRepository(session)


AuditRepositoryDep = Annotated[AuditLogRepository, Depends(get_audit_repository)]


def parse_uuid_or_404(value: str) -> uuid.UUID:
    """A malformed id is a 404, not a 422.

    The alternative distinguishes "that is not a UUID" from "that UUID is not
    yours", which is a small oracle and an unnecessary one.
    """
    from chase.core.errors import NotFoundError

    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise NotFoundError("That could not be found.") from exc


async def get_receivables(
    actor: ActorDep, session: SessionDep, settings: SettingsDep
) -> ReceivablesService:
    """Resolve "today" in the organization's timezone, once per request.

    Overdue-ness is a calendar question answered in the business's own timezone
    (DATA_MODEL 4.4). Resolving it here rather than per query means every figure
    in one response is evaluated against the same date -- a request that
    straddled midnight while computing per-row dates could report an invoice as
    both overdue and not.
    """
    from chase.repositories.organizations import OrganizationRepository

    organization = await OrganizationRepository(session).get(actor.require_organization_id)
    if organization is None:
        from chase.core.errors import NotFoundError

        raise NotFoundError("That organization could not be found.")

    return ReceivablesService(
        timezone_name=organization.timezone,
        currency=organization.currency,
        due_soon_days=settings.collection_due_soon_days,
    )


ReceivablesDep = Annotated[ReceivablesService, Depends(get_receivables)]
