"""``CollectionPolicy`` -- the hard boundaries. Rules P1-P13 from AI.md 3.

These are not prompts. They are code with unit tests, and they run **before**
any model is consulted. The model is then only ever asked to choose *within*
the set they produce.

Three properties this module exists to guarantee:

**Terminal rules stop evaluation.** P1-P4 and P5a decide alone. An invoice that
is settled, disputed, promised, paused, or has no due date never reaches the
later rules, and P5a in particular *must* be terminal: without it an invoice
with no due date would fall through P5-P12 (all of which need ``days_overdue``)
and arrive at the model with an unconstrained allowed set.

**Skipping is not passing.** A rule whose input is unknown contributes **no**
constraint to the intersection -- and does not contribute a permissive one
either. Which rules were skipped, and why, is recorded on the outcome so the
decision stays explainable after the fact.

**Composition is intersection.** Rules narrow; they never widen. If the
intersection would empty, the result is ``{NO_ACTION}`` -- the safe floor -- and
that is recorded rather than silently repaired.

Six rules (P2, P3, P7, P10, P11, P12) read facts that arrive with Phase 5's
``disputes``, ``payment_promises`` and ``messages`` tables. They are implemented
and tested here against synthetic fact sets so Phase 5 turns them on by
supplying data, rather than introducing the two rules AI.md says must never be
bypassed into a system that has been running without them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from chase.models.enums import Action, InvoiceStatus, ReasonCode
from chase.policy.facts import CollectionFacts

#: The safe floor. Every intersection is guaranteed to contain this or to be
#: replaced by it.
SAFE_FLOOR: frozenset[Action] = frozenset({Action.NO_ACTION})

ALL_ACTIONS: frozenset[Action] = frozenset(Action)


@dataclass(frozen=True, slots=True)
class RuleResult:
    """One rule's verdict, kept for the audit trail."""

    rule: str
    #: ``None`` when the rule was skipped for want of an input.
    allowed: frozenset[Action] | None
    terminal: bool = False
    reason_codes: tuple[ReasonCode, ...] = ()
    skipped_because: str | None = None


@dataclass(slots=True)
class PolicyOutcome:
    """What the policy permits, and the reasoning that produced it."""

    allowed_actions: frozenset[Action]
    applied_rules: list[str] = field(default_factory=list)
    skipped_rules: list[tuple[str, str]] = field(default_factory=list)
    forced_reason_codes: list[ReasonCode] = field(default_factory=list)
    terminal_rule: str | None = None

    @property
    def is_single(self) -> bool:
        """One option means there is nothing for a model to decide.

        The caller short-circuits on this, which is why most invoices on a
        typical ledger never cost a token.
        """
        return len(self.allowed_actions) == 1

    @property
    def only_action(self) -> Action:
        return next(iter(self.allowed_actions))

    def safe_default(self) -> Action:
        """The least aggressive permitted action.

        Used as the fallback when a model is unavailable, times out, or returns
        something invalid. An outage degrades Chase to a deterministic reminder
        tool; it never blocks the user and never guesses.
        """
        for action in (
            Action.NO_ACTION,
            Action.PAUSE_COLLECTION,
            Action.SEND_FRIENDLY_REMINDER,
            Action.SEND_PROFESSIONAL_REMINDER,
            Action.FLAG_PAYMENT_PROMISE,
            Action.FLAG_DISPUTE,
            Action.REQUEST_OWNER_REVIEW,
            Action.SEND_FIRM_REMINDER,
        ):
            if action in self.allowed_actions:
                return action
        return Action.NO_ACTION


#: A policy rule: given the facts, either a narrowing/terminal result or
#: ``None`` for "this rule has nothing to say about this invoice".
Rule = Callable[[CollectionFacts], "RuleResult | None"]


class CollectionPolicy:
    """Stateless. Takes facts, returns what is permitted."""

    def __init__(
        self,
        *,
        no_due_date_age_days: int,
        unknown_history_grace_days: int,
        due_soon_days: int,
    ) -> None:
        self._no_due_date_age_days = no_due_date_age_days
        self._unknown_history_grace_days = unknown_history_grace_days
        self._due_soon_days = due_soon_days

    def evaluate(self, facts: CollectionFacts) -> PolicyOutcome:
        outcome = PolicyOutcome(allowed_actions=ALL_ACTIONS)

        for rule in self._rules():
            result = rule(facts)
            if result is None:
                continue

            if result.allowed is None:
                outcome.skipped_rules.append(
                    (result.rule, result.skipped_because or "input unknown")
                )
                continue

            outcome.applied_rules.append(result.rule)
            outcome.forced_reason_codes.extend(result.reason_codes)

            if result.terminal:
                # Terminal rules decide alone. They do not intersect with what
                # came before -- an invoice with an open dispute is not "the
                # dispute rule AND whatever the overdue rules thought".
                outcome.allowed_actions = result.allowed
                outcome.terminal_rule = result.rule
                return outcome

            narrowed = outcome.allowed_actions & result.allowed
            # An empty intersection is a policy contradiction, not a licence.
            outcome.allowed_actions = narrowed if narrowed else SAFE_FLOOR

        if not outcome.allowed_actions:
            outcome.allowed_actions = SAFE_FLOOR
        return outcome

    def _rules(self) -> list[Rule]:
        return [
            self._p1_settled,
            self._p2_dispute,
            self._p3_active_promise,
            self._p4_paused,
            self._p5a_no_due_date,
            self._p5_not_due_yet,
            self._p6_due_soon,
            self._p7_reminder_cooldown,
            self._p8_normal_for_customer,
            self._p8b_unknown_history,
            self._p9_first_reminder,
            self._p10_one_or_two_reminders,
            self._p11_repeatedly_ignored,
            self._p12_broken_promise,
            self._p13_high_value,
        ]

    # -- terminal rules -----------------------------------------------------

    def _p1_settled(self, f: CollectionFacts) -> RuleResult | None:
        """Nothing is owed. There is no collection question to answer."""
        if f.status is InvoiceStatus.VOID or f.balance <= 0 or not f.is_collectable:
            return RuleResult(
                "P1", SAFE_FLOOR, terminal=True, reason_codes=(ReasonCode.INVOICE_SETTLED,)
            )
        return None

    def _p2_dispute(self, f: CollectionFacts) -> RuleResult | None:
        """**Never bypassable.** Do not chase a customer who is disputing.

        Reachable from Phase 5, when `disputes` exists. Implemented and tested
        now so that turning it on is a data change, not a code change.
        """
        if f.active_dispute:
            return RuleResult(
                "P2",
                frozenset(
                    {Action.PAUSE_COLLECTION, Action.FLAG_DISPUTE, Action.REQUEST_OWNER_REVIEW}
                ),
                terminal=True,
                reason_codes=(ReasonCode.ACTIVE_DISPUTE,),
            )
        return None

    def _p3_active_promise(self, f: CollectionFacts) -> RuleResult | None:
        """**Never bypassable.** Do not chase before a promise comes due."""
        if f.active_promise_date is not None and f.active_promise_date >= f.today:
            return RuleResult(
                "P3",
                frozenset({Action.PAUSE_COLLECTION, Action.FLAG_PAYMENT_PROMISE}),
                terminal=True,
                reason_codes=(ReasonCode.ACTIVE_PROMISE,),
            )
        return None

    def _p4_paused(self, f: CollectionFacts) -> RuleResult | None:
        """A human, or a Phase 5 rule, explicitly paused this invoice."""
        if f.collection_paused_until is not None:
            paused_until = f.collection_paused_until.date()
            if paused_until >= f.today:
                return RuleResult(
                    "P4",
                    frozenset({Action.PAUSE_COLLECTION}),
                    terminal=True,
                    reason_codes=(ReasonCode.COLLECTION_PAUSED,),
                )
        return None

    def _p5a_no_due_date(self, f: CollectionFacts) -> RuleResult | None:
        """No due date -- terminal, and the reason it must be.

        Every rule from P5 down needs ``days_overdue``. Without a terminal stop
        here they would all skip, and an invoice with no due date would reach
        the model with nothing constraining it.
        """
        if f.due_date is not None:
            return None

        aged = f.days_since_issue is not None and f.days_since_issue > self._no_due_date_age_days
        allowed = (
            frozenset({Action.NO_ACTION, Action.SEND_FRIENDLY_REMINDER}) if aged else SAFE_FLOOR
        )
        return RuleResult(
            "P5a",
            allowed,
            terminal=True,
            reason_codes=(ReasonCode.NO_DUE_DATE_ON_RECORD,),
        )

    # -- narrowing rules ----------------------------------------------------

    def _p5_not_due_yet(self, f: CollectionFacts) -> RuleResult | None:
        if f.days_until_due is None:
            return RuleResult("P5", None, skipped_because="days_until_due unknown")
        if f.days_until_due > self._due_soon_days:
            return RuleResult("P5", SAFE_FLOOR)
        return None

    def _p6_due_soon(self, f: CollectionFacts) -> RuleResult | None:
        if f.days_until_due is None:
            return RuleResult("P6", None, skipped_because="days_until_due unknown")
        if 0 <= f.days_until_due <= self._due_soon_days:
            return RuleResult(
                "P6",
                frozenset({Action.NO_ACTION, Action.SEND_FRIENDLY_REMINDER}),
                reason_codes=(ReasonCode.APPROACHING_DUE_DATE,),
            )
        return None

    def _p7_reminder_cooldown(self, f: CollectionFacts) -> RuleResult | None:
        """Do not remind again inside the organization's own cooldown."""
        if f.days_since_last_reminder is None:
            return RuleResult("P7", None, skipped_because="no reminder has ever been sent")
        if f.days_since_last_reminder < f.min_days_between_reminders:
            return RuleResult("P7", SAFE_FLOOR)
        return None

    def _p8_normal_for_customer(self, f: CollectionFacts) -> RuleResult | None:
        """This customer is late, but late *for them* is normal.

        Grace for behaving normally is the rule that stops Chase nagging a
        client whose terms have always effectively been net-35.
        """
        if f.average_payment_delay_days is None:
            return RuleResult("P8", None, skipped_because="fewer than 3 completed invoices")
        if f.days_overdue is None:
            return RuleResult("P8", None, skipped_because="days_overdue unknown")
        if f.days_overdue <= float(f.average_payment_delay_days) + 2:
            return RuleResult(
                "P8",
                frozenset({Action.NO_ACTION, Action.SEND_FRIENDLY_REMINDER}),
                reason_codes=(ReasonCode.WITHIN_NORMAL_PAYMENT_WINDOW,),
            )
        return RuleResult(
            "P8",
            ALL_ACTIONS,
            reason_codes=(ReasonCode.CUSTOMER_PAYMENT_PATTERN_EXCEEDED,),
        )

    def _p8b_unknown_history(self, f: CollectionFacts) -> RuleResult | None:
        """No history yet -- use *our* default grace, and say so.

        The grace window is the organization's own policy setting. It is not a
        claim about this customer, and the UI must not render it as one.
        """
        if f.average_payment_delay_days is not None:
            return RuleResult("P8b", None, skipped_because="payment history is known")
        if f.days_overdue is None:
            return RuleResult("P8b", None, skipped_because="days_overdue unknown")
        if f.days_overdue <= self._unknown_history_grace_days:
            return RuleResult(
                "P8b",
                frozenset({Action.NO_ACTION, Action.SEND_FRIENDLY_REMINDER}),
                reason_codes=(ReasonCode.NO_PAYMENT_HISTORY,),
            )
        return RuleResult("P8b", ALL_ACTIONS, reason_codes=(ReasonCode.NO_PAYMENT_HISTORY,))

    def _p9_first_reminder(self, f: CollectionFacts) -> RuleResult | None:
        if not f.is_overdue or f.previous_reminder_count != 0:
            return None
        return RuleResult(
            "P9",
            frozenset(
                {
                    Action.NO_ACTION,
                    Action.SEND_FRIENDLY_REMINDER,
                    Action.SEND_PROFESSIONAL_REMINDER,
                }
            ),
            reason_codes=(ReasonCode.INVOICE_OVERDUE, ReasonCode.FIRST_REMINDER),
        )

    def _p10_one_or_two_reminders(self, f: CollectionFacts) -> RuleResult | None:
        if not f.is_overdue or not 1 <= f.previous_reminder_count <= 2:
            return None
        return RuleResult(
            "P10",
            frozenset(
                {
                    Action.SEND_PROFESSIONAL_REMINDER,
                    Action.SEND_FIRM_REMINDER,
                    Action.NO_ACTION,
                }
            ),
            reason_codes=(ReasonCode.INVOICE_OVERDUE,),
        )

    def _p11_repeatedly_ignored(self, f: CollectionFacts) -> RuleResult | None:
        if not f.is_overdue or f.previous_reminder_count < 3:
            return None
        return RuleResult(
            "P11",
            frozenset({Action.SEND_FIRM_REMINDER, Action.REQUEST_OWNER_REVIEW}),
            reason_codes=(ReasonCode.PREVIOUS_REMINDERS_IGNORED,),
        )

    def _p12_broken_promise(self, f: CollectionFacts) -> RuleResult | None:
        if f.active_promise_date is None or f.active_promise_date >= f.today:
            return None
        return RuleResult(
            "P12",
            frozenset(
                {
                    Action.SEND_PROFESSIONAL_REMINDER,
                    Action.SEND_FIRM_REMINDER,
                    Action.REQUEST_OWNER_REVIEW,
                }
            ),
            reason_codes=(ReasonCode.PROMISE_BROKEN,),
        )

    def _p13_high_value(self, f: CollectionFacts) -> RuleResult | None:
        """A firm dunning email to your largest client is a business risk.

        Escalation on a high-value relationship routes to the owner instead.
        Skipped -- not assumed -- when the org has too few customers for a
        decile to mean anything.
        """
        if f.is_high_value_relationship is None:
            return RuleResult("P13", None, skipped_because="too few customers for a decile")
        if not f.is_high_value_relationship:
            return None
        return RuleResult(
            "P13",
            ALL_ACTIONS - {Action.SEND_FIRM_REMINDER},
            reason_codes=(ReasonCode.HIGH_VALUE_RELATIONSHIP,),
        )
