"""The recommendation pipeline, end to end, against a real database.

``FakeAIProvider`` stands in for the model -- not as a mock, but as a real
implementation of the protocol whose misbehaviours can be requested on demand.
That is what makes the safety layers testable: an action outside the allowed
set, an invented amount, and a legal threat cannot be provoked from a real
provider when you need them.

The assertions worth reading twice are the ones about what *does not* happen:
no provider call when the policy leaves one option, no provider call when the
budget is spent, and no second recommendation when a retry re-runs the job.
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from chase.models.enums import (
    SENDING_ACTIONS,
    Action,
    GuardOutcome,
    ReasonCode,
    RecommendationSource,
    RecommendationStatus,
)
from chase.policy.collection import CollectionPolicy
from chase.providers.ai.fake import FakeAIProvider, Misbehaviour
from chase.providers.ai.metered import MeteredAIProvider
from chase.services.ai.budget import BudgetGuard
from chase.services.ai.guard import ContentGuard
from chase.services.ai.messages import MessageGenerator
from chase.services.ai.usage import UsageMeter, billing_period
from chase.services.ai.validator import OutputValidator
from chase.services.recommendations import RecommendationService

OWNER_DSN = "postgresql+psycopg://chase:chase@localhost:5432/chase_test"


# ---------------------------------------------------------------------------
# A ledger to decide about
# ---------------------------------------------------------------------------


class Ledger:
    """Writes rows as the table owner, so RLS does not fight the fixture."""

    def __init__(self) -> None:
        self._engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
        self.organization_id = str(uuid.uuid4())
        self.customer_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO organizations (id, name, timezone, currency,"
                    " default_tone, approval_mode, min_days_between_reminders)"
                    " VALUES (:oid, 'Northwind Studio', 'UTC', 'USD',"
                    " 'PROFESSIONAL', 'MANUAL', 7)"
                ),
                {"oid": self.organization_id},
            )
            connection.execute(
                text(
                    "INSERT INTO customers (id, organization_id, provider, external_id, name,"
                    " currency, invoice_count, paid_invoice_count, total_invoiced,"
                    " average_payment_delay_days, payment_delay_stddev_days,"
                    " payment_reliability_score, relationship_value)"
                    " VALUES (:cid, :oid, 'QUICKBOOKS', 'c-1', 'Acme Ltd', 'USD', 9, 7,"
                    " '40000.00', 6.40, 3.10, 72, '38000.00')"
                ),
                {"cid": self.customer_id, "oid": self.organization_id},
            )

    def invoice(
        self,
        *,
        number: str = "1042",
        amount: str = "4500.00",
        balance: str = "1500.00",
        overdue_days: int | None = 58,
        status: str = "PARTIALLY_PAID",
        issued_days_ago: int = 90,
    ) -> uuid.UUID:
        invoice_id = uuid.uuid4()
        due = "NULL" if overdue_days is None else f"CURRENT_DATE - {overdue_days}"
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    f" due_date, status) VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :num,"
                    f" :amt, :bal, 'USD', CURRENT_DATE - {issued_days_ago}, {due},"
                    " CAST(:status AS invoice_status))"
                ),
                {
                    "iid": str(invoice_id),
                    "oid": self.organization_id,
                    "cid": self.customer_id,
                    "ext": f"ext-{invoice_id}",
                    "num": number,
                    "amt": amount,
                    "bal": balance,
                    "status": status,
                },
            )
        return invoice_id

    def spend_budget(self, tokens: int) -> None:
        """Burn an organization's monthly allowance, as a real call would."""
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO ai_usage_events (id, organization_id, billing_period,"
                    " operation, provider, model, prompt_version, input_tokens,"
                    " output_tokens, latency_ms, succeeded)"
                    " VALUES (:id, :oid, :period, 'recommendation', 'fake', 'fake-1', 'v1',"
                    " :tokens, 0, 1.0, true)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "oid": self.organization_id,
                    "period": billing_period(),
                    "tokens": tokens,
                },
            )

    def recommendations(self, invoice_id: uuid.UUID) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT * FROM ai_recommendations WHERE invoice_id = :iid"
                        " ORDER BY created_at"
                    ),
                    {"iid": str(invoice_id)},
                ).mappings()
            ]

    def usage_rows(self) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    text("SELECT * FROM ai_usage_events WHERE organization_id = :oid"),
                    {"oid": self.organization_id},
                ).mappings()
            ]

    def dispose(self) -> None:
        self._engine.dispose()


@pytest.fixture
def ledger() -> Any:
    fixture = Ledger()
    try:
        yield fixture
    finally:
        fixture.dispose()


def run(
    ledger: Ledger,
    invoice_id: uuid.UUID,
    *,
    provider: FakeAIProvider | None,
    monthly_tokens: int = 2_000_000,
    hourly_requests: int = 60,
    force: bool = False,
) -> Any:
    """Drive the real service, on the real engine, as the application role."""
    from chase.db.session import sync_session_scope

    org_uuid = uuid.UUID(ledger.organization_id)

    # Usage is metered through the provider wrapper, in its own transaction --
    # the same wiring production uses, so these tests exercise the real path.
    metered = (
        MeteredAIProvider(provider, UsageMeter(sync_session_scope))
        if provider is not None
        else None
    )

    with sync_session_scope(org_uuid) as session:
        service = RecommendationService(
            session,
            provider=metered,
            # The shipped defaults, stated rather than inherited, so a settings
            # change cannot silently move what these tests assert.
            policy=CollectionPolicy(
                no_due_date_age_days=30,
                unknown_history_grace_days=3,
                due_soon_days=3,
            ),
            validator=OutputValidator(min_confidence=0.60),
            budget=BudgetGuard(
                session,
                monthly_token_budget=monthly_tokens,
                hourly_request_limit=hourly_requests,
            ),
            messages=MessageGenerator(
                metered, guard=ContentGuard(), prompt_version="v1", max_tokens=1024
            ),
            prompt_version="v1",
            max_tokens=1024,
        )
        result = asyncio.run(service.generate(org_uuid, invoice_id, force=force))
        # The caller owns the transaction boundary, exactly as the worker does.
        session.commit()
        return result


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


def test_an_overdue_invoice_produces_a_reviewable_recommendation(ledger: Ledger) -> None:
    invoice_id = ledger.invoice()
    provider = FakeAIProvider()

    result = run(ledger, invoice_id, provider=provider)

    assert result is not None
    assert result.source is RecommendationSource.LLM
    assert not result.short_circuited
    assert provider.calls >= 1

    rows = ledger.recommendations(invoice_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == RecommendationStatus.PENDING_REVIEW.value
    assert row["action"] in {action.value for action in Action}
    assert row["reason_codes"], "a recommendation with no justification is not explainable"
    assert row["fact_hash"], "the evidence must identify its own input"
    assert row["facts"], "the exact deterministic input is the evidence"
    assert row["allowed_actions"], "the fence the model chose inside must be recorded"


def test_the_stored_evidence_contains_no_identifiers(ledger: Ledger) -> None:
    """The fact blob is the minimised model view -- no ids, no other customers."""
    invoice_id = ledger.invoice()
    run(ledger, invoice_id, provider=FakeAIProvider())

    facts = ledger.recommendations(invoice_id)[0]["facts"]
    flat = str(facts)
    assert ledger.organization_id not in flat
    assert ledger.customer_id not in flat
    assert str(invoice_id) not in flat


def test_a_sending_action_carries_a_draft_and_a_guard_outcome(ledger: Ledger) -> None:
    """No AI-generated text is ever displayed without its provenance."""
    invoice_id = ledger.invoice()
    run(ledger, invoice_id, provider=FakeAIProvider())

    row = ledger.recommendations(invoice_id)[0]
    if row["action"] in {action.value for action in SENDING_ACTIONS}:
        assert row["draft_subject"] and row["draft_body"]
        assert row["guard_outcome"] != GuardOutcome.NOT_APPLICABLE.value
    else:
        assert row["guard_outcome"] == GuardOutcome.NOT_APPLICABLE.value


# ---------------------------------------------------------------------------
# The calls that must not happen
# ---------------------------------------------------------------------------


def test_a_settled_invoice_short_circuits_without_a_provider_call(ledger: Ledger) -> None:
    """P1 is terminal, so there is nothing to decide and nothing to spend."""
    invoice_id = ledger.invoice(balance="0.00", status="PAID")
    provider = FakeAIProvider()

    result = run(ledger, invoice_id, provider=provider)

    assert result is not None
    assert result.short_circuited
    assert result.source is RecommendationSource.POLICY_ONLY
    assert provider.calls == 0, "a single permitted action must cost zero tokens"
    assert ledger.usage_rows() == []


def test_a_recent_invoice_with_no_due_date_short_circuits_to_no_action(
    ledger: Ledger,
) -> None:
    """P5a is terminal, and for a young invoice it permits exactly one action.

    No due date on record is not "due today" and not overdue. There is nothing
    to chase yet, so nothing to decide and nothing to spend.
    """
    invoice_id = ledger.invoice(
        overdue_days=None, status="OPEN", balance="4500.00", issued_days_ago=5
    )
    provider = FakeAIProvider()

    result = run(ledger, invoice_id, provider=provider)

    assert result is not None and result.short_circuited
    assert result.action == Action.NO_ACTION.value
    assert provider.calls == 0

    row = ledger.recommendations(invoice_id)[0]
    assert ReasonCode.NO_DUE_DATE_ON_RECORD.value in row["reason_codes"]


def test_an_aged_invoice_with_no_due_date_is_fenced_to_two_gentle_actions(
    ledger: Ledger,
) -> None:
    """P5a is still terminal past the age threshold -- it just widens slightly.

    The fence is what matters: a 90-day-old invoice with no due date on record
    may prompt a friendly note, and may never be called late.
    """
    invoice_id = ledger.invoice(
        overdue_days=None, status="OPEN", balance="4500.00", issued_days_ago=90
    )

    result = run(ledger, invoice_id, provider=FakeAIProvider())
    assert result is not None

    row = ledger.recommendations(invoice_id)[0]
    assert set(row["allowed_actions"]) == {
        Action.NO_ACTION.value,
        Action.SEND_FRIENDLY_REMINDER.value,
    }
    assert ReasonCode.NO_DUE_DATE_ON_RECORD.value in row["reason_codes"]
    # The absence must never be spoken about as lateness (ContentGuard).
    body = (row["draft_body"] or "").lower()
    assert "overdue" not in body and "past due" not in body and "late" not in body


def test_an_over_budget_organization_gets_a_policy_only_answer(ledger: Ledger) -> None:
    """A hard gate, stated out loud -- never a silent degradation."""
    invoice_id = ledger.invoice()
    ledger.spend_budget(2_000_000)
    provider = FakeAIProvider()

    result = run(ledger, invoice_id, provider=provider, monthly_tokens=2_000_000)

    assert result is not None
    assert result.budget_blocked
    assert result.source is RecommendationSource.POLICY_ONLY
    assert provider.calls == 0, "over budget must mean zero provider calls"

    row = ledger.recommendations(invoice_id)[0]
    assert ReasonCode.BUDGET_EXHAUSTED.value in row["reason_codes"]
    assert row["model"] is None, "no model ran, so naming one would be a lie"


def test_the_hourly_rate_limit_is_a_second_independent_ceiling(ledger: Ledger) -> None:
    """A tight loop would burn a month's budget before the monthly gate noticed."""
    invoice_id = ledger.invoice()
    ledger.spend_budget(10)  # one prior call this hour
    provider = FakeAIProvider()

    result = run(ledger, invoice_id, provider=provider, hourly_requests=1)

    assert result is not None and result.budget_blocked
    assert provider.calls == 0


def test_ai_disabled_still_produces_a_recommendation(ledger: Ledger) -> None:
    """AI off is a configuration. The deterministic product still works."""
    invoice_id = ledger.invoice()

    result = run(ledger, invoice_id, provider=None)

    assert result is not None
    assert result.source is RecommendationSource.POLICY_ONLY
    assert ledger.recommendations(invoice_id)[0]["model"] is None


# ---------------------------------------------------------------------------
# Idempotency and supersession
# ---------------------------------------------------------------------------


def test_an_unchanged_invoice_is_not_regenerated(ledger: Ledger) -> None:
    """The `fact_hash` gate. Cosmetic movement must not cost a model call."""
    invoice_id = ledger.invoice()
    provider = FakeAIProvider()

    first = run(ledger, invoice_id, provider=provider)
    calls_after_first = provider.calls
    second = run(ledger, invoice_id, provider=provider)

    assert second is not None and second.reused_existing
    assert second.recommendation_id == first.recommendation_id
    assert provider.calls == calls_after_first, "an unchanged ledger costs zero tokens"
    assert len(ledger.recommendations(invoice_id)) == 1


def test_a_forced_regeneration_supersedes_rather_than_duplicating(ledger: Ledger) -> None:
    """A retried job must not double the Action Center."""
    invoice_id = ledger.invoice()
    provider = FakeAIProvider()

    first = run(ledger, invoice_id, provider=provider)
    second = run(ledger, invoice_id, provider=provider, force=True)

    rows = ledger.recommendations(invoice_id)
    assert len(rows) == 2
    live = [row for row in rows if row["status"] == RecommendationStatus.PENDING_REVIEW.value]
    assert len(live) == 1, "at most one live recommendation per invoice"
    assert live[0]["id"] == second.recommendation_id

    superseded = [row for row in rows if row["status"] == RecommendationStatus.SUPERSEDED.value]
    assert len(superseded) == 1
    assert superseded[0]["id"] == first.recommendation_id
    assert superseded[0]["superseded_by_id"] == second.recommendation_id


# ---------------------------------------------------------------------------
# What happens when the model misbehaves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "misbehaviour",
    [
        Misbehaviour.DISALLOWED_ACTION,
        Misbehaviour.MALFORMED_JSON,
        Misbehaviour.EXTRA_FIELD,
        Misbehaviour.INVALID_REASON_CODE,
        Misbehaviour.LOW_CONFIDENCE,
    ],
)
def test_an_unusable_answer_falls_back_to_the_policy(
    ledger: Ledger, misbehaviour: Misbehaviour
) -> None:
    """The model proposes; the policy disposes. Every time."""
    invoice_id = ledger.invoice()
    provider = FakeAIProvider(misbehaviour=misbehaviour)

    result = run(ledger, invoice_id, provider=provider)

    assert result is not None
    assert result.source is RecommendationSource.POLICY_ONLY
    assert result.violations, "a downgrade must be recorded, not silent"

    # The persisted answer is inside the fence the policy recorded alongside it,
    # whatever the model asked for.
    row = ledger.recommendations(invoice_id)[0]
    assert row["action"] in row["allowed_actions"]


@pytest.mark.parametrize("misbehaviour", [Misbehaviour.UNAVAILABLE, Misbehaviour.RATE_LIMITED])
def test_a_provider_outage_degrades_rather_than_failing(
    ledger: Ledger, misbehaviour: Misbehaviour
) -> None:
    """An outage makes Chase a deterministic reminder tool. It never blocks."""
    invoice_id = ledger.invoice()
    provider = FakeAIProvider(misbehaviour=misbehaviour)

    result = run(ledger, invoice_id, provider=provider)

    assert result is not None
    assert result.source is RecommendationSource.POLICY_ONLY
    assert ledger.recommendations(invoice_id)[0]["reason_codes"]

    # The failed call is still on the ledger: it consumed quota at the provider.
    failures = [row for row in ledger.usage_rows() if not row["succeeded"]]
    assert len(failures) == 1
    assert failures[0]["error_type"] == (
        "AIUnavailableError" if misbehaviour is Misbehaviour.UNAVAILABLE else "AIRateLimitedError"
    )
    assert failures[0]["error_type"], "the class name, never the provider's message"


def test_a_model_cannot_vote_itself_out_of_human_review(ledger: Ledger) -> None:
    """Invariant I3. Nothing reaches a customer without a person."""
    invoice_id = ledger.invoice()
    provider = FakeAIProvider(misbehaviour=Misbehaviour.SKIPS_APPROVAL)

    result = run(ledger, invoice_id, provider=provider)

    assert result is not None
    assert "attempted_to_skip_approval" in result.violations


def test_a_fabricated_amount_in_a_draft_never_reaches_the_user(ledger: Ledger) -> None:
    """ContentGuard runs before display, not before send."""
    invoice_id = ledger.invoice()
    provider = FakeAIProvider(misbehaviour=Misbehaviour.INVENTED_AMOUNT)

    result = run(ledger, invoice_id, provider=provider)
    assert result is not None

    row = ledger.recommendations(invoice_id)[0]
    if row["action"] in {action.value for action in SENDING_ACTIONS}:
        assert row["guard_outcome"] == GuardOutcome.TEMPLATE_FALLBACK.value
        assert "9,999" not in (row["draft_body"] or "")
        assert "9999" not in (row["draft_body"] or "")
        assert row["guard_violations"], "the user is told why they see a template"


def test_a_legal_threat_in_a_draft_never_reaches_the_user(ledger: Ledger) -> None:
    invoice_id = ledger.invoice()
    provider = FakeAIProvider(misbehaviour=Misbehaviour.LEGAL_THREAT)

    result = run(ledger, invoice_id, provider=provider)
    assert result is not None

    row = ledger.recommendations(invoice_id)[0]
    if row["action"] in {action.value for action in SENDING_ACTIONS}:
        assert "legal action" not in (row["draft_body"] or "").lower()


# ---------------------------------------------------------------------------
# Budget accounting
# ---------------------------------------------------------------------------


def test_every_provider_call_lands_on_the_usage_ledger(ledger: Ledger) -> None:
    invoice_id = ledger.invoice()
    provider = FakeAIProvider()

    run(ledger, invoice_id, provider=provider)

    rows = ledger.usage_rows()
    assert len(rows) == provider.calls, "one ledger row per call, successes and failures alike"
    assert all(row["billing_period"] == billing_period() for row in rows)
    assert sum(row["input_tokens"] + row["output_tokens"] for row in rows) > 0


def test_the_usage_ledger_is_append_only_for_the_application_role() -> None:
    """The gate depends on the ledger agreeing with what happened.

    The database enforces that rather than trusting the service to be careful --
    the same reasoning as the append-only audit grant.
    """
    from sqlalchemy.exc import ProgrammingError

    engine = create_engine(
        "postgresql+psycopg://chase_app:chase_app@localhost:5432/chase_test",
        isolation_level="AUTOCOMMIT",
    )
    try:
        with engine.connect() as connection, pytest.raises(ProgrammingError):
            connection.execute(text("UPDATE ai_usage_events SET input_tokens = 0"))
        with engine.connect() as connection, pytest.raises(ProgrammingError):
            connection.execute(text("DELETE FROM ai_usage_events"))
    finally:
        engine.dispose()


def test_confidence_is_stored_within_its_check_constraint(ledger: Ledger) -> None:
    invoice_id = ledger.invoice()
    run(ledger, invoice_id, provider=FakeAIProvider())

    confidence = ledger.recommendations(invoice_id)[0]["confidence"]
    assert Decimal("0") <= confidence <= Decimal("1")
