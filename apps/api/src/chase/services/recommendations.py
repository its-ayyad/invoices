"""``RecommendationService`` -- the pipeline, and the decisions about when not to run it.

The order of the steps below is the safety argument of the whole phase, so it is
worth stating plainly:

1. **Facts** are built from the database. Deterministic, no model.
2. **Policy** decides what is permissible. Deterministic, no model, and it runs
   *before* any provider call -- so a model never sees a decision it could not
   have been allowed to make anyway.
3. **Short-circuit.** When the policy leaves exactly one option there is nothing
   to decide, so no provider is called and no tokens are spent. On a typical
   ledger this is most invoices.
4. **Budget.** Over the ceiling, the answer is policy-only with
   ``BUDGET_EXHAUSTED`` -- stated, never silent.
5. **Model**, fenced to the allowed set.
6. **Validator**, which is where "the LLM proposes, the policy engine disposes"
   stops being a slogan.
7. **Draft + ContentGuard**, then persistence.

**Supersession happens in the same transaction as insertion.** A partial unique
index permits one ``PENDING_REVIEW`` recommendation per invoice, so the previous
one is marked ``SUPERSEDED`` and pointed at its replacement before the new row
lands. A retried worker therefore cannot double the Action Center.

**Regeneration is gated on ``fact_hash``.** Cosmetic movement -- a re-sync that
changed nothing, a phone number, a new ``last_synced_at`` -- must not cost a
model call. Only a material change to the decision inputs does.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from chase.config import Settings, get_settings
from chase.core.ids import new_id
from chase.core.logging import get_logger
from chase.db.session import sync_session_scope
from chase.models.ai_recommendation import AIRecommendation
from chase.models.enums import (
    SENDING_ACTIONS,
    GuardOutcome,
    OrgTone,
    ReasonCode,
    RecommendationSource,
    RecommendationStatus,
)
from chase.policy.collection import CollectionPolicy, PolicyOutcome
from chase.policy.facts import CollectionFacts
from chase.providers.ai.base import AIProvider, AIProviderError, AIRequest
from chase.providers.ai.registry import get_ai_provider
from chase.services.ai.budget import BudgetGuard
from chase.services.ai.guard import ContentGuard
from chase.services.ai.messages import MessageGenerator, load_prompt
from chase.services.ai.usage import UsageMeter
from chase.services.ai.validator import OutputValidator, ValidatedRecommendation
from chase.services.facts import FactBuilder

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class GenerationResult:
    """What happened, in terms a caller and a log line both need."""

    recommendation_id: uuid.UUID | None
    action: str
    source: RecommendationSource
    #: True when the policy left one option and no provider was called.
    short_circuited: bool
    #: True when the budget gate declined the call.
    budget_blocked: bool
    reused_existing: bool
    guard_outcome: GuardOutcome
    violations: list[str]


class RecommendationService:
    """Orchestrates. Owns no rules of its own -- every rule lives in a collaborator."""

    def __init__(
        self,
        session: Session,
        *,
        provider: AIProvider | None,
        policy: CollectionPolicy,
        validator: OutputValidator,
        budget: BudgetGuard,
        messages: MessageGenerator,
        prompt_version: str,
        max_tokens: int,
    ) -> None:
        self._session = session
        self._provider = provider
        self._policy = policy
        self._validator = validator
        self._budget = budget
        self._messages = messages
        #: The RECOMMENDATION prompt's version. The message generator carries
        #: its own; the two version independently.
        self._prompt_version = prompt_version
        self._max_tokens = max_tokens
        self._facts = FactBuilder(session)
        self._guard = ContentGuard()

    async def generate(
        self,
        organization_id: uuid.UUID,
        invoice_id: uuid.UUID,
        *,
        force: bool = False,
    ) -> GenerationResult | None:
        """Produce a recommendation for one invoice, or explain why not.

        Returns ``None`` when the invoice no longer exists. ``force`` bypasses
        the ``fact_hash`` gate for an explicit user-initiated regeneration; it
        does **not** bypass the budget, which is the point of a ceiling.
        """
        facts = self._facts.build(organization_id, invoice_id)
        if facts is None:
            return None

        fact_hash = facts.fact_hash()
        if not force:
            existing = self._live_recommendation(organization_id, invoice_id)
            if existing is not None and existing.fact_hash == fact_hash:
                # Nothing material changed. Re-deciding would cost a call and
                # produce the same answer.
                return GenerationResult(
                    recommendation_id=existing.id,
                    action=existing.action.value,
                    source=existing.source,
                    short_circuited=False,
                    budget_blocked=False,
                    reused_existing=True,
                    guard_outcome=existing.guard_outcome,
                    violations=[],
                )

        outcome = self._policy.evaluate(facts)

        # -- 3. Short-circuit: one option is not a decision ------------------
        if outcome.is_single:
            validated = _policy_only(outcome, facts)
            row = await self._persist(
                facts, outcome, validated, source=RecommendationSource.POLICY_ONLY
            )
            return GenerationResult(
                recommendation_id=row.id,
                action=validated.action.value,
                source=RecommendationSource.POLICY_ONLY,
                short_circuited=True,
                budget_blocked=False,
                reused_existing=False,
                guard_outcome=row.guard_outcome,
                violations=[],
            )

        # -- 4. Budget: a hard gate, stated out loud -------------------------
        if self._provider is None:
            validated = _policy_only(outcome, facts, extra_code=ReasonCode.ANALYSIS_UNAVAILABLE)
            row = await self._persist(
                facts, outcome, validated, source=RecommendationSource.POLICY_ONLY
            )
            return GenerationResult(
                row.id,
                validated.action.value,
                RecommendationSource.POLICY_ONLY,
                False,
                False,
                False,
                row.guard_outcome,
                ["ai_unavailable"],
            )

        verdict = self._budget.check(organization_id)
        if not verdict.allowed:
            validated = _policy_only(outcome, facts, extra_code=ReasonCode.BUDGET_EXHAUSTED)
            row = await self._persist(
                facts, outcome, validated, source=RecommendationSource.POLICY_ONLY
            )
            return GenerationResult(
                recommendation_id=row.id,
                action=validated.action.value,
                source=RecommendationSource.POLICY_ONLY,
                short_circuited=False,
                budget_blocked=True,
                reused_existing=False,
                guard_outcome=row.guard_outcome,
                violations=[verdict.reason or "budget_exhausted"],
            )

        # -- 5. The model, fenced to the allowed set -------------------------
        allowed = sorted(action.value for action in outcome.allowed_actions)
        request = AIRequest(
            organization_id=organization_id,
            prompt_version=self._prompt_version,
            system_prompt=load_prompt("recommendation", self._prompt_version),
            facts=facts.for_model(allowed),
            allowed_actions=allowed,
            max_tokens=self._max_tokens,
        )

        raw_text: str | None = None
        model_name: str | None = None
        try:
            response = await self._provider.recommend(request)
            raw_text = response.raw_text
            model_name = response.model
        except AIProviderError as exc:
            # Usage for both outcomes is recorded by `MeteredAIProvider`, in its
            # own committed transaction -- so it survives this method failing
            # afterwards, which is exactly what happened on 2026-09-01.
            log.warning(
                "ai.recommend_failed",
                error_type=type(exc).__name__,
                organization_id=str(organization_id),
                invoice_id=str(invoice_id),
            )

        # -- 6. Validation ---------------------------------------------------
        if raw_text is None:
            validated = _policy_only(outcome, facts, extra_code=ReasonCode.ANALYSIS_UNAVAILABLE)
            source = RecommendationSource.POLICY_ONLY
        else:
            validated = self._validator.validate(raw_text, outcome, facts)
            source = (
                RecommendationSource.POLICY_ONLY
                if validated.used_fallback
                else RecommendationSource.LLM
            )

        row = await self._persist(facts, outcome, validated, source=source, model=model_name)
        return GenerationResult(
            recommendation_id=row.id,
            action=validated.action.value,
            source=source,
            short_circuited=False,
            budget_blocked=False,
            reused_existing=False,
            guard_outcome=row.guard_outcome,
            violations=validated.violations,
        )

    # -- persistence --------------------------------------------------------

    async def _persist(
        self,
        facts: CollectionFacts,
        outcome: PolicyOutcome,
        validated: ValidatedRecommendation,
        *,
        source: RecommendationSource,
        model: str | None = None,
    ) -> AIRecommendation:
        """Draft if the action sends, supersede the previous, then insert.

        Supersession and insertion share a transaction because the partial
        unique index would otherwise reject the insert -- which is the index
        doing its job, and the reason a retried worker cannot double the feed.
        """
        subject: str | None = None
        body: str | None = None
        guard_outcome = GuardOutcome.NOT_APPLICABLE
        guard_violations: list[str] = []

        if validated.action in SENDING_ACTIONS:
            draft = await self._messages.draft(
                facts, action=validated.action.value, tone=validated.tone
            )
            subject, body = draft.subject, draft.body
            guard_outcome = draft.outcome
            guard_violations = draft.violations
            # Draft-call usage is metered by the provider wrapper too; nothing
            # to record here. One writer, one row per call, no double count.

        # The id is generated here rather than left to the column default,
        # because supersession has to point the OLD row at this one before this
        # one is flushed -- and a column default is not assigned until flush.
        recommendation_id = new_id()

        row = AIRecommendation(
            id=recommendation_id,
            organization_id=facts.organization_id,
            invoice_id=facts.invoice_id,
            customer_id=facts.customer_id,
            action=validated.action,
            urgency=validated.urgency,
            tone=_as_tone(validated.tone),
            confidence=validated.confidence,
            reason_codes=[code.value for code in validated.reason_codes],
            reason_summary=validated.reason_summary,
            recommended_send_at=validated.recommended_send_at,
            source=source,
            # Whatever actually answered, reported by the response itself --
            # never inferred from configuration, which can have changed since.
            model=None if source is RecommendationSource.POLICY_ONLY else model,
            prompt_version=(
                None if source is RecommendationSource.POLICY_ONLY else self._prompt_version
            ),
            facts=facts.for_model(sorted(a.value for a in outcome.allowed_actions)),
            fact_hash=facts.fact_hash(),
            allowed_actions=sorted(action.value for action in outcome.allowed_actions),
            applied_rules=list(outcome.applied_rules),
            skipped_rules=[f"{rule}: {reason}" for rule, reason in outcome.skipped_rules],
            draft_subject=subject,
            draft_body=body,
            guard_outcome=guard_outcome,
            guard_violations=guard_violations,
            status=RecommendationStatus.PENDING_REVIEW,
        )

        # Order matters, and the two constraints pull in opposite directions:
        # the partial unique index needs the previous row out of PENDING_REVIEW
        # *before* this one is inserted, while the self-referencing foreign key
        # needs this row to exist *before* anything points at it. So: retire the
        # old row, insert the new one, then link them -- all in one transaction,
        # which is what makes a retried worker unable to double the feed.
        previous_id = self._retire_live(facts.organization_id, facts.invoice_id)
        self._session.add(row)
        self._session.flush()
        if previous_id is not None:
            self._link_supersession(
                facts.organization_id, previous_id, replacement_id=recommendation_id
            )
        return row

    def _live_recommendation(
        self, organization_id: uuid.UUID, invoice_id: uuid.UUID
    ) -> AIRecommendation | None:
        return self._session.execute(
            select(AIRecommendation).where(
                AIRecommendation.organization_id == organization_id,
                AIRecommendation.invoice_id == invoice_id,
                AIRecommendation.status == RecommendationStatus.PENDING_REVIEW,
            )
        ).scalar_one_or_none()

    def _retire_live(self, organization_id: uuid.UUID, invoice_id: uuid.UUID) -> uuid.UUID | None:
        """Move the current live recommendation aside, returning which it was."""
        previous = self._live_recommendation(organization_id, invoice_id)
        if previous is None:
            return None

        previous_id = previous.id
        self._session.execute(
            update(AIRecommendation)
            .where(AIRecommendation.id == previous_id)
            .values(
                status=RecommendationStatus.SUPERSEDED,
                resolved_at=datetime.now(UTC),
            )
        )
        self._session.expire(previous)
        return previous_id

    def _link_supersession(
        self, organization_id: uuid.UUID, previous_id: uuid.UUID, *, replacement_id: uuid.UUID
    ) -> None:
        """Point the retired row at its replacement, once that row exists."""
        self._session.execute(
            update(AIRecommendation)
            .where(
                AIRecommendation.organization_id == organization_id,
                AIRecommendation.id == previous_id,
            )
            .values(superseded_by_id=replacement_id)
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _policy_only(
    outcome: PolicyOutcome, facts: CollectionFacts, *, extra_code: ReasonCode | None = None
) -> ValidatedRecommendation:
    """The deterministic answer, used whenever no model contributed.

    Confidence is ``1.0``, not ``0``: the policy is *certain* about what it
    permits. That is the opposite of the validator's fallback, where confidence
    is zero because a model's answer was discarded.
    """
    codes = list(outcome.forced_reason_codes)
    if extra_code is not None and extra_code not in codes:
        codes.append(extra_code)
    if not codes:
        codes = [_default_code(facts)]

    action = outcome.only_action if outcome.is_single else outcome.safe_default()
    return ValidatedRecommendation(
        action=action,
        urgency="LOW" if action not in SENDING_ACTIONS else "MEDIUM",
        tone=facts.org_default_tone,
        confidence=Decimal("1.000"),
        reason_codes=codes[:5],
        reason_summary=_policy_summary(outcome, extra_code),
        # Decision arithmetic -> the facts' logical clock. (`resolved_at` in
        # `_retire_live` stays on the wall clock: it records when a write
        # actually happened, which is history, not a decision.)
        recommended_send_at=facts.as_of if action in SENDING_ACTIONS else None,
        needs_human_approval=True,
        used_fallback=False,
        violations=[],
    )


def _policy_summary(outcome: PolicyOutcome, extra_code: ReasonCode | None) -> str:
    if extra_code is ReasonCode.BUDGET_EXHAUSTED:
        return (
            "The monthly AI budget for this organization is exhausted, so this "
            "recommendation comes from the deterministic policy alone."
        )
    if extra_code is ReasonCode.ANALYSIS_UNAVAILABLE:
        return (
            "No model analysis was available, so this recommendation comes from "
            "the deterministic policy alone."
        )
    if outcome.terminal_rule:
        return f"Rule {outcome.terminal_rule} settled this invoice on its own."
    return "The deterministic policy permitted exactly one action, so no analysis was needed."


def _default_code(facts: CollectionFacts) -> ReasonCode:
    """A code the facts support, for a policy-only answer with no forced code."""
    if not facts.is_collectable:
        return ReasonCode.INVOICE_SETTLED
    if facts.due_date is None:
        return ReasonCode.NO_DUE_DATE_ON_RECORD
    if facts.is_overdue:
        return ReasonCode.INVOICE_OVERDUE
    if not facts.has_payment_history:
        return ReasonCode.NO_PAYMENT_HISTORY
    return ReasonCode.WITHIN_NORMAL_PAYMENT_WINDOW


def _as_tone(value: str) -> OrgTone:
    try:
        return OrgTone(value)
    except ValueError:
        return OrgTone.PROFESSIONAL


def build_recommendation_service(
    session: Session, settings: Settings | None = None
) -> RecommendationService:
    """Assemble the pipeline from configuration.

    One constructor, used by the API route and the worker alike, so the two can
    never disagree about which policy thresholds or which prompt version are in
    force. The provider comes from the registry and may legitimately be
    ``None`` -- AI off is a configuration, and the service degrades to
    policy-only rather than failing.
    """
    settings = settings or get_settings()

    # One meter, one provider instance, shared by the service and the message
    # generator. Previously each resolved its own provider, which meant two
    # objects and two places to forget to meter.
    meter = UsageMeter(sync_session_scope)
    provider = get_ai_provider(settings, meter=meter)

    return RecommendationService(
        session,
        provider=provider,
        policy=CollectionPolicy(
            no_due_date_age_days=settings.collection_no_due_date_age_days,
            unknown_history_grace_days=settings.collection_unknown_history_grace_days,
            due_soon_days=settings.collection_due_soon_days,
        ),
        validator=OutputValidator(min_confidence=settings.ai_min_confidence),
        budget=BudgetGuard(
            session,
            monthly_token_budget=settings.ai_monthly_token_budget_per_org,
            hourly_request_limit=settings.rate_limit_ai_per_hour,
        ),
        messages=MessageGenerator(
            provider,
            guard=ContentGuard(),
            prompt_version=settings.ai_message_prompt_version,
            max_tokens=settings.ai_max_tokens,
        ),
        prompt_version=settings.ai_recommendation_prompt_version,
        max_tokens=settings.ai_max_tokens,
    )
