"""Two session factories over one set of models (ARCHITECTURE 3.3).

FastAPI handlers use **async** SQLAlchemy over asyncpg. Celery workers use
**sync** SQLAlchemy over psycopg. Same declarative models, same repositories --
only the session factory differs. Running async SQLAlchemy inside Celery prefork
workers is a known source of event-loop corruption, and we do not do it.

Both factories connect as ``chase_app``, the role that is *subject* to row-level
security. Alembic connects as the owner (``DATABASE_URL_MIGRATE``) and therefore
bypasses it. If the API ever connected as the owner, every RLS policy in the
schema would be silently inert.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from chase.config import get_settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from sqlalchemy import Connection
    from sqlalchemy.engine import Engine
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlalchemy.orm import SessionTransaction

# The keys under which a session records what it is scoped to.
ORG_SCOPE_KEY = "chase_organization_id"
USER_SCOPE_KEY = "chase_user_id"

# The GUCs the RLS policies read. Namespaced so they cannot collide with a
# PostgreSQL setting or with another application sharing the database.
ORG_GUC = "chase.organization_id"
USER_GUC = "chase.user_id"

_SET_ORG_GUC = text(f"SELECT set_config('{ORG_GUC}', :value, true)")
_SET_USER_GUC = text(f"SELECT set_config('{USER_GUC}', :value, true)")

_async_engine: AsyncEngine | None = None
_sync_engine: Engine | None = None
_async_session_factory: async_sessionmaker[AsyncSession] | None = None
_sync_session_factory: sessionmaker[Session] | None = None


# ---------------------------------------------------------------------------
# The GUC, re-applied on every transaction
# ---------------------------------------------------------------------------


@event.listens_for(Session, "after_begin")
def _apply_organization_scope(
    session: Session, _transaction: SessionTransaction, connection: Connection
) -> None:
    """Set ``chase.organization_id`` at the start of every transaction.

    Two details here are load-bearing.

    ``set_config(..., is_local => true)`` scopes the setting to the transaction.
    A session-level GUC would survive the connection's return to the pool and be
    inherited by the *next* request -- which, on a pool shared across tenants, is
    a cross-tenant data leak wearing a performance optimisation's clothes.

    Because it is transaction-local, it must be re-applied after every commit,
    and a service that commits mid-request would otherwise continue against an
    unset GUC and see zero rows. Hooking ``after_begin`` rather than setting it
    once means correctness does not depend on anyone remembering that.

    This listener is registered on the sync ``Session`` class, which is also the
    session ``AsyncSession`` drives underneath, so it covers both factories.
    """
    organization_id = session.info.get(ORG_SCOPE_KEY)
    if organization_id is not None:
        connection.execute(_SET_ORG_GUC, {"value": str(organization_id)})

    user_id = session.info.get(USER_SCOPE_KEY)
    if user_id is not None:
        connection.execute(_SET_USER_GUC, {"value": str(user_id)})


def _bind_scope(session: Session | AsyncSession, key: str, value: uuid.UUID) -> bool:
    """Record the scope; report whether an open transaction still needs it.

    ``after_begin`` covers every transaction opened *after* this point. It cannot
    cover one that is already open -- a read during authentication will have
    started one -- so that case is applied explicitly by the callers below.
    """
    session.info[key] = value
    sync_session = session.sync_session if isinstance(session, AsyncSession) else session
    return sync_session.in_transaction()


def set_organization_scope(session: Session, organization_id: uuid.UUID) -> None:
    """Bind a **sync** session to one organization (workers, seed, migrations)."""
    if _bind_scope(session, ORG_SCOPE_KEY, organization_id):
        session.execute(_SET_ORG_GUC, {"value": str(organization_id)})


async def set_organization_scope_async(session: AsyncSession, organization_id: uuid.UUID) -> None:
    """Bind an **async** session to one organization.

    Separate from the sync version rather than one polymorphic function, because
    reaching through ``AsyncSession.sync_session`` to execute SQL from async code
    raises ``MissingGreenlet``: the sync session's IO is only legal inside the
    greenlet that ``AsyncSession`` sets up around its own awaited calls. The two
    engines need two spellings, and pretending otherwise fails at runtime rather
    than at type-check time.

    Called once per request, by ``get_current_org``, from the membership row we
    just read -- never from anything the client supplied. There is no
    ``X-Organization-Id`` header in this API (API 1.3), so no client-controlled
    value can reach it.
    """
    if _bind_scope(session, ORG_SCOPE_KEY, organization_id):
        await session.execute(_SET_ORG_GUC, {"value": str(organization_id)})


async def set_user_scope_async(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Bind an async session to the authenticated user.

    Read by the ``memberships_self_select`` policy, which is what lets org
    resolution read the caller's own membership before any organization scope
    exists. Set from the verified JWT ``sub``, never from client input.
    """
    if _bind_scope(session, USER_SCOPE_KEY, user_id):
        await session.execute(_SET_USER_GUC, {"value": str(user_id)})


def set_user_scope(session: Session, user_id: uuid.UUID) -> None:
    """The sync twin, for workers and the seed script."""
    if _bind_scope(session, USER_SCOPE_KEY, user_id):
        session.execute(_SET_USER_GUC, {"value": str(user_id)})


def clear_organization_scope(session: Session | AsyncSession) -> None:
    session.info.pop(ORG_SCOPE_KEY, None)
    session.info.pop(USER_SCOPE_KEY, None)


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------


def _engine_kwargs() -> dict[str, Any]:
    settings = get_settings()
    return {
        "echo": False,
        "pool_pre_ping": True,
        "pool_size": 5 if settings.is_local else 10,
        "max_overflow": 10,
        "pool_recycle": 1800,
    }


def get_async_engine() -> AsyncEngine:
    global _async_engine
    if _async_engine is None:
        _async_engine = create_async_engine(get_settings().database_url, **_engine_kwargs())
    return _async_engine


def get_sync_engine() -> Engine:
    global _sync_engine
    if _sync_engine is None:
        from sqlalchemy import create_engine

        _sync_engine = create_engine(get_settings().database_url_sync, **_engine_kwargs())
    return _sync_engine


def get_async_session_factory() -> async_sessionmaker[AsyncSession]:
    global _async_session_factory
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            bind=get_async_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _async_session_factory


def get_sync_session_factory() -> sessionmaker[Session]:
    global _sync_session_factory
    if _sync_session_factory is None:
        _sync_session_factory = sessionmaker(
            bind=get_sync_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _sync_session_factory


def dispose_engines_sync() -> None:
    """Drop the sync engine and its pool.

    Separate from ``dispose_engines`` because a test teardown that has to DROP
    DATABASE cannot await, and a lingering pooled connection blocks the drop.
    """
    global _sync_engine, _sync_session_factory
    if _sync_engine is not None:
        _sync_engine.dispose()
        _sync_engine = None
        _sync_session_factory = None


async def dispose_engines() -> None:
    """Called from the app lifespan on shutdown."""
    global _async_engine, _sync_engine, _async_session_factory, _sync_session_factory
    if _async_engine is not None:
        await _async_engine.dispose()
        _async_engine = None
        _async_session_factory = None
    if _sync_engine is not None:
        _sync_engine.dispose()
        _sync_engine = None
        _sync_session_factory = None


# ---------------------------------------------------------------------------
# Scoped context managers
# ---------------------------------------------------------------------------


async def async_session_scope() -> AsyncIterator[AsyncSession]:
    """Request-scoped async session. Rolls back on any exception.

    A bare async generator rather than an ``@asynccontextmanager``, because this
    is consumed by FastAPI's ``Depends``, which wants the generator itself.
    ``async_session_context`` wraps it for use outside a request.
    """
    factory = get_async_session_factory()
    session = factory()
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


async_session_context = asynccontextmanager(async_session_scope)


@contextmanager
def sync_session_scope(organization_id: uuid.UUID | None = None) -> Iterator[Session]:
    """Worker-scoped sync session, optionally bound to an organization.

    Tasks that act on behalf of an organization must pass ``organization_id`` --
    otherwise RLS sees an unset GUC and every org-owned query returns nothing,
    which in a worker fails silently as "no work to do" rather than loudly.
    """
    factory = get_sync_session_factory()
    session = factory()
    if organization_id is not None:
        set_organization_scope(session, organization_id)
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
