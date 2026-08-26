"""Phase 1 foundation: six tables, RLS, append-only audit grants

Creates exactly the six tables of plan 1.A and nothing else. The incremental
migration rule (plan C1) means later phases add their own revisions rather than
this one growing; a test asserts over ``information_schema`` that the database
holds these six and no more.

Revision ID: 0001_foundation
Revises:
Create Date: 2026-08-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_foundation"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# The application role. Table-level grants live here, with the schema, rather
# than in the container's init script -- so they travel with the migration
# instead of drifting from it, and a fresh database in CI gets them too.
APP_ROLE = "chase_app"

MEMBER_ROLE = postgresql.ENUM("OWNER", "ADMIN", "MEMBER", name="member_role", create_type=False)
ACTOR_TYPE = postgresql.ENUM("USER", "SYSTEM", "WEBHOOK", name="actor_type", create_type=False)
ORG_TONE = postgresql.ENUM(
    "FRIENDLY", "PROFESSIONAL", "FIRM", name="org_tone", create_type=False
)
APPROVAL_MODE = postgresql.ENUM("MANUAL", "AUTO", name="approval_mode", create_type=False)
WEBHOOK_PROVIDER = postgresql.ENUM(
    "CLERK", "QUICKBOOKS", "GMAIL", "STRIPE", name="webhook_provider", create_type=False
)
WEBHOOK_STATUS = postgresql.ENUM(
    "RECEIVED", "PROCESSED", "FAILED", "IGNORED", name="webhook_status", create_type=False
)

_ENUM_TYPES = (
    MEMBER_ROLE,
    ACTOR_TYPE,
    ORG_TONE,
    APPROVAL_MODE,
    WEBHOOK_PROVIDER,
    WEBHOOK_STATUS,
)


def upgrade() -> None:
    bind = op.get_bind()

    # CITEXT backs every email column. Case-sensitive email equality would reject
    # a legitimate invitee for capitalising their own address, and would let two
    # rows exist for what is one mailbox.
    op.execute("CREATE EXTENSION IF NOT EXISTS citext")

    for enum_type in _ENUM_TYPES:
        enum_type.create(bind, checkfirst=True)

    # The single source of truth for "which organization is this transaction
    # acting for", read by every RLS policy below.
    #
    # `current_setting(..., missing_ok => true)` returns NULL when the GUC is
    # unset, and NULLIF turns the empty string into NULL as well. Both matter:
    # a policy comparing `organization_id = NULL` is NULL, which is not TRUE, so
    # an unscoped connection sees ZERO rows rather than all of them. That is the
    # entire point of layer 3 (DATA_MODEL 2) -- it turns a forgotten WHERE clause
    # from a data breach into an empty result set.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION chase_current_organization_id() RETURNS uuid
        LANGUAGE sql
        STABLE
        AS $$
            SELECT NULLIF(current_setting('chase.organization_id', true), '')::uuid
        $$
        """
    )

    # The authenticated user, for the one policy that must work BEFORE an
    # organization is known.
    #
    # Org resolution reads `memberships` to discover which organization the
    # caller belongs to -- which is a chicken-and-egg problem against an RLS
    # policy keyed on the organization. With only the org policy in place the
    # lookup returns zero rows, and the caller silently appears to belong
    # nowhere: `/me` reports no role, and the "one organization per user" guard
    # reads a count of zero for a user who already has one.
    #
    # The fix is a second, additive policy expressing the rule directly: you may
    # always read your OWN membership rows. Both GUCs are set from server-side
    # values -- the user id comes from a verified JWT `sub`, the organization id
    # from the membership row itself -- so neither is client-controlled.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION chase_current_user_id() RETURNS uuid
        LANGUAGE sql
        STABLE
        AS $$
            SELECT NULLIF(current_setting('chase.user_id', true), '')::uuid
        $$
        """
    )

    # ---------------------------------------------------------------- users --
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("clerk_user_id", sa.String(length=255), nullable=False),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("image_url", sa.String(length=2048), nullable=True),
        sa.Column("email_verified", sa.Boolean(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "clerk_synced_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.UniqueConstraint("clerk_user_id", name=op.f("uq_users_clerk_user_id")),
    )
    op.create_index(op.f("ix_users_email"), "users", ["email"])

    # -------------------------------------------------------- organizations --
    op.create_table(
        "organizations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("industry", sa.String(length=120), nullable=True),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("default_tone", ORG_TONE, nullable=False),
        sa.Column("approval_mode", APPROVAL_MODE, nullable=False),
        sa.Column("quiet_hours_start", sa.Time(), nullable=True),
        sa.Column("quiet_hours_end", sa.Time(), nullable=True),
        sa.Column("min_days_between_reminders", sa.Integer(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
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
        # Invariant I3 in the database. Removed by the migration that ships
        # auto-send -- deliberately, visibly, and in one place.
        sa.CheckConstraint(
            "approval_mode = 'MANUAL'",
            name=op.f("ck_organizations_approval_mode_manual_in_v1"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_organizations")),
    )

    # ---------------------------------------------------------- memberships --
    op.create_table(
        "memberships",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", MEMBER_ROLE, nullable=False),
        sa.Column("invited_by", postgresql.UUID(as_uuid=True), nullable=True),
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
            name=op.f("fk_memberships_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_memberships_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by"],
            ["users.id"],
            name=op.f("fk_memberships_invited_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memberships")),
        sa.UniqueConstraint(
            "user_id", "organization_id", name="uq_memberships_user_organization"
        ),
        # ONE ORGANIZATION PER USER (V1). This single constraint is the whole
        # enforcement; dropping it is the entire schema change that enables
        # multi-org membership later (plan D7).
        sa.UniqueConstraint("user_id", name="uq_memberships_user_single_org"),
    )
    op.create_index(
        op.f("ix_memberships_organization_id"), "memberships", ["organization_id"]
    )
    op.create_index(
        "ix_memberships_organization_role", "memberships", ["organization_id", "role"]
    )
    # Exactly one OWNER per organization, enforced by the database rather than
    # only by the service that remembers to check before demoting someone.
    op.create_index(
        "uq_memberships_single_owner",
        "memberships",
        ["organization_id"],
        unique=True,
        postgresql_where=sa.text("role = 'OWNER'"),
    )

    # ---------------------------------------------------------- invitations --
    op.create_table(
        "invitations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("role", MEMBER_ROLE, nullable=False),
        # SHA-256 hex of a 256-bit token. The plaintext is never stored.
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("invited_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_invitations_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["invited_by"],
            ["users.id"],
            name=op.f("fk_invitations_invited_by_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["accepted_by"],
            ["users.id"],
            name=op.f("fk_invitations_accepted_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitations")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_invitations_token_hash")),
    )
    op.create_index(
        op.f("ix_invitations_organization_id"), "invitations", ["organization_id"]
    )
    op.create_index(
        "ix_invitations_organization_created", "invitations", ["organization_id", "created_at"]
    )
    # One LIVE invitation per address per org. Partial, so re-inviting someone
    # who already accepted and later left is allowed.
    op.create_index(
        "uq_invitations_organization_email_pending",
        "invitations",
        ["organization_id", "email"],
        unique=True,
        postgresql_where=sa.text("accepted_at IS NULL"),
    )

    # ----------------------------------------------------------- audit_logs --
    op.create_table(
        "audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        # Nullable here and only here: some audited events genuinely precede an
        # organization existing.
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_type", ACTOR_TYPE, nullable=False),
        sa.Column("action", sa.String(length=120), nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("ip", postgresql.INET(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_audit_logs_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        # SET NULL, never CASCADE: deleting a user must not erase the record of
        # what they did.
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_audit_logs_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_logs")),
    )
    op.create_index(
        "ix_audit_logs_organization_created_desc",
        "audit_logs",
        ["organization_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_audit_logs_organization_entity",
        "audit_logs",
        ["organization_id", "entity_type", "entity_id"],
    )

    # ------------------------------------------------------- webhook_events --
    op.create_table(
        "webhook_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("provider", WEBHOOK_PROVIDER, nullable=False),
        sa.Column("external_event_id", sa.String(length=255), nullable=False),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("signature_valid", sa.Boolean(), nullable=False),
        sa.Column("status", WEBHOOK_STATUS, nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_webhook_events_organization_id_organizations"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_events")),
    )
    # THE duplicate-webhook defence. Everything else is retry policy.
    op.create_index(
        "uq_webhook_events_provider_external_id",
        "webhook_events",
        ["provider", "external_event_id"],
        unique=True,
    )
    op.create_index(
        "ix_webhook_events_status_received", "webhook_events", ["status", "received_at"]
    )

    _create_invitation_resolver()
    _apply_row_level_security()
    _apply_grants()


def _create_invitation_resolver() -> None:
    """Created AFTER the tables: PostgreSQL validates a LANGUAGE sql body at
    CREATE time (``check_function_bodies`` is on by default), so a function
    referencing ``invitations`` cannot be declared before that table exists.
    """
    # Resolves an invitation's organization from its token hash, so that the
    # accepting request can set the GUC and then read the row through the normal,
    # RLS-enforced path.
    #
    # Acceptance is the one flow that must touch an org-owned table BEFORE the
    # caller has any membership -- so the GUC is unset, and RLS correctly returns
    # zero rows. Without this, "accept an invitation" is unimplementable except by
    # weakening the policy for everyone.
    #
    # SECURITY DEFINER is the smallest possible hole, and it is shaped so that
    # knowing the answer requires already knowing the secret:
    #   * it returns ONLY the organization id -- no email, role, or expiry;
    #   * it is keyed on the SHA-256 of a 256-bit token, so it is not enumerable;
    #   * it ignores already-accepted invitations;
    #   * `search_path` is pinned, so a caller cannot shadow `invitations` with a
    #     temp table and make the function read something else -- the classic
    #     SECURITY DEFINER privilege-escalation trick;
    #   * EXECUTE is revoked from PUBLIC and granted only to the app role.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION chase_resolve_invitation_organization(p_token_hash text)
        RETURNS uuid
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT organization_id
            FROM invitations
            WHERE token_hash = p_token_hash
              AND accepted_at IS NULL
        $$
        """
    )
    # CREATE FUNCTION grants EXECUTE to PUBLIC by default. For a SECURITY DEFINER
    # function that is never what you want: revoke first, then grant narrowly in
    # _apply_grants().
    op.execute(
        "REVOKE ALL ON FUNCTION chase_resolve_invitation_organization(text) FROM PUBLIC"
    )


def _apply_row_level_security() -> None:
    """Layer 3 of tenant isolation (DATA_MODEL 2).

    Enabled on the org-owned tables that exist. ``users`` is not org-owned, and
    ``organizations`` is protected by membership resolution rather than a
    self-referential policy (plan 1.A).

    Note there is no FORCE ROW LEVEL SECURITY: the owner role deliberately
    bypasses these policies so migrations and operational queries work, while
    ``chase_app`` -- which the API and the workers connect as -- cannot.
    """
    for table in ("memberships", "invitations", "audit_logs"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")

    for table in ("memberships", "invitations"):
        op.execute(
            f"""
            CREATE POLICY {table}_org_isolation ON {table}
                USING (organization_id = chase_current_organization_id())
                WITH CHECK (organization_id = chase_current_organization_id())
            """
        )

    # Additive (PostgreSQL OR-s permissive policies): a user may always read
    # their own membership rows, whatever the organization scope currently is.
    #
    # This is what makes org resolution possible at all -- see the comment on
    # chase_current_user_id() above. It is SELECT-only on purpose: reading your
    # own membership is safe; writing one outside an organization scope is how a
    # user would grant themselves access to somebody else's ledger.
    op.execute(
        """
        CREATE POLICY memberships_self_select ON memberships
            FOR SELECT
            USING (user_id = chase_current_user_id())
        """
    )

    # audit_logs needs its own pair, and the two must express the SAME predicate.
    #
    # `organization_id` is nullable here and only here: some audited events
    # genuinely precede an organization (a Clerk user.created applied by a
    # worker, a failed webhook signature). Those rows belong to no tenant, so a
    # tenant-scoped connection must not read them -- but a system/worker
    # connection, which has no organization scope at all, must be able to.
    # Hence the second disjunct: a NULL-organization row is visible exactly when
    # the reader is itself unscoped.
    #
    # Why the INSERT check mirrors the SELECT policy rather than being laxer:
    # PostgreSQL applies SELECT policies to `INSERT ... RETURNING`, and
    # SQLAlchemy's ORM flush always uses RETURNING (to read back server
    # defaults). An INSERT permitted by WITH CHECK but hidden by the SELECT
    # policy therefore fails -- reported, confusingly, as "new row violates row
    # level security policy", which sends you looking at the wrong policy
    # entirely. Keeping the two symmetric means a row that can be written can
    # always be read back by its writer, and the asymmetric failure cannot occur.
    audit_visibility = """
        organization_id = chase_current_organization_id()
        OR (
            organization_id IS NULL
            AND chase_current_organization_id() IS NULL
        )
    """

    op.execute(
        f"""
        CREATE POLICY audit_logs_org_isolation_select ON audit_logs
            FOR SELECT
            USING ({audit_visibility})
        """
    )
    op.execute(
        f"""
        CREATE POLICY audit_logs_org_isolation_insert ON audit_logs
            FOR INSERT
            WITH CHECK ({audit_visibility})
        """
    )


def _apply_grants() -> None:
    """Least privilege for the application role.

    The audit_logs grant is the one that matters: INSERT and SELECT only. An
    UPDATE or DELETE from the application raises ``InsufficientPrivilege`` no
    matter what the code asks for, which is what makes "append-only" a property
    of the system rather than a property of the current code.

    Guarded on the role existing so this migration also runs against a database
    provisioned without the compose init script (a CI service container, say).
    """
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                RAISE NOTICE 'role {APP_ROLE} does not exist; skipping grants';
                RETURN;
            END IF;

            GRANT USAGE ON SCHEMA public TO {APP_ROLE};

            GRANT SELECT, INSERT, UPDATE, DELETE ON
                users, organizations, memberships, invitations, webhook_events
                TO {APP_ROLE};

            -- Append-only. No UPDATE. No DELETE. Ever.
            GRANT SELECT, INSERT ON audit_logs TO {APP_ROLE};

            GRANT EXECUTE ON FUNCTION chase_current_organization_id() TO {APP_ROLE};
            GRANT EXECUTE ON FUNCTION chase_current_user_id() TO {APP_ROLE};
            GRANT EXECUTE ON FUNCTION
                chase_resolve_invitation_organization(text) TO {APP_ROLE};
        END
        $$
        """
    )


def downgrade() -> None:
    bind = op.get_bind()

    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                REVOKE ALL ON audit_logs, users, organizations, memberships,
                    invitations, webhook_events FROM {APP_ROLE};
            END IF;
        END
        $$
        """
    )

    op.drop_table("webhook_events")
    op.drop_table("audit_logs")
    op.drop_table("invitations")
    op.drop_table("memberships")
    op.drop_table("organizations")
    op.drop_table("users")

    op.execute("DROP FUNCTION IF EXISTS chase_resolve_invitation_organization(text)")
    op.execute("DROP FUNCTION IF EXISTS chase_current_user_id()")
    op.execute("DROP FUNCTION IF EXISTS chase_current_organization_id()")

    for enum_type in _ENUM_TYPES:
        enum_type.drop(bind, checkfirst=True)
