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
