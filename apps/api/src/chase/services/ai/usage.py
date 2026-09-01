"""``UsageMeter`` -- provider usage recorded durably, in its own transaction.

**Why this is not part of the recommendation transaction.** A provider call
spends real quota the instant it is made. If the row recording that spend lives
in the same transaction as the recommendation, then any later failure -- a
constraint violation, a draft error, a worker crash between the call and the
commit -- rolls the record back while the money stays spent. The ledger then
under-reports precisely when something went wrong, which is exactly when a
budget ceiling matters most.

That is not hypothetical: during live verification on 2026-09-01 a Gemini
recommendation call consumed 1,822 tokens, the surrounding transaction then
failed on an unrelated error, and the usage row vanished with it.

So metering commits **immediately, in a separate short transaction**, before the
caller does anything else. The recommendation transaction may still fail and
roll back; the usage record survives it, and the budget gate reads the truth.

This does not weaken isolation. The metering transaction is independent and
append-only -- ``ai_usage_events`` grants the application role ``INSERT`` and
``SELECT`` and nothing else -- so it cannot interfere with the decision
transaction, and the decision transaction cannot erase it.

**Exactly once.** One row per provider call, written by the metering wrapper at
the single point where calls are made (``MeteredAIProvider``). Nothing else in
the codebase writes to this table, so a call cannot be counted twice, and a call
cannot avoid being counted.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from chase.core.logging import get_logger
from chase.models.ai_usage import AIUsageEvent
from chase.providers.ai.base import AIResponse

log = get_logger(__name__)

#: A callable returning an organization-scoped session context manager.
#: ``sync_session_scope`` satisfies it; tests substitute their own.
SessionScope = Callable[[uuid.UUID], AbstractContextManager[Session]]


class UsageMeter:
    """Writes one ``ai_usage_events`` row per provider call, and commits it."""

    def __init__(self, session_scope: SessionScope) -> None:
        #: A factory, not a session. The meter must own its transaction rather
        #: than borrow the caller's -- borrowing is what made the record
        #: perishable in the first place.
        self._session_scope = session_scope

    def record(
        self,
        organization_id: uuid.UUID,
        *,
        operation: str,
        provider: str,
        model: str,
        prompt_version: str,
        response: AIResponse | None,
        succeeded: bool,
        error_type: str | None = None,
    ) -> None:
        """Record one call. Commits before returning.

        ``error_type`` is the exception class name and never its message: a
        provider error string can echo request content back, and this table is
        read in support contexts.

        A failure here is logged and swallowed. Metering must never be the
        reason a recommendation fails -- the call already happened, and losing
        the decision on top of losing the record would make things worse rather
        than better.
        """
        try:
            with self._session_scope(organization_id) as session:
                session.add(
                    AIUsageEvent(
                        organization_id=organization_id,
                        billing_period=billing_period(),
                        operation=operation,
                        provider=provider,
                        model=model,
                        prompt_version=prompt_version,
                        input_tokens=response.input_tokens if response else 0,
                        output_tokens=response.output_tokens if response else 0,
                        latency_ms=response.latency_ms if response else 0.0,
                        succeeded=succeeded,
                        error_type=error_type,
                    )
                )
                session.commit()
        except Exception as exc:  # see the docstring: metering must not fail a decision
            log.error(
                "ai.usage_record_failed",
                organization_id=str(organization_id),
                operation=operation,
                error_type=type(exc).__name__,
            )


def billing_period(moment: datetime | None = None) -> str:
    """``YYYY-MM`` in UTC.

    UTC rather than the organization's timezone deliberately: a budget period is
    an accounting boundary, not a business-day question, and one that moved with
    each tenant's timezone would make two organizations' periods incomparable.

    This is wall-clock on purpose. It records when a call really happened, which
    is history -- unlike decision arithmetic, which reads ``CollectionFacts``.
    """
    return (moment or datetime.now(UTC)).strftime("%Y-%m")
