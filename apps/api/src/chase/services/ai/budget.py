"""``BudgetGuard`` -- a hard ceiling on what one organization can spend, per period.

**Not a billing control.** During development the marginal cost is zero and this
still applies. It is a blast-radius control: an accidental regeneration loop
burns free-tier quota and hammers a third party exactly as it would burn a card,
and both should stop at a known ceiling (plan 8, A19).

**It reads; it does not write.** Usage rows are written by ``UsageMeter`` in
their own transaction, so a rolled-back recommendation cannot erase the spend
this gate is measuring. The gate and the meter share only the table.

**A hard gate, never a warning.** Over budget means the provider is not called
at all -- the invoice gets a policy-only recommendation carrying
``BUDGET_EXHAUSTED``, and the Action Center says so. There is no silent
degradation, because a user comparing a degraded recommendation against a normal
one has no way to tell them apart unless the system says which is which.

Two independent ceilings, because they bound different failures:

* the **monthly token budget** bounds total consumption, and
* the **hourly request rate** bounds a tight loop, which would otherwise burn a
  month's budget in an afternoon before the first ceiling noticed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from chase.core.logging import get_logger
from chase.models.ai_usage import AIUsageEvent
from chase.services.ai.usage import billing_period

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    """Whether a call may proceed, and the numbers behind the answer."""

    allowed: bool
    reason: str | None
    tokens_used: int
    tokens_limit: int
    requests_this_hour: int
    requests_limit: int

    @property
    def tokens_remaining(self) -> int:
        return max(0, self.tokens_limit - self.tokens_used)


class BudgetGuard:
    """Reads the usage ledger, decides, and records what a call consumed."""

    def __init__(
        self,
        session: Session,
        *,
        monthly_token_budget: int,
        hourly_request_limit: int,
    ) -> None:
        self._session = session
        self._monthly_tokens = monthly_token_budget
        self._hourly_requests = hourly_request_limit

    def check(self, organization_id: uuid.UUID) -> BudgetVerdict:
        """May this organization call a model right now?

        Counts **failed calls too**. A call that timed out still consumed quota
        at the provider, so a gate that counted only successes would relax
        precisely during the incident it exists to bound.
        """
        period = billing_period()
        now = datetime.now(UTC)
        hour_start = now.replace(minute=0, second=0, microsecond=0)

        tokens_used = int(
            self._session.execute(
                select(
                    func.coalesce(
                        func.sum(AIUsageEvent.input_tokens + AIUsageEvent.output_tokens), 0
                    )
                ).where(
                    AIUsageEvent.organization_id == organization_id,
                    AIUsageEvent.billing_period == period,
                )
            ).scalar_one()
        )

        requests_this_hour = int(
            self._session.execute(
                select(func.count())
                .select_from(AIUsageEvent)
                .where(
                    AIUsageEvent.organization_id == organization_id,
                    AIUsageEvent.created_at >= hour_start,
                )
            ).scalar_one()
        )

        reason: str | None = None
        if tokens_used >= self._monthly_tokens:
            reason = "monthly_token_budget_exhausted"
        elif requests_this_hour >= self._hourly_requests:
            reason = "hourly_request_limit_reached"

        if reason is not None:
            log.warning(
                "ai.budget_exhausted",
                organization_id=str(organization_id),
                reason=reason,
                tokens_used=tokens_used,
                tokens_limit=self._monthly_tokens,
                requests_this_hour=requests_this_hour,
            )

        return BudgetVerdict(
            allowed=reason is None,
            reason=reason,
            tokens_used=tokens_used,
            tokens_limit=self._monthly_tokens,
            requests_this_hour=requests_this_hour,
            requests_limit=self._hourly_requests,
        )


#: Re-exported so callers have one name for the period. The implementation
#: lives with the writer, in `services.ai.usage`.
__all__ = ["BudgetGuard", "BudgetVerdict", "billing_period"]
