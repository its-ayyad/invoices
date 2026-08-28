"""Phase 3.5: when Chase first saw a customer, and when the provider created it.

Two columns on ``customers``, both nullable, both additive. No data is rewritten
and no existing column changes meaning.

``first_seen_at`` -- **when Chase first observed this customer**, not when
QuickBooks created it and not when the row was last touched. Written once, on
INSERT only; the upsert's ``ON CONFLICT DO UPDATE`` deliberately omits it, so
re-syncing an existing customer can never move it.

  * Source: our own clock, at the moment the sync first inserts the row.
  * Timezone: TIMESTAMPTZ, stored UTC. Rendered in the organization's timezone.
  * NULL means **baseline**: the customer arrived in the initial full import, so
    Chase has no opinion about when they became new to the business. Those
    customers are never "New". This is why the column is nullable rather than
    defaulted -- a ``server_default`` of ``now()`` would mark every customer in
    an existing ledger as newly discovered on the day the feature shipped.

``provider_created_at`` -- QuickBooks' own ``MetaData.CreateTime``, the
authoritative "customer since" date.

  * Source: the provider. Never our clock.
  * Timezone: TIMESTAMPTZ as reported by Intuit, which sends an offset.
  * NULL when the provider did not supply it, or for rows synced before this
    migration. It backfills naturally on the next sync of each customer.

Both are display/derivation inputs only. Neither participates in a money
calculation, and neither is a source of truth for anything financial.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0003_customer_provenance"
down_revision: str | None = "0002_quickbooks"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "customers",
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "customers",
        sa.Column("provider_created_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Serves the "New" lookup on the customer list. Partial, because only rows
    # with a value can ever match -- and on a mature ledger the overwhelming
    # majority are NULL baseline rows the index should not carry.
    op.create_index(
        "ix_customers_organization_first_seen",
        "customers",
        ["organization_id", "first_seen_at"],
        postgresql_where=sa.text("first_seen_at IS NOT NULL AND deleted_at IS NULL"),
    )

    # Existing rows stay NULL. That is the baseline: every customer already in
    # the ledger when this shipped predates Chase's ability to notice arrivals,
    # so none of them is "New".


def downgrade() -> None:
    op.drop_index("ix_customers_organization_first_seen", table_name="customers")
    op.drop_column("customers", "provider_created_at")
    op.drop_column("customers", "first_seen_at")
