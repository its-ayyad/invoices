"""The six Phase 1 tables, and nothing else.

Importing every model here is what gives Alembic autogenerate a complete
``Base.metadata`` -- a model that is never imported is invisible to it, and the
resulting migration silently omits the table.

**Explicitly not created in Phase 1** (plan 1.A): ``subscriptions``,
``accounting_connections``, ``email_connections``, ``customers``, ``invoices``,
``payments``, ``conversations``, ``messages``, ``ai_recommendations``,
``collection_actions``, ``payment_promises``, ``disputes``, ``notifications``,
``sync_jobs``. A Phase 1 exit criterion asserts over ``information_schema`` that
the database contains these six and no more, which is how the incremental
migration rule (plan C1) is enforced rather than merely intended.
"""

from chase.db.base import Base
from chase.models.audit_log import AuditLog
from chase.models.enums import (
    ROLE_RANK,
    ActorType,
    ApprovalMode,
    MemberRole,
    OrgTone,
    WebhookProvider,
    WebhookStatus,
)
from chase.models.invitation import Invitation
from chase.models.membership import Membership
from chase.models.organization import Organization
from chase.models.user import User
from chase.models.webhook_event import WebhookEvent

#: The tables Phase 1 creates. Used by the schema-scope assertion in the tests.
PHASE_1_TABLES = frozenset(
    {
        "users",
        "organizations",
        "memberships",
        "invitations",
        "audit_logs",
        "webhook_events",
    }
)

#: Org-owned tables that carry a row-level security policy. ``users`` is not
#: org-owned; ``organizations`` is protected by membership resolution rather than
#: a self-referential policy (plan 1.A).
RLS_TABLES = frozenset({"memberships", "invitations", "audit_logs"})

__all__ = [
    "PHASE_1_TABLES",
    "RLS_TABLES",
    "ROLE_RANK",
    "ActorType",
    "ApprovalMode",
    "AuditLog",
    "Base",
    "Invitation",
    "MemberRole",
    "Membership",
    "OrgTone",
    "Organization",
    "User",
    "WebhookEvent",
    "WebhookProvider",
    "WebhookStatus",
]
