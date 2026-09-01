"""Durable usage accounting, and independently versioned prompts.

Both fixes come from the same live verification run.

**Usage.** A Gemini recommendation call consumed 1,822 tokens; the surrounding
recommendation transaction then failed on an unrelated error and rolled back,
taking the usage row with it. The quota was spent and the ledger said nothing
had happened -- which is the one situation a budget ceiling exists for. Metering
now commits in its own transaction, so the record outlives the decision.

**Prompts.** A single ``AI_PROMPT_VERSION`` governed two unrelated prompts.
Bumping the recommendation prompt to v2 silently redirected the message
generator to a ``message.v2.md`` that does not exist, and drafting failed at run
time. They version independently now.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from chase.config import Settings
from chase.db.session import sync_session_scope
from chase.providers.ai.base import AIRequest, AIUnavailableError
from chase.providers.ai.fake import FakeAIProvider, Misbehaviour
from chase.providers.ai.metered import MeteredAIProvider
from chase.services.ai.budget import BudgetGuard
from chase.services.ai.messages import load_prompt
from chase.services.ai.usage import UsageMeter, billing_period
from tests.conftest import TEST_DB_NAME

OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"


# ---------------------------------------------------------------------------
# Independent prompt versions
# ---------------------------------------------------------------------------


def test_recommendation_v2_and_message_v1_coexist() -> None:
    """The exact combination that failed at run time before the split."""
    recommendation = load_prompt("recommendation", "v2")
    message = load_prompt("message", "v1")

    assert "needs_human_approval" in recommendation
    assert "payment reminder" in message.lower()


def test_the_two_versions_are_configured_separately() -> None:
    settings = Settings(ai_recommendation_prompt_version="v2", ai_message_prompt_version="v1")
    assert settings.ai_recommendation_prompt_version == "v2"
    assert settings.ai_message_prompt_version == "v1"
    assert not hasattr(settings, "ai_prompt_version"), (
        "the shared setting must be gone -- keeping it invites the same coupling"
    )


def test_moving_the_recommendation_version_does_not_move_the_message_version() -> None:
    """The regression, stated directly.

    A recommendation bump must not redirect the message generator, because the
    message prompt is versioned on its own schedule and its v2 may never exist.
    """
    settings = Settings(ai_recommendation_prompt_version="v9", ai_message_prompt_version="v1")
    assert settings.ai_message_prompt_version == "v1"
    # Still loadable: the message generator is unaffected by the other bump.
    assert load_prompt("message", settings.ai_message_prompt_version)


def test_no_message_v2_exists() -> None:
    """It was never authored, and inventing one to satisfy a shared setting
    would have shipped an unreviewed prompt to a customer-facing draft."""
    with pytest.raises(FileNotFoundError):
        load_prompt("message", "v2")


def test_prompt_provenance_is_reproducible() -> None:
    """Every version a recommendation can record must still be loadable."""
    for version in ("v1", "v2"):
        assert load_prompt("recommendation", version)
    assert load_prompt("message", "v1")


def test_the_service_wires_each_generator_to_its_own_version() -> None:
    from chase.services.ai.guard import ContentGuard
    from chase.services.ai.messages import MessageGenerator

    generator = MessageGenerator(None, guard=ContentGuard(), prompt_version="v1", max_tokens=1024)
    assert generator._prompt_version == "v1"


# ---------------------------------------------------------------------------
# Durable usage accounting
# ---------------------------------------------------------------------------


class UsageLedger:
    """An organization plus direct reads of its usage rows."""

    def __init__(self) -> None:
        self._engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
        self.organization_id = uuid.uuid4()
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO organizations (id, name, timezone, currency,"
                    " default_tone, approval_mode, min_days_between_reminders)"
                    " VALUES (:oid, 'Usage Co', 'UTC', 'USD', 'PROFESSIONAL', 'MANUAL', 7)"
                ),
                {"oid": str(self.organization_id)},
            )

    def rows(self) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    text("SELECT * FROM ai_usage_events WHERE organization_id = :oid"),
                    {"oid": str(self.organization_id)},
                ).mappings()
            ]

    def dispose(self) -> None:
        self._engine.dispose()


@pytest.fixture
def usage_ledger() -> Any:
    fixture = UsageLedger()
    try:
        yield fixture
    finally:
        fixture.dispose()


def request_for(organization_id: uuid.UUID) -> AIRequest:
    return AIRequest(
        organization_id=organization_id,
        prompt_version="v2",
        system_prompt="system",
        facts={"invoice": {"balance": "1500.00"}},
        allowed_actions=["NO_ACTION", "SEND_PROFESSIONAL_REMINDER"],
        max_tokens=1024,
    )


def metered(provider: FakeAIProvider) -> MeteredAIProvider:
    return MeteredAIProvider(provider, UsageMeter(sync_session_scope))


def test_a_successful_call_is_recorded(usage_ledger: UsageLedger) -> None:
    provider = metered(FakeAIProvider())
    asyncio.run(provider.recommend(request_for(usage_ledger.organization_id)))

    rows = usage_ledger.rows()
    assert len(rows) == 1
    assert rows[0]["succeeded"] is True
    assert rows[0]["operation"] == "recommendation"
    assert rows[0]["provider"] == "fake"
    assert rows[0]["prompt_version"] == "v2"
    assert rows[0]["input_tokens"] > 0
    assert rows[0]["billing_period"] == billing_period()


def test_usage_survives_a_rolled_back_surrounding_transaction(
    usage_ledger: UsageLedger,
) -> None:
    """**The regression this whole change exists for.**

    A provider call inside a transaction that later rolls back must still be on
    the ledger: the quota was spent regardless of what the database did next.
    """
    provider = metered(FakeAIProvider())

    with sync_session_scope(usage_ledger.organization_id) as session:
        asyncio.run(provider.recommend(request_for(usage_ledger.organization_id)))
        # Whatever the caller was doing fails after the call was made.
        session.rollback()

    rows = usage_ledger.rows()
    assert len(rows) == 1, "the spend must outlive the transaction that failed"
    assert rows[0]["succeeded"] is True


def test_usage_survives_an_exception_after_the_call(usage_ledger: UsageLedger) -> None:
    """The live failure mode exactly: call succeeds, then the caller raises."""
    provider = metered(FakeAIProvider())

    with pytest.raises(RuntimeError), sync_session_scope(usage_ledger.organization_id):
        asyncio.run(provider.recommend(request_for(usage_ledger.organization_id)))
        raise RuntimeError("something after the call failed, as it did on 2026-09-01")

    assert len(usage_ledger.rows()) == 1


@pytest.mark.parametrize(
    ("misbehaviour", "expected"),
    [
        (Misbehaviour.UNAVAILABLE, "AIUnavailableError"),
        (Misbehaviour.RATE_LIMITED, "AIRateLimitedError"),
    ],
)
def test_a_failed_call_is_recorded_with_its_error_class(
    usage_ledger: UsageLedger, misbehaviour: Misbehaviour, expected: str
) -> None:
    """A timeout or 429 reached the provider and consumed quota there."""
    provider = metered(FakeAIProvider(misbehaviour=misbehaviour))

    with pytest.raises(Exception):  # noqa: B017 -- the class is asserted below
        asyncio.run(provider.recommend(request_for(usage_ledger.organization_id)))

    rows = usage_ledger.rows()
    assert len(rows) == 1
    assert rows[0]["succeeded"] is False
    assert rows[0]["error_type"] == expected
    # No usage metadata came back, so zero is the honest number.
    assert rows[0]["input_tokens"] == 0
    assert rows[0]["output_tokens"] == 0


def test_a_failure_still_propagates_to_the_caller(usage_ledger: UsageLedger) -> None:
    """Metering records the attempt; it must not swallow it."""
    provider = metered(FakeAIProvider(misbehaviour=Misbehaviour.UNAVAILABLE))
    with pytest.raises(AIUnavailableError):
        asyncio.run(provider.recommend(request_for(usage_ledger.organization_id)))


def test_each_call_is_counted_exactly_once(usage_ledger: UsageLedger) -> None:
    provider = metered(FakeAIProvider())
    organization_id = usage_ledger.organization_id

    asyncio.run(provider.recommend(request_for(organization_id)))
    asyncio.run(provider.draft_message(request_for(organization_id)))
    asyncio.run(provider.recommend(request_for(organization_id)))

    rows = usage_ledger.rows()
    assert len(rows) == 3, "one row per call -- no more, no less"
    assert sorted(r["operation"] for r in rows) == ["message", "recommendation", "recommendation"]


def test_the_budget_gate_reads_the_durable_rows(usage_ledger: UsageLedger) -> None:
    """The gate and the meter must agree, across transaction boundaries."""
    provider = metered(FakeAIProvider())
    organization_id = usage_ledger.organization_id

    asyncio.run(provider.recommend(request_for(organization_id)))
    recorded = sum(r["input_tokens"] + r["output_tokens"] for r in usage_ledger.rows())

    with sync_session_scope(organization_id) as session:
        verdict = BudgetGuard(
            session, monthly_token_budget=2_000_000, hourly_request_limit=60
        ).check(organization_id)

    assert verdict.tokens_used == recorded
    assert verdict.requests_this_hour == 1
    assert verdict.allowed is True


def test_the_budget_counts_a_call_once_not_twice(usage_ledger: UsageLedger) -> None:
    provider = metered(FakeAIProvider())
    organization_id = usage_ledger.organization_id

    asyncio.run(provider.recommend(request_for(organization_id)))
    with sync_session_scope(organization_id) as session:
        first = BudgetGuard(session, monthly_token_budget=2_000_000, hourly_request_limit=60).check(
            organization_id
        )

    asyncio.run(provider.recommend(request_for(organization_id)))
    with sync_session_scope(organization_id) as session:
        second = BudgetGuard(
            session, monthly_token_budget=2_000_000, hourly_request_limit=60
        ).check(organization_id)

    assert second.requests_this_hour == first.requests_this_hour + 1
    assert second.tokens_used == first.tokens_used * 2


def test_metering_failure_does_not_break_the_call(usage_ledger: UsageLedger) -> None:
    """Losing the record is bad; losing the decision too would be worse."""

    @contextmanager
    def broken_scope(_organization_id: uuid.UUID) -> Iterator[Any]:
        raise RuntimeError("database unavailable")
        yield  # pragma: no cover

    provider = MeteredAIProvider(FakeAIProvider(), UsageMeter(broken_scope))
    response = asyncio.run(provider.recommend(request_for(usage_ledger.organization_id)))

    assert response.raw_text, "the answer is still returned"
    assert usage_ledger.rows() == []


def test_the_metered_wrapper_satisfies_the_provider_protocol() -> None:
    """It must be substitutable for what it wraps, or the seam is a lie."""
    from chase.providers.ai.base import AIProvider

    assert isinstance(
        MeteredAIProvider(FakeAIProvider(), UsageMeter(sync_session_scope)), AIProvider
    )


# ---------------------------------------------------------------------------
# The provider SDK, and failing safely without it
# ---------------------------------------------------------------------------


def test_the_gemini_sdk_is_installed() -> None:
    """A dependency the image must carry, asserted rather than assumed.

    The containers were built before `google-genai` was added and resolved the
    provider to a `ModuleNotFoundError` at run time.
    """
    import google.genai  # noqa: F401

    from chase.providers.ai.gemini.client import GeminiProvider

    assert GeminiProvider.name == "gemini"


def test_a_missing_sdk_disables_ai_rather_than_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registry's documented contract: it never raises.

    Simulated by making the adapter import fail, which is what an image built
    before the dependency was added does in production.
    """
    import builtins

    from chase.providers.ai import registry

    real_import = builtins.__import__

    def failing_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("chase.providers.ai.gemini") or name == "google":
            raise ModuleNotFoundError("No module named 'google'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing_import)
    monkeypatch.delitem(
        __import__("sys").modules, "chase.providers.ai.gemini.client", raising=False
    )

    settings = Settings(
        app_env="local",
        ai_enabled=True,
        ai_provider="gemini",
        gemini_api_key="not-a-real-key",
    )
    # No exception, and no provider -- the caller degrades to policy-only.
    assert registry.get_ai_provider(settings) is None
