"""The tables that exist, and the ones that deliberately do not.

Importing every model here is what gives Alembic autogenerate a complete
``Base.metadata`` -- a model that is never imported is invisible to it, and the
resulting migration silently omits the table.

**Phase 1** created six: ``users``, ``organizations``, ``memberships``,
``invitations``, ``audit_logs``, ``webhook_events``.

**Phase 2** adds five: ``accounting_connections``, ``customers``, ``invoices``,
``payments``, ``sync_jobs``.

**Phase 4** adds three: ``ai_recommendations``, ``collection_actions``,
``ai_usage_events``.

**Still explicitly absent** (plan 1.A, C1): ``subscriptions``,
``email_connections``, ``conversations``, ``messages``, ``payment_promises``,
``disputes``, ``notifications``.
A test asserts over ``information_schema`` that the database holds exactly
``EXPECTED_TABLES`` and no more, which is how the incremental-migration rule is
enforced rather than merely intended.
"""

from chase.db.base import Base
from chase.models.accounting_connection import AccountingConnection
from chase.models.ai_recommendation import AIRecommendation
from chase.models.ai_usage import AIUsageEvent
from chase.models.audit_log import AuditLog
from chase.models.collection_action import CollectionAction
from chase.models.customer import Customer
from chase.models.enums import (
    ROLE_RANK,
    SENDING_ACTIONS,
    AccountingProviderName,
    Action,
    ActorType,
    ApprovalMode,
    CollectionActionStatus,
    ConnectionStatus,
    GuardOutcome,
    InvoiceStatus,
    MemberRole,
    OrgTone,
    ReasonCode,
    RecommendationSource,
    RecommendationStatus,
    SyncScope,
    SyncStatus,
    Urgency,
    WebhookProvider,
    WebhookStatus,
)
from chase.models.invitation import Invitation
from chase.models.invoice import Invoice
from chase.models.membership import Membership
from chase.models.organization import Organization
from chase.models.payment import Payment
from chase.models.sync_job import SyncJob
from chase.models.user import User
from chase.models.webhook_event import WebhookEvent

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

PHASE_2_TABLES = frozenset(
    {
        "accounting_connections",
        "customers",
        "invoices",
        "payments",
        "sync_jobs",
    }
)

PHASE_4_TABLES = frozenset(
    {
        "ai_recommendations",
        "collection_actions",
        "ai_usage_events",
    }
)

#: Everything that should exist right now. The schema-scope test compares this
#: against `information_schema` and fails on anything extra OR missing.
EXPECTED_TABLES = PHASE_1_TABLES | PHASE_2_TABLES | PHASE_4_TABLES

#: Org-owned tables carrying a row-level security policy.
#:
#: ``users`` is not org-owned. ``organizations`` is protected by membership
#: resolution rather than a self-referential policy (plan 1.A). Every Phase 2
#: table *is* org-owned financial data, which is exactly what layer 3 exists for.
#: So is every Phase 4 table: a recommendation carries a customer's balance in
#: its fact blob, and a usage row reveals an organization's activity.
RLS_TABLES = frozenset(
    {
        "memberships",
        "invitations",
        "audit_logs",
        "accounting_connections",
        "customers",
        "invoices",
        "payments",
        "sync_jobs",
        "ai_recommendations",
        "collection_actions",
        "ai_usage_events",
    }
)

__all__ = [
    "EXPECTED_TABLES",
    "PHASE_1_TABLES",
    "PHASE_2_TABLES",
    "PHASE_4_TABLES",
    "RLS_TABLES",
    "ROLE_RANK",
    "SENDING_ACTIONS",
    "AIRecommendation",
    "AIUsageEvent",
    "AccountingConnection",
    "AccountingProviderName",
    "Action",
    "ActorType",
    "ApprovalMode",
    "AuditLog",
    "Base",
    "CollectionAction",
    "CollectionActionStatus",
    "ConnectionStatus",
    "Customer",
    "GuardOutcome",
    "Invitation",
    "Invoice",
    "InvoiceStatus",
    "MemberRole",
    "Membership",
    "OrgTone",
    "Organization",
    "Payment",
    "ReasonCode",
    "RecommendationSource",
    "RecommendationStatus",
    "SyncJob",
    "SyncScope",
    "SyncStatus",
    "Urgency",
    "User",
    "WebhookEvent",
    "WebhookProvider",
    "WebhookStatus",
]
