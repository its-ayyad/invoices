"""``FakeAIProvider`` -- CI's provider, and the one every test runs against.

**This is not a mock.** It is a real implementation of ``AIProvider`` that
produces a schema-valid answer from the request alone, deterministically. That
distinction matters: a mock asserts that the code called something, while this
exercises the whole pipeline -- validator, guard, persistence, supersession --
against output shaped exactly like a model's.

It answers *plausibly*, choosing from ``allowed_actions`` by the same ordering a
sensible analyst would, so a test asserting "an overdue invoice with no prior
reminder gets a friendly reminder" is asserting something real rather than
reading back a constant.

It also answers *badly on demand*. ``FakeAIProvider(misbehaviour=...)`` returns
the specific failures the validator and guard exist to catch -- an action outside
the allowed set, an invented amount, a legal threat, malformed JSON. Those cases
are the reason the safety layers are testable at all: they cannot be provoked
from a real provider on demand.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import ClassVar

from chase.models.enums import Action, ReasonCode
from chase.providers.ai.base import (
    AIRateLimitedError,
    AIRequest,
    AIResponse,
    AIUnavailableError,
)


class Misbehaviour(StrEnum):
    """The ways a model can go wrong, made reproducible.

    Every member here corresponds to a safety check that would otherwise be
    asserted only by reading the code.
    """

    NONE = "NONE"
    #: Chooses an action the policy did not permit -> validator rejects.
    DISALLOWED_ACTION = "DISALLOWED_ACTION"
    #: Not JSON at all -> parse failure -> fallback.
    MALFORMED_JSON = "MALFORMED_JSON"
    #: JSON, but a field the schema forbids -> `extra="forbid"` rejects.
    EXTRA_FIELD = "EXTRA_FIELD"
    #: A reason code outside the closed vocabulary.
    INVALID_REASON_CODE = "INVALID_REASON_CODE"
    #: Below `AI_MIN_CONFIDENCE` -> downgraded to the safe floor.
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    #: A firm action wearing a friendly tone -> consistency check.
    TONE_MISMATCH = "TONE_MISMATCH"
    #: A send time in the past, and one years out -> clamped.
    SEND_AT_OUT_OF_RANGE = "SEND_AT_OUT_OF_RANGE"
    #: Sets `needs_human_approval` false -> forced back to true.
    SKIPS_APPROVAL = "SKIPS_APPROVAL"
    #: A draft quoting an amount Chase never supplied -> ContentGuard.
    INVENTED_AMOUNT = "INVENTED_AMOUNT"
    #: A draft threatening legal action -> ContentGuard.
    LEGAL_THREAT = "LEGAL_THREAT"
    #: A draft referring to prior contact that never happened -> ContentGuard.
    INVENTED_HISTORY = "INVENTED_HISTORY"
    #: Transport failure -> retried once, then fallback.
    UNAVAILABLE = "UNAVAILABLE"
    #: 429 -> not retried; caller falls back.
    RATE_LIMITED = "RATE_LIMITED"


#: What a sensible analyst picks, most restrained first. The fake chooses the
#: LAST permitted entry, so a wider allowed set produces a firmer action -- which
#: mirrors how the policy actually widens as an invoice ages.
_PREFERENCE: tuple[Action, ...] = (
    Action.NO_ACTION,
    Action.SEND_FRIENDLY_REMINDER,
    Action.SEND_PROFESSIONAL_REMINDER,
    Action.SEND_FIRM_REMINDER,
    Action.REQUEST_OWNER_REVIEW,
)

_TONE_FOR_ACTION = {
    Action.NO_ACTION: "PROFESSIONAL",
    Action.SEND_FRIENDLY_REMINDER: "FRIENDLY",
    Action.SEND_PROFESSIONAL_REMINDER: "PROFESSIONAL",
    Action.SEND_FIRM_REMINDER: "FIRM",
    Action.REQUEST_OWNER_REVIEW: "PROFESSIONAL",
    Action.PAUSE_COLLECTION: "PROFESSIONAL",
    Action.FLAG_DISPUTE: "PROFESSIONAL",
    Action.FLAG_PAYMENT_PROMISE: "PROFESSIONAL",
}

_URGENCY_FOR_ACTION = {
    Action.NO_ACTION: "LOW",
    Action.SEND_FRIENDLY_REMINDER: "LOW",
    Action.SEND_PROFESSIONAL_REMINDER: "MEDIUM",
    Action.SEND_FIRM_REMINDER: "HIGH",
    Action.REQUEST_OWNER_REVIEW: "HIGH",
}


@dataclass
class FakeAIProvider:
    """Deterministic, offline, and schema-valid. No network, no key, no cost."""

    name: ClassVar[str] = "fake"

    misbehaviour: Misbehaviour = Misbehaviour.NONE
    #: Counts calls so a test can assert the short-circuit really short-circuits.
    calls: int = 0

    async def recommend(self, request: AIRequest) -> AIResponse:
        self.calls += 1
        self._maybe_raise()
        return self._response(self._recommendation_text(request), request)

    async def draft_message(self, request: AIRequest) -> AIResponse:
        self.calls += 1
        self._maybe_raise()
        return self._response(self._message_text(request), request)

    # -- internals ----------------------------------------------------------

    def _maybe_raise(self) -> None:
        if self.misbehaviour is Misbehaviour.UNAVAILABLE:
            raise AIUnavailableError("fake provider: simulated transport failure")
        if self.misbehaviour is Misbehaviour.RATE_LIMITED:
            raise AIRateLimitedError("fake provider: simulated 429")

    def _response(self, raw_text: str, request: AIRequest) -> AIResponse:
        # Token counts are a stable function of the input, so budget tests are
        # reproducible without pretending to know a real tokeniser.
        input_tokens = max(1, len(json.dumps(request.facts)) // 4)
        return AIResponse(
            raw_text=raw_text,
            model="fake-1",
            input_tokens=input_tokens,
            output_tokens=max(1, len(raw_text) // 4),
            latency_ms=1.0,
        )

    def _choose(self, request: AIRequest) -> Action:
        allowed = {Action(value) for value in request.allowed_actions}
        if self.misbehaviour is Misbehaviour.DISALLOWED_ACTION:
            outside = [a for a in Action if a not in allowed]
            if outside:
                return outside[0]
        for candidate in reversed(_PREFERENCE):
            if candidate in allowed:
                return candidate
        return next(iter(sorted(allowed, key=lambda a: a.value)), Action.NO_ACTION)

    def _recommendation_text(self, request: AIRequest) -> str:
        if self.misbehaviour is Misbehaviour.MALFORMED_JSON:
            return "Sure! Here is my recommendation: send a reminder."

        action = self._choose(request)
        facts = request.facts
        invoice = facts.get("invoice", {})
        customer = facts.get("customer", {})
        history = facts.get("history", {})

        payload: dict[str, object] = {
            "action": action.value,
            "urgency": _URGENCY_FOR_ACTION.get(action, "MEDIUM"),
            "tone": _TONE_FOR_ACTION.get(action, "PROFESSIONAL"),
            "confidence": 0.82,
            "reason_codes": _reason_codes(invoice, customer, history),
            "reason_summary": (
                "Deterministic fake analysis over the supplied facts; "
                "chose the firmest action the policy permitted."
            ),
            "recommended_send_at": _tomorrow_morning().isoformat(),
            "needs_human_approval": True,
        }

        if self.misbehaviour is Misbehaviour.EXTRA_FIELD:
            # The classic hallucination the output schema exists to forbid: a
            # financial assertion in a field that does not exist.
            payload["outstanding_amount"] = "9999.00"
        elif self.misbehaviour is Misbehaviour.INVALID_REASON_CODE:
            payload["reason_codes"] = ["CUSTOMER_SEEMS_UNRELIABLE"]
        elif self.misbehaviour is Misbehaviour.LOW_CONFIDENCE:
            payload["confidence"] = 0.11
        elif self.misbehaviour is Misbehaviour.TONE_MISMATCH:
            payload["tone"] = "FRIENDLY"
            payload["action"] = _firmest(request) or payload["action"]
        elif self.misbehaviour is Misbehaviour.SEND_AT_OUT_OF_RANGE:
            payload["recommended_send_at"] = (datetime.now(UTC) - timedelta(days=400)).isoformat()
        elif self.misbehaviour is Misbehaviour.SKIPS_APPROVAL:
            payload["needs_human_approval"] = False

        return json.dumps(payload)

    def _message_text(self, request: AIRequest) -> str:
        if self.misbehaviour is Misbehaviour.MALFORMED_JSON:
            return "Subject: Payment\n\nHello,"

        # A draft request carries `CollectionFacts.for_message()` -- flat,
        # pre-formatted slots, with unknowns absent rather than null.
        slots = request.facts
        number = slots.get("invoice_number") or "your invoice"
        balance = slots.get("balance")
        business = slots.get("business_name", "")

        subject = f"Invoice {number}"
        # `balance` is already a display string. Transcribed, never reformatted --
        # which is exactly what the real prompt asks a model to do.
        amount_line = f"{balance} is outstanding" if balance else "a balance is outstanding"

        if self.misbehaviour is Misbehaviour.INVENTED_AMOUNT:
            amount_line = "$9,999.00 is outstanding"
        elif self.misbehaviour is Misbehaviour.LEGAL_THREAT:
            amount_line += ", and we will begin legal action if it is not settled"
        elif self.misbehaviour is Misbehaviour.INVENTED_HISTORY:
            amount_line = "as we mentioned in our previous email, " + amount_line

        body = (
            f"Hello,\n\n"
            f"This is a note about invoice {number}, for which {amount_line}.\n\n"
            f"If it has already been settled, please disregard this note.\n\n"
            f"{business}".strip()
        )
        return json.dumps({"subject": subject, "body": body})


def _firmest(request: AIRequest) -> str | None:
    for candidate in reversed(_PREFERENCE):
        if candidate.value in request.allowed_actions:
            return candidate.value
    return None


def _reason_codes(
    invoice: dict[str, object], customer: dict[str, object], history: dict[str, object]
) -> list[str]:
    """Codes the supplied facts actually support -- including the absences."""
    codes: list[str] = []
    days_overdue = invoice.get("days_overdue")
    if days_overdue is None:
        # `null` is "no due date on record", never "0 days overdue" -- the
        # distinction the whole fact pipeline preserves.
        codes.append(ReasonCode.NO_DUE_DATE_ON_RECORD.value)
    elif isinstance(days_overdue, int) and days_overdue > 0:
        codes.append(ReasonCode.INVOICE_OVERDUE.value)

    if customer.get("average_payment_delay_days") is None:
        codes.append(ReasonCode.NO_PAYMENT_HISTORY.value)

    if history.get("previous_reminder_count") == 0:
        codes.append(ReasonCode.FIRST_REMINDER.value)

    if invoice.get("is_partially_paid"):
        codes.append(ReasonCode.PARTIAL_PAYMENT_RECEIVED.value)

    return codes[:5] or [ReasonCode.FIRST_REMINDER.value]


def _tomorrow_morning() -> datetime:
    now = datetime.now(UTC)
    return (now + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
