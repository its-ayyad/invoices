"""``OutputValidator`` -- where "the LLM proposes, the policy engine disposes" is enforced.

Everything a model returns passes through here before it becomes a
recommendation. The validator never asks whether the answer is *good*; it asks
whether the answer is **permitted**, and replaces it with a deterministic safe
answer when it is not.

Four kinds of check, in order of severity:

**Rejections** produce a fallback. An action outside ``allowed_actions``,
malformed JSON, a field the schema forbids, a reason code outside the closed
vocabulary, or confidence below the floor -- none of these can be repaired
without guessing what the model meant, and guessing is how a bad recommendation
becomes a plausible one.

**Corrections** keep the answer and fix the field. A send time in the past is
clamped; one inside quiet hours is shifted out; ``needs_human_approval`` is
forced true -- unconditionally, and without consulting what the model asked
for. These are cases where the model's *decision* is permitted and only
its arithmetic is wrong, so discarding the decision would lose real information.

**Every rejection and correction is recorded**, not silently applied. A user
looking at a recommendation is entitled to know it was downgraded, and a
prompt-version comparison is only possible if violations are counted.

**A fallback is always available.** ``PolicyOutcome.safe_default()`` is the least
aggressive permitted action, so a model outage degrades Chase to a deterministic
reminder tool rather than blocking the user or guessing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pydantic

from chase.models.enums import SENDING_ACTIONS, Action, ReasonCode
from chase.policy.collection import PolicyOutcome
from chase.policy.facts import CollectionFacts
from chase.providers.ai.base import RecommendationOutput

#: How far ahead a recommendation may schedule. A model asking to send in 2029
#: is not expressing patience, it is malfunctioning.
MAX_SEND_HORIZON = timedelta(days=30)

#: Tone a given action can honestly carry. A FIRM action wearing a FRIENDLY tone
#: produces a message whose words contradict its intent, which is worse than
#: either alone.
_TONE_FOR_ACTION: dict[Action, frozenset[str]] = {
    Action.SEND_FRIENDLY_REMINDER: frozenset({"FRIENDLY"}),
    Action.SEND_PROFESSIONAL_REMINDER: frozenset({"FRIENDLY", "PROFESSIONAL"}),
    Action.SEND_FIRM_REMINDER: frozenset({"PROFESSIONAL", "FIRM"}),
}


@dataclass(slots=True)
class ValidatedRecommendation:
    """The answer that will be persisted, plus what had to be done to it."""

    action: Action
    urgency: str
    tone: str
    confidence: Decimal
    reason_codes: list[ReasonCode]
    reason_summary: str
    recommended_send_at: datetime | None
    #: **Always ``True``. Unconditionally.**
    #:
    #: The model's own value is never merged in -- it is read once, solely to
    #: record whether the model *tried* to lower the bar, and then discarded.
    #: A live Gemini call returned ``false`` here on 2026-09-01; the answer was
    #: kept and this field was still ``True``, which is the invariant working.
    needs_human_approval: bool
    #: True when the model's answer was discarded entirely.
    used_fallback: bool
    #: Machine-readable, one per rejection or correction. Logged and counted.
    violations: list[str] = field(default_factory=list)

    @property
    def is_sending(self) -> bool:
        return self.action in SENDING_ACTIONS


class OutputValidator:
    """Stateless. Takes raw model text and the policy that fenced it."""

    def __init__(self, *, min_confidence: float) -> None:
        self._min_confidence = Decimal(str(min_confidence))

    def validate(
        self, raw_text: str, outcome: PolicyOutcome, facts: CollectionFacts
    ) -> ValidatedRecommendation:
        violations: list[str] = []

        parsed = self._parse(raw_text, violations)
        if parsed is None:
            return self._fallback(outcome, facts, violations)

        if parsed.action not in outcome.allowed_actions:
            # The single most important check in the file. A model choosing an
            # action the policy forbade is not a better judge of the situation;
            # it is a model that did not follow the fence.
            violations.append(f"action_not_allowed:{parsed.action.value}")
            return self._fallback(outcome, facts, violations)

        if Decimal(str(parsed.confidence)) < self._min_confidence:
            violations.append(f"confidence_below_floor:{parsed.confidence}")
            return self._fallback(outcome, facts, violations)

        reason_codes = self._check_reason_codes(parsed, facts, violations)
        if not reason_codes:
            violations.append("no_supportable_reason_code")
            return self._fallback(outcome, facts, violations)

        tone = self._check_tone(parsed.action, parsed.tone, violations)
        send_at = self._clamp_send_at(parsed.recommended_send_at, parsed.action, facts, violations)

        if not parsed.needs_human_approval:
            # Invariant I3. The model's value is ADVISORY and is not consulted
            # when constructing the result below -- `needs_human_approval=True`
            # is a literal, not a merge. This branch exists only to record the
            # attempt, because a model trying to lower the bar is worth counting
            # across prompt versions even though it can never succeed.
            violations.append("attempted_to_skip_approval")

        return ValidatedRecommendation(
            action=parsed.action,
            urgency=parsed.urgency,
            tone=tone,
            confidence=Decimal(str(parsed.confidence)),
            reason_codes=reason_codes,
            reason_summary=parsed.reason_summary.strip(),
            recommended_send_at=send_at,
            needs_human_approval=True,
            used_fallback=False,
            violations=violations,
        )

    # -- individual checks --------------------------------------------------

    def _parse(self, raw_text: str, violations: list[str]) -> RecommendationOutput | None:
        """Parse strictly. ``extra="forbid"`` makes an invented field fatal."""
        try:
            payload = json.loads(_strip_code_fence(raw_text))
        except (json.JSONDecodeError, ValueError):
            violations.append("malformed_json")
            return None
        try:
            return RecommendationOutput.model_validate(payload)
        except pydantic.ValidationError as exc:
            # The error names the offending field, which is what makes a prompt
            # regression diagnosable rather than merely visible.
            for error in exc.errors()[:5]:
                location = ".".join(str(part) for part in error["loc"]) or "?"
                violations.append(f"schema_violation:{location}:{error['type']}")
            return None

    def _check_reason_codes(
        self, parsed: RecommendationOutput, facts: CollectionFacts, violations: list[str]
    ) -> list[ReasonCode]:
        """Drop codes the facts do not support, keep the ones they do.

        A code is not merely a label -- ``INVOICE_OVERDUE`` on an invoice with no
        due date is a false statement about a customer, shown to a business
        owner as justification. Unsupported codes are removed rather than
        rejected wholesale, because a good decision with one sloppy code is
        still a good decision.
        """
        kept: list[ReasonCode] = []
        for code in parsed.reason_codes:
            if _code_is_supported(code, facts):
                kept.append(code)
            else:
                violations.append(f"unsupported_reason_code:{code.value}")
        return kept

    def _check_tone(self, action: Action, tone: str, violations: list[str]) -> str:
        permitted = _TONE_FOR_ACTION.get(action)
        if permitted is None or tone in permitted:
            return tone
        violations.append(f"tone_mismatch:{action.value}:{tone}")
        # Correct to the firmest tone the action honestly supports, rather than
        # discarding a permitted decision over a stylistic field.
        for candidate in ("FIRM", "PROFESSIONAL", "FRIENDLY"):
            if candidate in permitted:
                return candidate
        return "PROFESSIONAL"

    def _clamp_send_at(
        self,
        value: datetime | None,
        action: Action,
        facts: CollectionFacts,
        violations: list[str],
    ) -> datetime | None:
        """Into ``[as_of, as_of+30d]``, then out of the organization's quiet hours.

        All three bounds measure from ``facts.as_of`` -- the same instant the facts
        and the policy were evaluated against -- so a replayed or fixture-driven
        decision validates identically to a live one.
        """
        if action not in SENDING_ACTIONS:
            # Nothing is being sent, so a send time would assert a plan that
            # does not exist.
            return None
        if value is None:
            return facts.as_of

        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        # The facts' own clock, never the wall clock. See CollectionFacts.as_of:
        # judging a model's answer against a different "now" than the one it was
        # given produces corrections that are artifacts of the harness.
        now = facts.as_of
        if moment < now:
            violations.append("send_at_in_past")
            moment = now
        elif moment > now + MAX_SEND_HORIZON:
            violations.append("send_at_beyond_horizon")
            moment = now + MAX_SEND_HORIZON

        shifted = _shift_out_of_quiet_hours(moment, facts)
        if shifted != moment:
            violations.append("send_at_in_quiet_hours")
        return shifted

    def _fallback(
        self, outcome: PolicyOutcome, facts: CollectionFacts, violations: list[str]
    ) -> ValidatedRecommendation:
        """The deterministic answer, used whenever the model's is unusable.

        ``ANALYSIS_UNAVAILABLE`` is stated out loud rather than dressed up as a
        confident recommendation: a user is entitled to know that nothing
        reasoned about this invoice.
        """
        action = outcome.safe_default()
        codes = list(outcome.forced_reason_codes) or [ReasonCode.ANALYSIS_UNAVAILABLE]
        if ReasonCode.ANALYSIS_UNAVAILABLE not in codes:
            codes.append(ReasonCode.ANALYSIS_UNAVAILABLE)

        return ValidatedRecommendation(
            action=action,
            urgency="LOW",
            tone=facts.org_default_tone,
            confidence=Decimal("0"),
            reason_codes=codes[:5],
            reason_summary=(
                "No usable model analysis; fell back to the least aggressive "
                "action the deterministic policy permits."
            ),
            recommended_send_at=facts.as_of if action in SENDING_ACTIONS else None,
            needs_human_approval=True,
            used_fallback=True,
            violations=violations,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _code_is_supported(code: ReasonCode, facts: CollectionFacts) -> bool:
    """Does the fact set actually justify this code?

    Only codes with a checkable fact behind them are constrained. Judgement
    codes the model is entitled to assert (``FIRST_REMINDER`` when no reminder
    has been sent, for instance) are checked; ones with no deterministic
    counterpart are permitted.
    """
    match code:
        case ReasonCode.INVOICE_OVERDUE:
            return facts.is_overdue
        case ReasonCode.APPROACHING_DUE_DATE:
            return facts.days_until_due is not None and facts.days_until_due >= 0
        case ReasonCode.NO_DUE_DATE_ON_RECORD:
            return facts.due_date is None
        case ReasonCode.NO_PAYMENT_HISTORY:
            return not facts.has_payment_history
        case ReasonCode.WITHIN_NORMAL_PAYMENT_WINDOW | ReasonCode.CUSTOMER_PAYMENT_PATTERN_EXCEEDED:
            return facts.has_payment_history
        case ReasonCode.FIRST_REMINDER:
            return facts.previous_reminder_count == 0
        case ReasonCode.PREVIOUS_REMINDERS_IGNORED:
            return facts.previous_reminder_count > 0
        case ReasonCode.PARTIAL_PAYMENT_RECEIVED:
            return facts.is_partially_paid
        case ReasonCode.HIGH_VALUE_RELATIONSHIP:
            return facts.is_high_value_relationship is True
        case ReasonCode.ACTIVE_DISPUTE:
            return facts.active_dispute
        case ReasonCode.ACTIVE_PROMISE:
            return facts.active_promise_date is not None
        case ReasonCode.PROMISE_BROKEN:
            return facts.broken_promise_count > 0
        case ReasonCode.COLLECTION_PAUSED:
            return facts.collection_paused_until is not None
        case ReasonCode.INVOICE_SETTLED:
            return not facts.is_collectable
        case _:
            # BUDGET_EXHAUSTED and ANALYSIS_UNAVAILABLE are set by Chase, never
            # claimed by a model -- but a model claiming one asserts nothing
            # false about the customer, so it is not worth a rejection.
            return True


def _shift_out_of_quiet_hours(moment: datetime, facts: CollectionFacts) -> datetime:
    """Move a send time to the end of quiet hours, in the org's own timezone.

    Quiet hours are a promise to the *customer*, which means they must be
    evaluated where the customer's business day is -- the organization's
    timezone, not UTC and not the server's.
    """
    if facts.quiet_hours is None:
        return moment
    try:
        tz = ZoneInfo(facts.org_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return moment

    start = _parse_clock(facts.quiet_hours[0])
    end = _parse_clock(facts.quiet_hours[1])
    if start is None or end is None:
        return moment

    local = moment.astimezone(tz)
    if not _within_quiet(local.time(), start, end):
        return moment

    # The end of the quiet window: today when the window does not wrap midnight,
    # tomorrow when it does and we are still in the evening half.
    target_date = local.date()
    if start > end and local.time() >= start:
        target_date = target_date + timedelta(days=1)
    return datetime.combine(target_date, end, tzinfo=tz).astimezone(UTC)


def _within_quiet(moment: time, start: time, end: time) -> bool:
    if start <= end:
        return start <= moment < end
    # Wraps midnight -- e.g. 20:00 to 08:00.
    return moment >= start or moment < end


def _parse_clock(value: str) -> time | None:
    try:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))
    except (ValueError, TypeError):
        return None


def _strip_code_fence(raw: str) -> str:
    """Tolerate a markdown fence around otherwise valid JSON.

    Structured output makes this rare, and rejecting a correct answer over a
    wrapper the provider added would be a validator bug rather than a model one.
    """
    text = raw.strip()
    if not text.startswith("```"):
        return text
    body = text.split("\n", 1)[1] if "\n" in text else ""
    return body.rsplit("```", 1)[0].strip()
