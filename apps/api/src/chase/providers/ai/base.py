"""The ``AIProvider`` seam, and the schemas that cross it.

Domain code depends on this module and never on a concrete adapter --
``tools/lint_provider_imports.py`` fails the build otherwise. That rule is what
makes "the provider is replaceable" a testable property rather than a hope:
Phase 4 ships Gemini and a fake, and production later swaps in OpenAI by
implementing this protocol and changing one setting.

**The output schema is the primary safety control.** There is no amount, no
date-of-invoice, no customer identity, and no invoice status field anywhere in
``RecommendationOutput``. The model is not *validated into* honesty about money
-- it is **structurally unable to assert a financial fact**. That is stronger
than any check could be, because there is no field in which to put the lie.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from chase.models.enums import Action, ReasonCode

# ---------------------------------------------------------------------------
# What crosses the seam
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AIRequest:
    """One decision's worth of input.

    ``facts`` is already minimised by ``CollectionFacts.for_model()`` -- no
    identifiers, no other customers, no other invoices.

    ``organization_id`` is metadata, **not** part of what is sent: the adapter
    serialises ``facts`` alone. It is required so that no provider call can be
    constructed without naming the budget it spends, which is what makes usage
    metering impossible to bypass rather than merely conventional.
    """

    #: Whose budget this call draws on. Never transmitted.
    organization_id: uuid.UUID
    prompt_version: str
    system_prompt: str
    facts: dict[str, Any]
    allowed_actions: list[str]
    max_tokens: int


@dataclass(frozen=True, slots=True)
class AIResponse:
    """Raw provider output plus the accounting we need for budgets and logs."""

    raw_text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: float

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class RecommendationOutput(BaseModel):
    """Strict. ``extra="forbid"`` so an invented field is a parse failure.

    Note what is absent: amount, balance, currency, due date, customer name,
    invoice status. The model cannot state a financial fact because there is
    nowhere to state it.

    ``needs_human_approval`` is present but **not authoritative**: the validator
    forces it true unconditionally. It is kept in the schema for observability --
    a model attempting to lower the review bar is worth measuring across prompt
    versions -- and its description says so, so the model is not misled into
    thinking the field does something.
    """

    model_config = ConfigDict(extra="forbid")

    action: Action
    urgency: Literal["LOW", "MEDIUM", "HIGH"]
    tone: Literal["FRIENDLY", "PROFESSIONAL", "FIRM"]
    confidence: float = Field(ge=0.0, le=1.0)
    reason_codes: list[ReasonCode] = Field(min_length=1, max_length=5)
    reason_summary: str = Field(max_length=280)
    recommended_send_at: datetime
    #: **Advisory only.** This description travels into the JSON schema the
    #: provider receives, so the model is told plainly that the field cannot
    #: lower the bar -- a model that returned ``false`` here was overridden and
    #: the attempt logged, which is the behaviour this text exists to prevent.
    needs_human_approval: bool = Field(
        description=(
            "Advisory and observability-only. Chase always requires human "
            "approval before anything reaches a customer, and this field can "
            "never reduce that. Setting it false has no effect and is recorded "
            "as a policy violation. Set it true; use it only to signal that a "
            "decision deserves MORE scrutiny than usual."
        )
    )


class GeneratedEmail(BaseModel):
    """The draft. Subject and body only -- no metadata the model could invent."""

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(max_length=120)
    body: str = Field(max_length=2000)


# ---------------------------------------------------------------------------
# Errors the service layer distinguishes
# ---------------------------------------------------------------------------


class AIProviderError(Exception):
    """Base for adapter failures the recommendation service must classify."""


class AIUnavailableError(AIProviderError):
    """Timeout, 5xx, or transport failure. Retryable once, then fall back."""


class AIRateLimitedError(AIProviderError):
    """429. Not retried within the request -- the caller falls back."""


class AIAuthError(AIProviderError):
    """Bad or missing key. Never retried; the configuration is wrong."""


# ---------------------------------------------------------------------------
# The protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class AIProvider(Protocol):
    """Services depend on this. They never import a concrete adapter."""

    name: ClassVar[str]

    async def recommend(self, request: AIRequest) -> AIResponse: ...

    async def draft_message(self, request: AIRequest) -> AIResponse: ...
