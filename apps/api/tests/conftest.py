"""Test fixtures.

Two decisions worth stating, because they shape every test in this suite.

**Tests run against a real PostgreSQL 18.6 and a real Redis 8**, in a dedicated
``chase_test`` database created and migrated by these fixtures. Not SQLite, and
not mocks. Row-level security, partial unique indexes, CITEXT, native enums, and
the ``InsufficientPrivilege`` the append-only audit grant raises are the things
Phase 1 must prove work -- and not one of them exists in SQLite. A suite that
passed against a mock would be evidence of nothing.

**The API connects as ``chase_app``**, the non-owner role, exactly as production
does. Running tests as the table owner would make every RLS policy inert and
turn the isolation suite green for the wrong reason.

Clerk is the one thing that is faked, and only at the key material: an RSA
keypair is generated per session and its public half is planted in the JWKS cache
Redis key. The real ``IdentityService`` then verifies real signatures over real
tokens, so the negative cases exercise the code we ship rather than a stub.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

TEST_DB_NAME = "chase_test"
TEST_REDIS_DB = 15
TEST_ISSUER = "https://test-instance.clerk.local"
TEST_AUTHORIZED_PARTY = "http://localhost:3000"

_ADMIN_DSN = "postgresql+psycopg://chase:chase@localhost:5432/postgres"


def _configure_test_environment() -> None:
    """Point configuration at the test database before anything reads it.

    Must run at import time, before ``chase.config.get_settings`` is first called
    and caches a Settings instance built from the developer's ``.env``.
    """
    os.environ["APP_ENV"] = "test"
    os.environ["LOG_FORMAT"] = "console"
    os.environ["DATABASE_URL"] = (
        f"postgresql+asyncpg://chase_app:chase_app@localhost:5432/{TEST_DB_NAME}"
    )
    os.environ["DATABASE_URL_SYNC"] = (
        f"postgresql+psycopg://chase_app:chase_app@localhost:5432/{TEST_DB_NAME}"
    )
    os.environ["DATABASE_URL_MIGRATE"] = (
        f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"
    )
    os.environ["REDIS_URL"] = f"redis://localhost:6379/{TEST_REDIS_DB}"
    os.environ["CELERY_BROKER_URL"] = f"redis://localhost:6379/{TEST_REDIS_DB}"
    os.environ["CELERY_RESULT_BACKEND"] = f"redis://localhost:6379/{TEST_REDIS_DB}"
    os.environ["CLERK_ISSUER"] = TEST_ISSUER
    os.environ["CLERK_JWKS_URL"] = f"{TEST_ISSUER}/.well-known/jwks.json"
    os.environ["CLERK_AUTHORIZED_PARTIES"] = TEST_AUTHORIZED_PARTY
    os.environ["CLERK_WEBHOOK_SECRET"] = "whsec_" + "d" * 32
    os.environ["APP_SECRET"] = "dGVzdC1hcHAtc2VjcmV0LWZvci1jaGFzZS10ZXN0cy0wMDAwMDA="
    # base64 of the 32 ASCII bytes `chase-test-encryption-key-32byte`. A real
    # AES-256 key, so provider tokens are encrypted for real in the suite -- the
    # value is simply not a secret, which is the point.
    #
    # Set here rather than left to `.env`, because `.env` is gitignored: without
    # this line the suite silently borrows the developer's generated key and
    # passes, then fails on any machine that has never run `make bootstrap` --
    # every fresh clone, and CI. The failure surfaces far from its cause, as a
    # QuickBooks callback redirecting to `?status=failed` (`ENCRYPTION_KEY is not
    # set`, raised deep inside token storage) plus ~17 cascading failures.
    os.environ["ENCRYPTION_KEY"] = "Y2hhc2UtdGVzdC1lbmNyeXB0aW9uLWtleS0zMmJ5dGU="
    os.environ["EMAIL_PROVIDER"] = "console"
    # AI off, and the fake provider selected -- pinned here rather than left to
    # `.env` for the same reason as ENCRYPTION_KEY above. `.env` is gitignored,
    # so a suite that inherited the developer's AI settings would assert one
    # thing locally and another in CI, and the tests that check the disabled
    # path would pass or fail depending on whose machine ran them.
    #
    # No test may reach a real provider. The suite that needs a model uses
    # `FakeAIProvider` explicitly; nothing here can call out.
    os.environ["AI_ENABLED"] = "false"
    os.environ["AI_PROVIDER"] = "fake"
    os.environ["GEMINI_API_KEY"] = ""
    os.environ["AI_MIN_CONFIDENCE"] = "0.60"
    os.environ["AI_MONTHLY_TOKEN_BUDGET_PER_ORG"] = "2000000"
    os.environ["RATE_LIMIT_AI_PER_HOUR"] = "100000"
    # Effectively off. Rate limiting has its own tests; leaving production limits
    # on would make an unrelated test flake the moment the suite grows.
    os.environ["RATE_LIMIT_API_PER_MIN"] = "100000"
    os.environ["RATE_LIMIT_ORG_CREATE_PER_HOUR"] = "100000"
    os.environ["RATE_LIMIT_INVITE_PER_HOUR"] = "100000"


_configure_test_environment()


# ---------------------------------------------------------------------------
# Database lifecycle
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session", autouse=True)
def test_database() -> Iterator[None]:
    """Create ``chase_test``, migrate it, and drop it when the session ends."""
    from sqlalchemy import create_engine, text

    admin = create_engine(_ADMIN_DSN, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        # Locally the compose init script has already created this role. In CI
        # the database is a bare service container, so the suite creates it
        # itself rather than depending on a workflow step -- if this role is
        # missing, the migration's grants are skipped and every RLS assertion
        # passes for the wrong reason.
        connection.execute(
            text(
                "DO $$ BEGIN "
                "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chase_app') THEN "
                "CREATE ROLE chase_app WITH LOGIN PASSWORD 'chase_app' "
                "NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE; "
                "END IF; END $$"
            )
        )
        _terminate_and_drop(connection, TEST_DB_NAME)
        connection.execute(text(f'CREATE DATABASE "{TEST_DB_NAME}" OWNER chase'))
        connection.execute(text(f'GRANT CONNECT ON DATABASE "{TEST_DB_NAME}" TO chase_app'))

    _run_migrations()

    yield

    from chase.db.session import dispose_engines_sync

    dispose_engines_sync()
    with admin.connect() as connection:
        _terminate_and_drop(connection, TEST_DB_NAME)
    admin.dispose()


def _terminate_and_drop(connection: Any, name: str) -> None:
    from sqlalchemy import text

    # A leftover connection from an interrupted run blocks DROP DATABASE, which
    # would otherwise make the suite unrunnable until someone restarted Postgres.
    connection.execute(
        text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = :name AND pid <> pg_backend_pid()"
        ),
        {"name": name},
    )
    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))


def _run_migrations() -> None:
    """Build the schema with Alembic, never ``metadata.create_all``.

    ``create_all`` would produce tables without the RLS policies, the partial
    indexes, or the append-only grants -- all of which live in the migration. The
    suite would then be testing a schema that does not exist anywhere else.
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    api_root = Path(__file__).resolve().parents[1]
    config = Config(str(api_root / "alembic.ini"))
    config.set_main_option("script_location", str(api_root / "alembic"))
    command.upgrade(config, "head")


@pytest.fixture(autouse=True)
def clean_tables(test_database: None) -> Iterator[None]:
    """Truncate between tests, as the owner (RLS would hide other tenants' rows).

    ``TRUNCATE ... CASCADE`` rather than DELETE: it resets the tables in one
    statement and does not care about foreign-key ordering.
    """
    yield
    from sqlalchemy import create_engine, text

    engine = create_engine(
        f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}",
        isolation_level="AUTOCOMMIT",
    )
    with engine.connect() as connection:
        connection.execute(
            text(
                "TRUNCATE audit_logs, webhook_events, invitations, memberships, "
                "organizations, users CASCADE"
            )
        )
    engine.dispose()


@pytest.fixture(autouse=True)
async def dispose_async_engine() -> AsyncIterator[None]:
    """Drop the async engine's pool after every test.

    ``chase.db.session`` caches the engine in a module global, and pytest-asyncio
    gives each test function its own event loop. A pooled asyncpg connection
    created under test A's loop and reused under test B's fails deep inside the
    Proactor transport with ``'NoneType' object has no attribute 'send'`` -- an
    error that looks like a database problem and is not one. ``pool_pre_ping``
    masks it most of the time, which is worse than failing outright, because it
    turns this into an intermittent.
    """
    yield
    from chase.db.session import dispose_engines

    await dispose_engines()


@pytest.fixture(autouse=True)
async def clean_redis() -> AsyncIterator[None]:
    yield
    from chase.core.redis import create_redis

    client = create_redis(os.environ["REDIS_URL"])
    await client.flushdb()
    await client.aclose()


# ---------------------------------------------------------------------------
# Clerk key material
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def signing_key() -> Any:
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def key_id() -> str:
    return "test-key-1"


@pytest.fixture(scope="session")
def jwks_document(signing_key: Any, key_id: str) -> dict[str, Any]:
    """The JWKS Clerk would serve, built from the session's public key."""
    import json

    from jwt.algorithms import RSAAlgorithm

    jwk = json.loads(RSAAlgorithm.to_jwk(signing_key.public_key()))
    jwk.update({"kid": key_id, "use": "sig", "alg": "RS256"})
    return {"keys": [jwk]}


@pytest.fixture
async def planted_jwks(jwks_document: dict[str, Any]) -> AsyncIterator[None]:
    """Plant the key set in Redis so no test performs a real JWKS fetch.

    Tests that need the *absence* of a key set simply do not request this
    fixture -- which is how the "JWKS unavailable must fail closed" case is
    exercised against the real code path.
    """
    import json

    from chase.config import get_settings
    from chase.core.redis import create_redis

    settings = get_settings()
    client = create_redis(settings.redis_url)
    await client.set(f"jwks:{settings.jwks_url}", json.dumps(jwks_document))
    await client.aclose()
    yield


@pytest.fixture
def make_token(signing_key: Any, key_id: str) -> Any:
    """Mint a Clerk-shaped session JWT, with every field overridable.

    Overridability is the point: the negative cases (wrong issuer, wrong azp,
    expired, unknown kid, bad signature) are each one keyword argument away, so
    they test the real verifier rather than a parallel implementation.
    """
    import jwt

    def _make(
        *,
        subject: str = "user_test_1",
        issuer: str = TEST_ISSUER,
        azp: str | None = TEST_AUTHORIZED_PARTY,
        email: str | None = None,
        email_verified: bool = True,
        name: str = "Test User",
        expires_in: int = 3600,
        not_before_offset: int = -10,
        kid: str | None = None,
        key: Any = None,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        now = datetime.now(UTC)
        payload: dict[str, Any] = {
            "sub": subject,
            "iss": issuer,
            "iat": int(now.timestamp()),
            "nbf": int((now + timedelta(seconds=not_before_offset)).timestamp()),
            "exp": int((now + timedelta(seconds=expires_in)).timestamp()),
            "sid": "sess_test",
        }
        if azp is not None:
            payload["azp"] = azp
        if email is not None:
            payload["email"] = email
            payload["email_verified"] = email_verified
        if name:
            payload["name"] = name
        if extra_claims:
            payload.update(extra_claims)

        return jwt.encode(
            payload,
            key if key is not None else signing_key,
            algorithm="RS256",
            headers={"kid": kid or key_id},
        )

    return _make


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------


@pytest.fixture
async def app(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real app, with the pools the lifespan would have created.

    The lifespan is not run: ASGITransport does not execute it, and constructing
    the two clients here keeps the fixture explicit about what the app depends
    on. Celery's ``.delay`` is replaced with a recorder -- there is no broker in
    the suite, and what matters is *that* a task was enqueued with the right
    arguments, which the webhook and invitation tests then assert.
    """
    import httpx

    from chase.config import get_settings
    from chase.core.redis import create_redis
    from chase.main import create_app

    get_settings.cache_clear()
    settings = get_settings()

    enqueued: list[tuple[str, dict[str, Any]]] = []

    def _record(name: str) -> Any:
        def _delay(**kwargs: Any) -> None:
            enqueued.append((name, kwargs))

        return _delay

    from chase.workers import tasks as task_module

    monkeypatch.setattr(
        task_module.send_invitation_email, "delay", _record("send_invitation_email")
    )
    monkeypatch.setattr(task_module.process_clerk_event, "delay", _record("process_clerk_event"))

    # Phase 2 tasks. Without these the real `.delay` reaches the live Redis
    # broker -- which SUCCEEDS silently in this environment, so the test sees no
    # error and simply records nothing. A missing recorder here looks exactly
    # like a handler that never enqueued.
    from chase.workers import sync_tasks

    monkeypatch.setattr(
        sync_tasks.process_quickbooks_event, "delay", _record("process_quickbooks_event")
    )
    monkeypatch.setattr(sync_tasks.run_accounting_sync, "delay", _record("run_accounting_sync"))

    application = create_app(settings)
    application.state.redis = create_redis(settings.redis_url)
    application.state.http_client = httpx.AsyncClient(timeout=5.0)
    application.state.enqueued = enqueued

    yield application

    await application.state.http_client.aclose()
    await application.state.redis.aclose()


@pytest.fixture
async def client(app: Any) -> AsyncIterator[Any]:
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


@pytest.fixture
def enqueued(app: Any) -> list[tuple[str, dict[str, Any]]]:
    tasks: list[tuple[str, dict[str, Any]]] = app.state.enqueued
    return tasks


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def owner_context(client: Any, make_token: Any, planted_jwks: None) -> dict[str, Any]:
    """A signed-in user who owns an organization -- the common starting point."""
    token = make_token(subject="user_owner", email="owner@example.com")
    response = await client.post(
        "/api/v1/organizations",
        json={"name": "Owner Org", "timezone": "UTC", "currency": "USD"},
        headers=auth(token),
    )
    assert response.status_code == 201, response.text
    return {"token": token, "organization": response.json()}


@pytest.fixture
def owner_id() -> uuid.UUID:
    return uuid.uuid4()


# ---------------------------------------------------------------------------
# Invitation helpers
# ---------------------------------------------------------------------------

#: hash -> plaintext, populated by the spy below. Test-only.
TOKENS_BY_HASH: dict[str, str] = {}


@pytest.fixture(autouse=True)
def capture_invitation_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the plaintext tokens the service mints, for test use only.

    The application never exposes them: not in a response, not in a log line,
    not in a column. The suite therefore has to observe them at the point of
    creation -- which is itself a small proof that this is the *only* point at
    which they exist.
    """
    from chase.core import crypto
    from chase.services import organization as organization_service

    real = crypto.new_invitation_token

    def _spy() -> Any:
        token = real()
        TOKENS_BY_HASH[token.hash] = token.plaintext
        return token

    monkeypatch.setattr(organization_service, "new_invitation_token", _spy)


def token_hash_of(invitation_id: str) -> str:
    """Read an invitation's stored hash as the owner role (bypasses RLS)."""
    from sqlalchemy import create_engine, text

    engine = create_engine(f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}")
    with engine.connect() as connection:
        value = connection.execute(
            text("SELECT token_hash FROM invitations WHERE id = :iid"),
            {"iid": invitation_id},
        ).scalar_one()
    engine.dispose()
    return str(value)


def plaintext_for(invitation_id: str) -> str:
    return TOKENS_BY_HASH[token_hash_of(invitation_id)]


async def invite(
    client: Any, owner_token: str, *, email: str, role: str = "MEMBER"
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/memberships/invitations",
        json={"email": email, "role": role},
        headers=auth(owner_token),
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def join_as(
    client: Any, owner_token: str, make_token: Any, *, email: str, subject: str, role: str
) -> str:
    """Invite, accept, and return the new member's bearer token."""
    invitation = await invite(client, owner_token, email=email, role=role)
    member_token = make_token(subject=subject, email=email, email_verified=True)
    accepted = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": plaintext_for(invitation["id"])},
        headers=auth(member_token),
    )
    assert accepted.status_code == 201, accepted.text
    return str(member_token)


def owner_engine() -> Any:
    """A direct connection as the table owner, for assertions RLS would hide."""
    from sqlalchemy import create_engine

    return create_engine(f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}")


# ---------------------------------------------------------------------------
# Shared fixtures re-exported for every module
# ---------------------------------------------------------------------------
#
# `sync_env` and `stub_provider` were defined alongside the suites that first
# needed them. Several suites need them now, and importing a fixture by name
# into a test module shadows it with the parameter of the same name -- which is
# what `F811` reports. Re-exporting here lets pytest resolve them by name, so no
# test module has to import anything.

from tests.test_integrations import stub_provider  # noqa: E402,F401
from tests.test_sync import sync_env  # noqa: E402,F401
