"""Phase 4: recommendations, approved actions, and the usage ledger.

Three tables and six enums. Every table is org-owned and therefore carries a
row-level security policy and an ``organization_id`` -- a recommendation embeds
a customer's balance in its fact blob, and a usage row reveals an organization's
activity, so neither is less sensitive than the ledger itself.

Two constraints in here are load-bearing rather than tidy:

``uq_ai_recommendations_live_per_invoice`` -- a partial unique index on
``PENDING_REVIEW`` -- is what makes "at most one live recommendation per
invoice" true under a retried worker. Generating a new one supersedes the old in
the same transaction; without the index a retry silently doubles the Action
Center and the product looks broken rather than the job looking retried.

``uq_collection_actions_organization_id_idempotency_key`` is the same idea at
the moment of human approval, which is the moment a message becomes real.

The whole ``collection_action`` enum is created with all eight values even
though Phase 4 can only reach five. ``ALTER TYPE ... ADD VALUE`` cannot run in
the transaction that uses it, so adding the remaining three in Phase 5 would
cost a standalone non-transactional migration for no benefit (plan C11, the same
reasoning that created all four webhook providers in Phase 1).

Nothing here is written by a model. These tables *record* what a model
proposed; every financial value they reference stays in ``invoices``, where the
provider is truth for it (invariant I1).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_collection_intelligence"
down_revision: str | None = "0003_customer_provenance"
branch_labels: str | None = None
depends_on: str | None = None

APP_ROLE = "chase_app"

# create_type=False on the models means SQLAlchemy will not emit CREATE TYPE, so
# the migration creates them explicitly and controls the order. Same contract as
# 0001 and 0002.
COLLECTION_ACTION = postgresql.ENUM(
    "NO_ACTION",
    "SEND_FRIENDLY_REMINDER",
    "SEND_PROFESSIONAL_REMINDER",
    "SEND_FIRM_REMINDER",
    "PAUSE_COLLECTION",
    "FLAG_DISPUTE",
    "FLAG_PAYMENT_PROMISE",
    "REQUEST_OWNER_REVIEW",
    name="collection_action",
    create_type=False,
)
URGENCY = postgresql.ENUM("LOW", "MEDIUM", "HIGH", name="urgency", create_type=False)
RECOMMENDATION_SOURCE = postgresql.ENUM(
    "POLICY_ONLY", "LLM", name="recommendation_source", create_type=False
)
RECOMMENDATION_STATUS = postgresql.ENUM(
    "PENDING_REVIEW",
    "APPROVED",
    "SKIPPED",
    "DISMISSED",
    "SUPERSEDED",
    "EXPIRED",
    name="recommendation_status",
    create_type=False,
)
GUARD_OUTCOME = postgresql.ENUM(
    "PASSED",
    "REGENERATED",
    "TEMPLATE_FALLBACK",
    "NOT_APPLICABLE",
    name="guard_outcome",
    create_type=False,
)
COLLECTION_ACTION_STATUS = postgresql.ENUM(
    "PENDING",
    "APPROVED",
    "SENDING",
    "SENT",
    "FAILED",
    "SKIPPED",
    "CANCELED",
    name="collection_action_status",
    create_type=False,
)

# `org_tone` already exists from 0001 and is reused rather than duplicated: the
# organization's default tone and a recommendation's tone must be comparable.
ORG_TONE = postgresql.ENUM("FRIENDLY", "PROFESSIONAL", "FIRM", name="org_tone", create_type=False)

_ENUM_TYPES = (
    COLLECTION_ACTION,
    URGENCY,
    RECOMMENDATION_SOURCE,
    RECOMMENDATION_STATUS,
    GUARD_OUTCOME,
    COLLECTION_ACTION_STATUS,
)

_RLS_TABLES = ("ai_recommendations", "collection_actions", "ai_usage_events")


def upgrade() -> None:
    bind = op.get_bind()
    for enum_type in _ENUM_TYPES:
        enum_type.create(bind, checkfirst=True)

    op.create_table(
        "ai_recommendations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("invoice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("customer_id", postgresql.UUID(as_uuid=True), nullable=False),
        # -- the decision --
        sa.Column("action", COLLECTION_ACTION, nullable=False),
        sa.Column("urgency", URGENCY, nullable=False),
        sa.Column("tone", ORG_TONE, nullable=False),
        sa.Column("confidence", sa.Numeric(precision=4, scale=3), nullable=False),
        sa.Column("reason_codes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("reason_summary", sa.Text(), nullable=False),
        sa.Column("recommended_send_at", sa.DateTime(timezone=True), nullable=True),
        # -- provenance: the evidence that makes a decision auditable --
        sa.Column("source", RECOMMENDATION_SOURCE, nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("facts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("fact_hash", sa.Text(), nullable=False),
        sa.Column("allowed_actions", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "applied_rules",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "skipped_rules",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        # -- the draft --
        sa.Column("draft_subject", sa.Text(), nullable=True),
        sa.Column("draft_body", sa.Text(), nullable=True),
        sa.Column(
            "guard_outcome",
            GUARD_OUTCOME,
            server_default=sa.text("'NOT_APPLICABLE'"),
            nullable=False,
        ),
        sa.Column(
            "guard_violations",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        # -- lifecycle --
        sa.Column(
            "status",
            RECOMMENDATION_STATUS,
            server_default=sa.text("'PENDING_REVIEW'"),
            nullable=False,
        ),
        sa.Column("superseded_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="confidence_range",
        ),
        sa.CheckConstraint(
            "cardinality(reason_codes) > 0",
            name="reason_codes_not_empty",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_ai_recommendations_organization_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id"],
            ["invoices.id"],
            name="fk_ai_recommendations_invoice_id_invoices",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name="fk_ai_recommendations_customer_id_customers",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["superseded_by_id"],
            ["ai_recommendations.id"],
            name="fk_ai_recommendations_superseded_by_id_ai_recommendations",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by_id"],
            ["users.id"],
            name="fk_ai_recommendations_resolved_by_id_users",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_ai_recommendations"),
    )
    op.create_index(
        "ix_ai_recommendations_organization_id", "ai_recommendations", ["organization_id"]
    )
    # At most one live recommendation per invoice. See the module docstring.
    op.create_index(
        "uq_ai_recommendations_live_per_invoice",
        "ai_recommendations",
        ["organization_id", "invoice_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING_REVIEW'"),
    )
    op.create_index(
        "ix_ai_recommendations_organization_status_created",
        "ai_recommendations",
        ["organization_id", "status", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_ai_recommendations_organization_invoice_fact_hash",
        "ai_recommendations",
        ["organization_id", "invoice_id", "fact_hash"],
    )

    op.create_table(
        "collection_actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("invoice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("recommendation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action_type", COLLECTION_ACTION, nullable=False),
        sa.Column(
            "status",
            COLLECTION_ACTION_STATUS,
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("approved_by_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        # What the human actually signed off on. The Phase 5 send path reads
        # these, not the AI draft, so an edit cannot be lost by a retry.
        sa.Column("edited_subject", sa.Text(), nullable=True),
        sa.Column("edited_body", sa.Text(), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        # No FK: `messages` arrives in Phase 5.
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_collection_actions_organization_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id"],
            ["invoices.id"],
            name="fk_collection_actions_invoice_id_invoices",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["recommendation_id"],
            ["ai_recommendations.id"],
            name="fk_collection_actions_recommendation_id_ai_recommendations",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_id"],
            ["users.id"],
            name="fk_collection_actions_approved_by_id_users",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_collection_actions"),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_collection_actions_organization_id_idempotency_key",
        ),
    )
    op.create_index(
        "ix_collection_actions_organization_id", "collection_actions", ["organization_id"]
    )
    op.create_index(
        "ix_collection_actions_organization_status_created",
        "collection_actions",
        ["organization_id", "status", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_collection_actions_organization_invoice",
        "collection_actions",
        ["organization_id", "invoice_id"],
    )

    op.create_table(
        "ai_usage_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        # `YYYY-MM` in UTC, stored rather than derived so the budget query is an
        # index seek instead of a date-function scan.
        sa.Column("billing_period", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("latency_ms", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        # The exception class name, never the message: a provider error string
        # can echo request content back, and this table is read in support.
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.Column("recommendation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_ai_usage_events_organization_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["recommendation_id"],
            ["ai_recommendations.id"],
            name="fk_ai_usage_events_recommendation_id_ai_recommendations",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_ai_usage_events"),
    )
    op.create_index("ix_ai_usage_events_organization_id", "ai_usage_events", ["organization_id"])
    op.create_index(
        "ix_ai_usage_events_organization_period",
        "ai_usage_events",
        ["organization_id", "billing_period"],
    )
    op.create_index(
        "ix_ai_usage_events_organization_created",
        "ai_usage_events",
        ["organization_id", sa.text("created_at DESC")],
    )

    _apply_row_level_security()
    _apply_grants()


def _apply_row_level_security() -> None:
    """Layer 3 of tenant isolation (DATA_MODEL 2), unchanged in shape from 0002.

    One ``FOR ALL`` policy per table whose USING and WITH CHECK express the same
    predicate. The symmetry is not stylistic: PostgreSQL applies SELECT policies
    to ``INSERT ... RETURNING``, which the ORM flush always uses, so an
    asymmetric pair fails inserts while pointing at the wrong policy (finding
    F10, Phase 1).
    """
    for table in _RLS_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"""
            CREATE POLICY {table}_org_isolation ON {table}
                USING (organization_id = chase_current_organization_id())
                WITH CHECK (organization_id = chase_current_organization_id())
            """
        )


def _apply_grants() -> None:
    """Least privilege for the application role.

    ``ai_usage_events`` gets SELECT and INSERT only. A usage record is a fact
    about a past provider call; rewriting or deleting one would let the ledger
    disagree with what actually happened, which is exactly the property the
    budget gate depends on. The database enforces that rather than trusting the
    service to be careful -- the same reasoning as the append-only audit grant.

    Guarded on the role existing so this migration also runs against a database
    provisioned without the compose init script (a CI service container).
    """
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                RAISE NOTICE 'role {APP_ROLE} does not exist; skipping grants';
                RETURN;
            END IF;

            GRANT SELECT, INSERT, UPDATE, DELETE ON
                ai_recommendations, collection_actions
                TO {APP_ROLE};

            GRANT SELECT, INSERT ON ai_usage_events TO {APP_ROLE};
        END
        $$
        """
    )


def _drop_row_level_security() -> None:
    for table in _RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {table}_org_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()

    _drop_row_level_security()

    op.drop_table("ai_usage_events")
    op.drop_table("collection_actions")
    op.drop_table("ai_recommendations")

    # `org_tone` is not dropped: it predates this migration and organizations
    # still uses it.
    for enum_type in _ENUM_TYPES:
        enum_type.drop(bind, checkfirst=True)
