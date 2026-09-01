"""Native PostgreSQL enum types (DATA_MODEL 1).

Native ``ENUM`` rather than a check constraint or a lookup table, because adding
a value then requires a migration -- and for a state machine that friction is the
point. A ``TEXT`` column accepts ``'aproved'`` and finds out in production.

Values are ``SCREAMING_SNAKE`` and match the specification exactly, so the API,
the database, and (from Phase 4) the AI output schema all speak one vocabulary
with no translation layer to get wrong.

Only the enums Phase 1 actually needs are created here, with one deliberate
exception: ``WebhookProvider`` is created with **all four** values even though
only ``CLERK`` is used before Phase 2. An enum value is not a table -- adding one
later requires a standalone non-transactional migration (``ALTER TYPE ... ADD
VALUE`` cannot be used in the same transaction that adds it), and there is no
benefit to paying that three more times (plan C11).
"""

from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Enum as SAEnum


class MemberRole(StrEnum):
    """Authorization roles (API 1.4). Ordering below is significant."""

    OWNER = "OWNER"
    ADMIN = "ADMIN"
    MEMBER = "MEMBER"


# Rank for `require_role` comparisons. A dict rather than an IntEnum because the
# database column must store the name, not an integer whose meaning would drift
# the moment a role is inserted in the middle.
ROLE_RANK: dict[MemberRole, int] = {
    MemberRole.MEMBER: 0,
    MemberRole.ADMIN: 1,
    MemberRole.OWNER: 2,
}


class ActorType(StrEnum):
    """Who performed an audited action."""

    USER = "USER"
    SYSTEM = "SYSTEM"
    WEBHOOK = "WEBHOOK"


class OrgTone(StrEnum):
    FRIENDLY = "FRIENDLY"
    PROFESSIONAL = "PROFESSIONAL"
    FIRM = "FIRM"


class ApprovalMode(StrEnum):
    """``AUTO`` exists only so the auto-send machinery has somewhere to live.

    A ``CHECK (approval_mode = 'MANUAL')`` constraint is added in V1 and removed
    by the migration that ships auto-send, which makes accidental enablement a
    database error rather than a support incident (DATA_MODEL 4.1).
    """

    MANUAL = "MANUAL"
    AUTO = "AUTO"


class WebhookProvider(StrEnum):
    CLERK = "CLERK"
    QUICKBOOKS = "QUICKBOOKS"
    GMAIL = "GMAIL"
    STRIPE = "STRIPE"


class WebhookStatus(StrEnum):
    RECEIVED = "RECEIVED"
    PROCESSED = "PROCESSED"
    FAILED = "FAILED"
    IGNORED = "IGNORED"


# --- Phase 2: accounting integration ----------------------------------------


class AccountingProviderName(StrEnum):
    """``XERO`` is reserved, not implemented.

    The value exists so a second adapter needs no ``ALTER TYPE`` migration --
    the same reasoning that created all four webhook providers in Phase 1 (C11).
    No Xero code is written in V1.
    """

    QUICKBOOKS = "QUICKBOOKS"
    XERO = "XERO"


class ConnectionStatus(StrEnum):
    """``EXPIRED`` and ``ERROR`` are distinct on purpose.

    EXPIRED means the credential died and the user must reconnect. ERROR means
    the provider is failing and we backed off. Collapsing them would tell a user
    to re-authorise when the real problem was a provider outage.
    """

    CONNECTED = "CONNECTED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    ERROR = "ERROR"
    DISCONNECTED = "DISCONNECTED"


class InvoiceStatus(StrEnum):
    """Provider payment state ONLY.

    There is deliberately no ``OVERDUE`` member. Overdue-ness is derived per
    request in the organization's timezone (DATA_MODEL 4.4); storing it would
    create a column that is wrong every night between a due date passing and the
    next job run, and a second source of truth about money.
    """

    DRAFT = "DRAFT"
    OPEN = "OPEN"
    PARTIALLY_PAID = "PARTIALLY_PAID"
    PAID = "PAID"
    VOID = "VOID"


class SyncScope(StrEnum):
    """``MESSAGES`` is reserved for Phase 5's email sync."""

    FULL = "FULL"
    CUSTOMERS = "CUSTOMERS"
    INVOICES = "INVOICES"
    PAYMENTS = "PAYMENTS"
    MESSAGES = "MESSAGES"


class SyncStatus(StrEnum):
    """``PARTIAL`` is the difference between "retry the rest" and "start over".

    A run that fetched some pages and then hit a 429 has done real, checkpointed
    work. Calling that FAILED would throw it away.
    """

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


def pg_enum(enum_class: type[StrEnum], name: str) -> SAEnum:
    """Build a native PG enum that stores the *value*, not the Python name.

    ``values_callable`` matters: without it SQLAlchemy persists ``MemberRole.OWNER``
    by its member name. Those happen to be identical here, and would stop being
    identical the first time someone writes ``PAST_DUE = "past_due"``. Being
    explicit costs one argument and removes a whole class of surprise.
    """
    return SAEnum(
        enum_class,
        name=name,
        native_enum=True,
        create_type=False,
        values_callable=lambda enum: [member.value for member in enum],
    )


# ---------------------------------------------------------------------------
# Phase 4 — collection intelligence
# ---------------------------------------------------------------------------


class Action(StrEnum):
    """The complete, closed vocabulary of collection actions (AI.md 3).

    All eight are declared even though Phase 4 can only *reach* five: the
    vocabulary is the contract, and the validator rejects any action the policy
    did not allow. An unreachable action arriving from a model is therefore a
    logged violation rather than an accepted answer.

    ``SEND_FIRM_REMINDER``, ``FLAG_DISPUTE`` and ``FLAG_PAYMENT_PROMISE`` are
    granted only by rules P10-P12 and P2-P3, which read tables that arrive in
    Phase 5.
    """

    NO_ACTION = "NO_ACTION"
    SEND_FRIENDLY_REMINDER = "SEND_FRIENDLY_REMINDER"
    SEND_PROFESSIONAL_REMINDER = "SEND_PROFESSIONAL_REMINDER"
    SEND_FIRM_REMINDER = "SEND_FIRM_REMINDER"
    PAUSE_COLLECTION = "PAUSE_COLLECTION"
    FLAG_DISPUTE = "FLAG_DISPUTE"
    FLAG_PAYMENT_PROMISE = "FLAG_PAYMENT_PROMISE"
    REQUEST_OWNER_REVIEW = "REQUEST_OWNER_REVIEW"


#: Actions that put a message in front of a customer. Used by the message
#: generator and by the UI to decide whether a draft is even relevant.
SENDING_ACTIONS = frozenset(
    {
        Action.SEND_FRIENDLY_REMINDER,
        Action.SEND_PROFESSIONAL_REMINDER,
        Action.SEND_FIRM_REMINDER,
    }
)


class ReasonCode(StrEnum):
    """Machine-readable justification. Closed by design.

    Reason codes drive UI copy and analytics, so free text is rejected. Two of
    these exist specifically so a recommendation driven by an *absent* fact can
    say so out loud rather than borrowing a code that asserts something untrue:
    ``NO_DUE_DATE_ON_RECORD`` and ``NO_PAYMENT_HISTORY``.
    """

    INVOICE_OVERDUE = "INVOICE_OVERDUE"
    APPROACHING_DUE_DATE = "APPROACHING_DUE_DATE"
    FIRST_REMINDER = "FIRST_REMINDER"
    PREVIOUS_REMINDERS_IGNORED = "PREVIOUS_REMINDERS_IGNORED"
    WITHIN_NORMAL_PAYMENT_WINDOW = "WITHIN_NORMAL_PAYMENT_WINDOW"
    CUSTOMER_PAYMENT_PATTERN_EXCEEDED = "CUSTOMER_PAYMENT_PATTERN_EXCEEDED"
    HIGH_VALUE_RELATIONSHIP = "HIGH_VALUE_RELATIONSHIP"
    PARTIAL_PAYMENT_RECEIVED = "PARTIAL_PAYMENT_RECEIVED"
    PROMISE_BROKEN = "PROMISE_BROKEN"
    ACTIVE_DISPUTE = "ACTIVE_DISPUTE"
    ACTIVE_PROMISE = "ACTIVE_PROMISE"
    COLLECTION_PAUSED = "COLLECTION_PAUSED"
    NO_DUE_DATE_ON_RECORD = "NO_DUE_DATE_ON_RECORD"
    NO_PAYMENT_HISTORY = "NO_PAYMENT_HISTORY"
    INVOICE_SETTLED = "INVOICE_SETTLED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    ANALYSIS_UNAVAILABLE = "ANALYSIS_UNAVAILABLE"


class Urgency(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class RecommendationSource(StrEnum):
    """Whether a model was involved.

    Surfaced in the UI: a user approving a message is entitled to know whether
    anything reasoned about it, or whether the policy alone decided.
    """

    POLICY_ONLY = "POLICY_ONLY"
    LLM = "LLM"


class RecommendationStatus(StrEnum):
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    SKIPPED = "SKIPPED"
    DISMISSED = "DISMISSED"
    SUPERSEDED = "SUPERSEDED"
    EXPIRED = "EXPIRED"


class GuardOutcome(StrEnum):
    """Where the draft the user is about to read actually came from.

    Shown in the UI. Approving a deterministic template while believing it was
    tailored to the customer is a small deception, and this is what prevents it.
    """

    PASSED = "PASSED"
    REGENERATED = "REGENERATED"
    TEMPLATE_FALLBACK = "TEMPLATE_FALLBACK"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class CollectionActionStatus(StrEnum):
    """Phase 4 reaches ``APPROVED`` and stops. Phase 5 owns the rest."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    SENDING = "SENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CANCELED = "CANCELED"
