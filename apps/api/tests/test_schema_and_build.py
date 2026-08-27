"""Schema scope, migrations, lint rules, route auth, and client determinism.

These are the Phase 1 exit criteria that are about the *build* rather than about
behaviour. Each one guards a rule that is otherwise enforced only by memory.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from chase.main import PUBLIC_ROUTE_PATHS
from chase.models import EXPECTED_TABLES, PHASE_1_TABLES, PHASE_2_TABLES
from tests.conftest import TEST_DB_NAME, owner_engine
from tests.routes import AUTHN_DEPENDENCIES, iter_routes

API_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = API_ROOT.parents[1]


# ---------------------------------------------------------------------------
# Incremental migration rule (plan C1)
# ---------------------------------------------------------------------------


def test_the_database_contains_exactly_the_expected_tables() -> None:
    """**Exit criterion.** Nothing borrowed from a later phase.

    Phase 1 created six tables; Phase 2 adds five. `subscriptions`,
    `email_connections`, `conversations`, `messages`, `ai_recommendations`,
    `collection_actions`, `payment_promises`, `disputes`, and `notifications`
    still do not exist -- they arrive with the phases that use them, because
    creating them early produces columns nobody writes and a schema nobody can
    reason about.

    This assertion fails on anything EXTRA as well as anything missing, which is
    what enforces the incremental-migration rule (plan C1) rather than merely
    stating it.
    """
    engine = owner_engine()
    with engine.connect() as connection:
        tables = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
        }
    engine.dispose()

    # Alembic's bookkeeping table is not part of the data model.
    tables.discard("alembic_version")

    assert tables == set(EXPECTED_TABLES), (
        f"unexpected tables: {sorted(tables - set(EXPECTED_TABLES))}; "
        f"missing tables: {sorted(set(EXPECTED_TABLES) - tables)}"
    )
    assert PHASE_1_TABLES < EXPECTED_TABLES and PHASE_2_TABLES < EXPECTED_TABLES


def test_the_v1_auto_send_check_constraint_exists() -> None:
    """Invariant I3's database half. Removing it must be a deliberate migration."""
    engine = owner_engine()
    with engine.connect() as connection:
        definition = connection.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_organizations_approval_mode_manual_in_v1'"
            )
        ).scalar_one()
    engine.dispose()

    assert "MANUAL" in definition


def test_auto_send_cannot_be_enabled_even_by_direct_sql() -> None:
    """Two independent mechanisms; this is the one an env var cannot defeat.

    Run as the table OWNER, deliberately: this must hold for the most privileged
    role there is, not merely for the application. A CHECK constraint is not an
    access control -- it binds everyone.
    """
    from sqlalchemy.exc import IntegrityError

    engine = owner_engine()
    with engine.begin() as connection:
        # An UPDATE that matches no rows violates nothing, so the row has to
        # exist for this assertion to mean anything.
        connection.execute(
            text(
                "INSERT INTO organizations (id, name, timezone, currency, default_tone, "
                "approval_mode, min_days_between_reminders) VALUES "
                "(gen_random_uuid(), 'Auto Send Co', 'UTC', 'USD', 'PROFESSIONAL', "
                "'MANUAL', 5)"
            )
        )

    with engine.begin() as connection:
        affected = connection.execute(text("SELECT count(*) FROM organizations")).scalar_one()
        assert affected == 1

    with engine.begin() as connection, pytest.raises(IntegrityError):
        connection.execute(text("UPDATE organizations SET approval_mode = 'AUTO'"))

    # And the same constraint blocks an INSERT that starts out as AUTO.
    with engine.begin() as connection, pytest.raises(IntegrityError):
        connection.execute(
            text(
                "INSERT INTO organizations (id, name, timezone, currency, default_tone, "
                "approval_mode, min_days_between_reminders) VALUES "
                "(gen_random_uuid(), 'Sneaky Co', 'UTC', 'USD', 'PROFESSIONAL', "
                "'AUTO', 5)"
            )
        )
    engine.dispose()


def test_feature_auto_send_true_is_refused_at_boot() -> None:
    """The configuration half of the same invariant."""
    from pydantic import ValidationError

    from chase.config import Settings

    with pytest.raises(ValidationError):
        Settings(feature_auto_send=True)


def run_alembic(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=API_ROOT,
        capture_output=True,
        text=True,
        env=_alembic_env(),
        check=False,
    )


def _alembic_env() -> dict[str, str]:
    import os

    env = dict(os.environ)
    env["DATABASE_URL_MIGRATE"] = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"
    return env


def test_alembic_check_reports_no_drift() -> None:
    """**Exit criterion.** Models and migrations agree."""
    result = run_alembic("check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No new upgrade operations detected" in (result.stdout + result.stderr)


def test_upgrade_downgrade_upgrade_round_trips() -> None:
    """**Exit criterion.** ``head -> base -> head`` against a populated database.

    A downgrade that only works on an empty schema is a downgrade nobody can use
    in the situation where they need one.
    """
    engine = owner_engine()
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO organizations (id, name, timezone, currency, default_tone, "
                "approval_mode, min_days_between_reminders) VALUES "
                "(gen_random_uuid(), 'Downgrade Co', 'UTC', 'USD', 'PROFESSIONAL', "
                "'MANUAL', 5)"
            )
        )
    engine.dispose()

    down = run_alembic("downgrade", "base")
    assert down.returncode == 0, down.stdout + down.stderr

    up = run_alembic("upgrade", "head")
    assert up.returncode == 0, up.stdout + up.stderr

    # And the schema is whole again, policies included.
    engine = owner_engine()
    with engine.connect() as connection:
        policies = connection.execute(
            text("SELECT count(*) FROM pg_policies WHERE schemaname = 'public'")
        ).scalar_one()
    engine.dispose()
    assert policies >= 4, "RLS policies must be recreated by the upgrade"


# ---------------------------------------------------------------------------
# The org-scope lint rule
# ---------------------------------------------------------------------------


LINTER = REPO_ROOT / "tools" / "lint_org_scope.py"
MODELS_DIR = API_ROOT / "src" / "chase" / "models"
FIXTURE = REPO_ROOT / "tools" / "fixtures" / "unscoped_query.py"


def run_linter(*targets: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LINTER), "--models", str(MODELS_DIR), *targets],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_org_scope_lint_rule_passes_on_the_real_repositories() -> None:
    result = run_linter(str(API_ROOT / "src" / "chase" / "repositories"))
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_org_scope_lint_rule_fails_on_the_deliberate_fixture() -> None:
    """**Exit criterion.**

    A lint rule nobody has watched fail is a lint rule nobody knows still works,
    and its failure mode is silent in the direction that matters: it passes.
    """
    assert FIXTURE.exists(), "the deliberately-failing fixture must exist"

    result = run_linter(str(FIXTURE))
    assert result.returncode == 1, result.stdout + result.stderr

    output = result.stdout + result.stderr
    assert "without a Membership.organization_id filter" in output
    assert "first parameter must be 'organization_id'" in output


def test_the_linter_refuses_to_pass_vacuously() -> None:
    """If model discovery finds nothing, the tool must fail, not report success."""
    result = subprocess.run(
        [sys.executable, str(LINTER), "--models", str(REPO_ROOT / "tools"), str(FIXTURE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "refusing to pass vacuously" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# Route authorization audit
# ---------------------------------------------------------------------------


def test_every_route_declares_authentication_or_is_explicitly_public(app: Any) -> None:
    """A new endpoint without an auth dependency fails here (SECURITY 5).

    ``PUBLIC_ROUTE_PATHS`` is the allowlist, so making a route public is a
    visible, reviewable edit rather than an omission nobody notices.
    """
    unprotected = [
        route.label
        for route in iter_routes(app)
        if route.path not in PUBLIC_ROUTE_PATHS
        and not (route.dependency_names & AUTHN_DEPENDENCIES)
    ]

    assert not unprotected, (
        "routes with neither an auth dependency nor an entry in "
        f"PUBLIC_ROUTE_PATHS: {sorted(unprotected)}"
    )


def test_the_public_allowlist_has_no_stale_entries(app: Any) -> None:
    paths = {route.path for route in iter_routes(app)}
    # The docs endpoints exist only when APP_ENV is local, so they are exempt
    # from this check rather than being asserted present.
    documentation = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}
    stale = (PUBLIC_ROUTE_PATHS - documentation) - paths
    assert not stale, f"PUBLIC_ROUTE_PATHS names routes that do not exist: {sorted(stale)}"


def test_no_route_accepts_a_client_supplied_organization_id(app: Any) -> None:
    """There is no client-supplied org identifier anywhere in the API (API 2).

    A path parameter named for an organization would reintroduce the entire
    class of authorization bug this design removes structurally.
    """
    offenders = [
        route.label
        for route in iter_routes(app)
        if "{organization_id}" in route.path or "{org_id}" in route.path
    ]
    assert not offenders, offenders


# ---------------------------------------------------------------------------
# Generated client determinism
# ---------------------------------------------------------------------------


def test_openapi_dump_is_byte_identical_across_runs(tmp_path: Path) -> None:
    """**Exit criterion.** ``make gen-client`` twice must produce no diff.

    That is what makes "hand-editing the generated client is a lint failure"
    enforceable by ``git diff --exit-code`` rather than by asking people nicely.
    """
    from chase.scripts.dump_openapi import main

    first = tmp_path / "one.json"
    second = tmp_path / "two.json"

    assert main(["dump_openapi", str(first)]) == 0
    assert main(["dump_openapi", str(second)]) == 0

    assert first.read_bytes() == second.read_bytes()
    assert first.read_text(encoding="utf-8").endswith("\n")


def test_the_openapi_schema_is_3_1(app: Any) -> None:
    assert app.openapi()["openapi"].startswith("3.1")


def test_every_documented_route_declares_the_error_envelope(app: Any) -> None:
    """Clients switch on ``error.code``; a route that omits it is undocumented.

    Health and readiness are exempt: they are consumed by an orchestrator that
    reads status codes, not by a client that switches on error codes.
    """
    spec = app.openapi()
    exempt = {"/health", "/ready"}

    missing = [
        f"{method.upper()} {path}"
        for path, operations in spec["paths"].items()
        if path not in exempt
        for method, operation in operations.items()
        if method in ("get", "post", "patch", "delete")
        and not any(code.startswith(("4", "5")) for code in operation.get("responses", {}))
    ]
    assert not missing, f"routes documenting no error response: {missing}"
