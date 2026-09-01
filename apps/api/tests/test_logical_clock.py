"""The logical clock, and the human-approval invariant.

Both of these exist because of what the first live Gemini call showed on
2026-09-01. The model returned a send time that was correct relative to the
facts it was given, and the validator judged it against the wall clock instead
and reported ``send_at_in_past`` -- a correction that was an artifact of the
harness, not a fault in the answer. And the same call returned
``needs_human_approval: false``, which the validator overrode.

The first is now impossible: every decision-time calculation measures from
``CollectionFacts.as_of``. The second was already true and is now pinned, so it
cannot regress quietly.

These tests are deliberately independent of when they run. A test that passes in
the morning and fails at 23:00 is not a test of anything.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from chase.core.clock import date_in
from chase.models.enums import Action, ReasonCode
from chase.policy.collection import CollectionPolicy, PolicyOutcome
from chase.services.ai.validator import MAX_SEND_HORIZON, OutputValidator
from tests.factories import AS_OF, TODAY, make_facts

VALIDATOR = OutputValidator(min_confidence=0.60)

#: The fence used throughout: two options, so nothing short-circuits.
ALLOWED = PolicyOutcome(
    allowed_actions=frozenset({Action.NO_ACTION, Action.SEND_PROFESSIONAL_REMINDER})
)


def answer(**overrides: object) -> str:
    """A schema-valid model answer, JSON-encoded as a provider would return it."""
    import json

    payload: dict[str, object] = {
        "action": "SEND_PROFESSIONAL_REMINDER",
        "urgency": "MEDIUM",
        "tone": "PROFESSIONAL",
        "confidence": 0.9,
        "reason_codes": ["INVOICE_OVERDUE"],
        "reason_summary": "Overdue and no reminder has been sent.",
        "recommended_send_at": (AS_OF + timedelta(days=1)).isoformat(),
        "needs_human_approval": True,
    }
    payload.update(overrides)
    return json.dumps(payload)


# ---------------------------------------------------------------------------
# `today` is derived from `as_of`, so the two cannot disagree
# ---------------------------------------------------------------------------


def test_today_is_derived_from_as_of_in_the_organization_timezone() -> None:
    facts = make_facts()
    assert facts.today == date_in(facts.as_of, facts.org_timezone)
    assert facts.today == TODAY


def test_today_follows_as_of_across_a_timezone_boundary() -> None:
    """03:00 UTC is still the previous day in New York -- and `today` says so.

    This is the case a stored `today` gets wrong: someone sets the date from
    UTC, and every overdue calculation is a day out for half the world.
    """
    facts = make_facts(as_of=datetime(2026, 3, 2, 3, 0, tzinfo=UTC))
    assert facts.today.isoformat() == "2026-03-01"


def test_an_unknown_timezone_degrades_to_utc_rather_than_raising() -> None:
    """A bad IANA name costs hours of accuracy, not the decision path."""
    facts = make_facts(org_timezone="Not/AZone", as_of=datetime(2026, 3, 2, 3, 0, tzinfo=UTC))
    assert facts.today.isoformat() == "2026-03-02"


# ---------------------------------------------------------------------------
# The hash must not move when only the clock does
# ---------------------------------------------------------------------------


def test_fact_hash_ignores_as_of() -> None:
    """Otherwise the regeneration gate never fires and every sweep pays again."""
    early = make_facts(as_of=datetime(2026, 3, 1, 15, 0, tzinfo=UTC))
    later = make_facts(as_of=datetime(2026, 8, 14, 9, 30, tzinfo=UTC))

    assert early.as_of != later.as_of
    assert early.fact_hash() == later.fact_hash()


def test_fact_hash_still_moves_when_a_material_fact_changes() -> None:
    """The companion assertion -- a hash that never changes is also useless."""
    assert make_facts().fact_hash() != make_facts(balance=Decimal("1400.00")).fact_hash()


# ---------------------------------------------------------------------------
# Send-time validation measures from `as_of`, never the wall clock
# ---------------------------------------------------------------------------


def test_a_send_time_after_as_of_is_not_flagged_as_past() -> None:
    """The exact false positive the live run produced.

    `AS_OF` is in the past relative to any real clock this test will ever run
    on. Judged against the wall clock the answer looks historic; judged against
    the facts' own clock it is tomorrow, which is what the model meant.
    """
    facts = make_facts()
    result = VALIDATOR.validate(answer(), ALLOWED, facts)

    assert "send_at_in_past" not in result.violations
    assert result.recommended_send_at is not None
    assert result.recommended_send_at > facts.as_of


def test_a_send_time_before_as_of_is_clamped_to_as_of() -> None:
    facts = make_facts()
    result = VALIDATOR.validate(
        answer(recommended_send_at=(AS_OF - timedelta(days=3)).isoformat()), ALLOWED, facts
    )

    assert "send_at_in_past" in result.violations
    assert result.recommended_send_at is not None
    # Clamped to the facts' clock, not to whenever this test ran.
    assert result.recommended_send_at >= facts.as_of


def test_the_horizon_is_measured_from_as_of() -> None:
    facts = make_facts()
    result = VALIDATOR.validate(
        answer(recommended_send_at=(AS_OF + timedelta(days=400)).isoformat()), ALLOWED, facts
    )

    assert "send_at_beyond_horizon" in result.violations
    assert result.recommended_send_at is not None
    assert result.recommended_send_at <= facts.as_of + MAX_SEND_HORIZON


def test_a_null_send_time_is_a_schema_violation_and_falls_back() -> None:
    """The field is required and non-optional, so `null` is not a valid answer.

    The fallback then picks the safe default -- `NO_ACTION` here -- which
    carries no send time at all, because nothing is being sent.
    """
    result = VALIDATOR.validate(answer(recommended_send_at=None), ALLOWED, make_facts())

    assert result.used_fallback is True
    assert any(v.startswith("schema_violation:recommended_send_at") for v in result.violations)
    assert result.action is Action.NO_ACTION
    assert result.recommended_send_at is None


def test_a_fallback_to_a_sending_action_takes_its_send_time_from_as_of() -> None:
    """Even the deterministic fallback reads the logical clock, not the wall.

    Fenced so the safe default *is* a sending action, which is the only way to
    reach the fallback's send-time branch.
    """
    facts = make_facts()
    sending_only = PolicyOutcome(allowed_actions=frozenset({Action.SEND_PROFESSIONAL_REMINDER}))

    result = VALIDATOR.validate("not json at all", sending_only, facts)

    assert result.used_fallback is True
    assert result.action is Action.SEND_PROFESSIONAL_REMINDER
    assert result.recommended_send_at == facts.as_of


def test_validation_is_reproducible_across_runs() -> None:
    """Same facts, same answer, same result -- whenever it is run.

    This is the property the logical clock exists to provide, and the one a
    wall-clock read silently destroys.
    """
    facts = make_facts()
    first = VALIDATOR.validate(answer(), ALLOWED, facts)
    second = VALIDATOR.validate(answer(), ALLOWED, facts)

    assert first.recommended_send_at == second.recommended_send_at
    assert first.violations == second.violations


# ---------------------------------------------------------------------------
# Quiet hours, shifted in the organization's timezone relative to `as_of`
# ---------------------------------------------------------------------------


def test_a_send_time_inside_quiet_hours_is_shifted_to_the_window_end() -> None:
    """Quiet hours are a promise to the customer, kept in their business day."""
    # 2026-03-03 02:00 UTC is 21:00 on 2026-03-02 in New York -- inside 20:00-08:00.
    facts = make_facts()
    result = VALIDATOR.validate(
        answer(recommended_send_at=datetime(2026, 3, 3, 2, 0, tzinfo=UTC).isoformat()),
        ALLOWED,
        facts,
    )

    assert "send_at_in_quiet_hours" in result.violations
    assert result.recommended_send_at is not None
    local = date_in(result.recommended_send_at, facts.org_timezone)
    # Shifted forward to the end of the window, which is the next morning.
    assert local.isoformat() == "2026-03-03"


def test_a_send_time_outside_quiet_hours_is_left_alone() -> None:
    # 15:00 UTC is 10:00 in New York -- comfortably inside the business day.
    requested = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
    result = VALIDATOR.validate(
        answer(recommended_send_at=requested.isoformat()), ALLOWED, make_facts()
    )

    assert "send_at_in_quiet_hours" not in result.violations
    assert result.recommended_send_at == requested


def test_an_organization_without_quiet_hours_is_never_shifted() -> None:
    requested = datetime(2026, 3, 3, 2, 0, tzinfo=UTC)
    result = VALIDATOR.validate(
        answer(recommended_send_at=requested.isoformat()),
        ALLOWED,
        make_facts(quiet_hours=None),
    )

    assert "send_at_in_quiet_hours" not in result.violations
    assert result.recommended_send_at == requested


def test_a_non_sending_action_carries_no_send_time() -> None:
    """Inventing one would assert a plan that does not exist."""
    result = VALIDATOR.validate(answer(action="NO_ACTION"), ALLOWED, make_facts())
    assert result.action is Action.NO_ACTION
    assert result.recommended_send_at is None


# ---------------------------------------------------------------------------
# Human approval -- advisory in the schema, absolute in the validator
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model_said", [True, False])
def test_human_approval_is_forced_regardless_of_what_the_model_asked_for(
    model_said: bool,
) -> None:
    """Invariant I3, pinned. A live model returned `false` here once."""
    result = VALIDATOR.validate(answer(needs_human_approval=model_said), ALLOWED, make_facts())
    assert result.needs_human_approval is True


def test_an_attempt_to_skip_approval_is_recorded_but_does_not_discard_the_answer() -> None:
    """The decision is still usable; only the field is overridden.

    Rejecting the whole recommendation would throw away a permitted action over
    a field the model was never allowed to control.
    """
    result = VALIDATOR.validate(answer(needs_human_approval=False), ALLOWED, make_facts())

    assert "attempted_to_skip_approval" in result.violations
    assert result.used_fallback is False
    assert result.action is Action.SEND_PROFESSIONAL_REMINDER


def test_a_compliant_answer_records_no_approval_violation() -> None:
    result = VALIDATOR.validate(answer(needs_human_approval=True), ALLOWED, make_facts())
    assert "attempted_to_skip_approval" not in result.violations


def test_the_fallback_also_requires_human_approval() -> None:
    """Every path out of the validator, not just the happy one."""
    result = VALIDATOR.validate("not json at all", ALLOWED, make_facts())

    assert result.used_fallback is True
    assert result.needs_human_approval is True
    assert ReasonCode.ANALYSIS_UNAVAILABLE in result.reason_codes


def test_the_schema_tells_the_model_the_field_is_advisory() -> None:
    """The description travels to the provider, so this is a live instruction.

    Without it the model is invited to believe the field does something, which
    is exactly what the first live call demonstrated.
    """
    from chase.providers.ai.base import RecommendationOutput

    description = RecommendationOutput.model_json_schema()["properties"]["needs_human_approval"][
        "description"
    ].lower()

    assert "advisory" in description
    assert "never reduce" in description or "no effect" in description


def test_the_active_prompt_states_the_rule() -> None:
    """The schema description and the prompt must not disagree."""
    from chase.config import get_settings
    from chase.services.ai.messages import load_prompt

    prompt = load_prompt("recommendation", get_settings().ai_recommendation_prompt_version).lower()
    assert "needs_human_approval" in prompt
    assert "advisory" in prompt


def test_prompt_v1_is_preserved_unchanged() -> None:
    """Versions are additive. `prompt_version` is stored on every recommendation,
    so editing v1 in place would make already-recorded decisions unreproducible.
    """
    from chase.services.ai.messages import load_prompt

    v1 = load_prompt("recommendation", "v1")
    v2 = load_prompt("recommendation", "v2")

    assert "needs_human_approval" not in v1, "v1 must remain exactly as it shipped"
    assert "needs_human_approval" in v2
    # v2 is v1 plus one rule, not a rewrite.
    assert v1.split("# Reason codes")[0] in v2


def test_the_policy_engine_uses_the_same_clock() -> None:
    """Facts, policy, and validator must all agree on what day it is."""
    facts = make_facts()
    policy = CollectionPolicy(
        no_due_date_age_days=30, unknown_history_grace_days=3, due_soon_days=3
    )
    outcome = policy.evaluate(facts)

    # The policy reads `facts.today`, which is derived from `facts.as_of`.
    assert facts.today == date_in(facts.as_of, facts.org_timezone)
    assert outcome.allowed_actions, "sanity: the fixture still produces a decision"
