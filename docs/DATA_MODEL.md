# Chase — Data Model

> Status: **Phase 0 proposal.** PostgreSQL 18 (pinned `postgres:18.6`), SQLAlchemy 2.0, Alembic.
> No PostgreSQL-18-only feature is used — every construct below exists in 16. See [ARCHITECTURE §3.4](./ARCHITECTURE.md).

---

## 1. Conventions

| Concern | Decision |
| --- | --- |
| Primary keys | `UUID` (v7 where available, else v4) generated **in the application**, not the DB — lets a service build an object graph before flushing. |
| External exposure | UUIDs only. No sequential IDs anywhere in the API. |
| Timestamps | `TIMESTAMPTZ`, always UTC. Every table gets `created_at`; mutable tables get `updated_at`. |
| Calendar dates | `DATE` for `issue_date` / `due_date` — these are calendar facts from the provider, not instants. |
| Money | `NUMERIC(18, 4)`. Never float, never int-minor-units (providers return decimals with varying scale). |
| Currency | `CHAR(3)`, ISO 4217, stored per-invoice as the provider reports it. |
| Enums | PostgreSQL native `ENUM` types via SQLAlchemy `Enum(native_enum=True)`. Adding a value is a migration; that friction is intentional for state machines. |
| Soft delete | `deleted_at TIMESTAMPTZ NULL` on synced financial entities. Never hard-delete rows referenced by audit logs. |
| Tenancy column | Every org-owned table carries `organization_id UUID NOT NULL REFERENCES organizations(id)` — **including** tables reachable only via a parent. Denormalized on purpose: it makes every isolation check a local predicate and enables RLS. |

### 1.1 Naming and enum values

Action, status, and role enums use `SCREAMING_SNAKE` values matching the spec exactly, so that the API, the DB, and the AI schema all speak one vocabulary.

---

## 2. Tenancy and isolation

Three layers, because one is not enough:

1. **Column** — `organization_id` on every org-owned table.
2. **Repository** — every accessor takes `organization_id` as a mandatory positional argument and adds it to the `WHERE` clause. A custom lint rule (`tools/lint_org_scope.py`) fails CI on any `select(Model)` inside `repositories/` for an org-owned model that lacks an `organization_id` filter.
3. **Postgres RLS** (defence in depth) — `ENABLE ROW LEVEL SECURITY` on org-owned tables with policy `organization_id = current_setting('chase.organization_id')::uuid`. The API sets that GUC per transaction from the authenticated context; the migration role bypasses it.

Layer 3 is what turns a forgotten `WHERE` from a data breach into an empty result set. It is worth the setup cost in a product holding other companies' receivables.

### 2.1 Two GUCs, and the three policy shapes they produce — *implemented in Phase 1*

RLS keyed only on the organization is not implementable on its own. Two flows must touch an org-owned table **before** an organization is known, and each needed a specific, minimal answer rather than a weakened policy:

| Flow | Problem | Answer |
| --- | --- | --- |
| **Org resolution** — "which organization does this caller belong to?" | Reads `memberships` with no organization scope set, so the org policy returns zero rows. The caller then appears to belong nowhere: `/me` reports no role, and the one-org-per-user guard counts zero for a user who has one | A second GUC, `chase.user_id`, set from the verified JWT `sub`, plus an **additive** `SELECT`-only policy: `USING (user_id = chase_current_user_id())`. "You may always read your own membership." Reading your own membership is safe; writing one outside an org scope is how a user would grant themselves access to someone else's ledger, so the policy is deliberately not `FOR ALL` |
| **Invitation acceptance** | Reads `invitations` before the accepting user has any membership — by definition, since that is what they are acquiring | A `SECURITY DEFINER` function returning **only** the organization id, keyed on the SHA-256 of a 256-bit token, ignoring accepted invitations, with `search_path` pinned and `EXECUTE` revoked from `PUBLIC`. Knowing the answer requires already knowing the secret |

**`audit_logs` needs its `INSERT` check and its `SELECT` policy to express the same predicate**, which is not obvious and cost real debugging time. PostgreSQL applies `SELECT` policies to `INSERT … RETURNING`, and SQLAlchemy's ORM flush *always* uses `RETURNING` to read back server defaults. A row permitted by `WITH CHECK` but hidden by the `SELECT` policy therefore fails to insert — reported as `new row violates row-level security policy`, which sends you to the wrong policy entirely. Both are:

```sql
organization_id = chase_current_organization_id()
OR (organization_id IS NULL AND chase_current_organization_id() IS NULL)
```

The second disjunct is what lets a worker — which has no organization scope — write the pre-organization audit rows the nullable `organization_id` column exists for, while keeping those rows invisible to any tenant-scoped connection.

**Both GUCs are transaction-local** (`set_config(..., is_local => true)`). A session-level GUC would survive the connection's return to the pool and be inherited by the next request, which on a pool shared across tenants is a cross-tenant leak wearing a performance optimisation's clothes. Because they are transaction-local they must be re-applied after every commit, so they are set from a SQLAlchemy `after_begin` listener rather than once per request — correctness must not depend on nobody committing mid-request.

---

## 3. Entity relationships

```
users ──< memberships >── organizations ──1 subscriptions
                              │
              ┌───────────────┼────────────────┬──────────────────┐
              ▼               ▼                ▼                  ▼
   accounting_connections  email_connections  customers      audit_logs
                                               │  │
                                    ┌──────────┘  └────────────┐
                                    ▼                          ▼
                                 invoices ──< payments    conversations ──< messages
                                    │  │                       ▲
                    ┌───────────────┤  └───────────┐           │
                    ▼               ▼              ▼           │
          ai_recommendations   payment_promises  disputes ──────┘
                    │                (source_message_id ──────→ messages)
                    ▼
            collection_actions ──→ messages (sent message)
```

---

## 4. Tables

Notation: `PK` primary key · `FK` foreign key · `U` unique constraint · `IX` index.

### 4.1 Identity

Authentication is **Clerk** ([ARCHITECTURE §3.2](./ARCHITECTURE.md)). There are therefore **no** `sessions`, `email_verification_tokens`, or `password_reset_tokens` tables, and no `password_hash` column. Clerk owns all of it.

**`users`** — a *projection* of the Clerk user, not a credential store.

| Column | Type | Notes |
| --- | --- | --- |
| `id` | UUID | PK — the internal ID every other table references |
| `clerk_user_id` | TEXT | **U** — the join key to the identity provider |
| `email` | CITEXT | Denormalized from Clerk for display, search, and invitation matching |
| `name` | TEXT | Denormalized from Clerk |
| `image_url` | TEXT NULL | |
| `email_verified` | BOOL | Mirrored from Clerk's primary-address state |
| `last_seen_at` | TIMESTAMPTZ NULL | Our own signal; Clerk's session data isn't queried on the hot path |
| `clerk_synced_at` | TIMESTAMPTZ | Makes projection staleness visible |
| `deactivated_at` | TIMESTAMPTZ NULL | Set on Clerk `user.deleted`; the row is retained because audit logs reference it |
| `created_at` / `updated_at` | TIMESTAMPTZ | |

Domain rows reference `users.id`, **never `clerk_user_id`**. That indirection is what keeps the identity provider swappable and keeps foreign keys valid if Clerk state and ours ever diverge.

**Two write paths keep the projection current, and both are required:**

1. **Clerk webhooks** (`user.created`, `user.updated`, `user.deleted`) — the steady-state path.
2. **Just-in-time upsert** on the first authenticated request for an unknown `clerk_user_id` — because the webhook can lag a first login by seconds, and a brand-new user must not meet a 500 during signup. The JIT path reads the verified JWT claims only; it never trusts a client-supplied email or name.

Both paths are idempotent and converge on the same row via `ON CONFLICT (clerk_user_id) DO UPDATE`.

`user.deleted` sets `deactivated_at`, revokes the user's org membership, and — if they were the sole OWNER — flags the organization for owner reassignment rather than silently leaving it unadministrable.

**`organizations`**

`id` PK · `name` · `industry` NULL · `timezone` (IANA, default `UTC`) · `currency` CHAR(3) · `default_tone` ENUM(`FRIENDLY`,`PROFESSIONAL`,`FIRM`) default `PROFESSIONAL` · `approval_mode` ENUM(`MANUAL`,`AUTO`) **default and CHECK-constrained to `MANUAL` in V1** · `quiet_hours_start`/`quiet_hours_end` TIME NULL · `min_days_between_reminders` INT default 5 · `deleted_at` · timestamps.

> `approval_mode` exists so the auto-send machinery has somewhere to live later. A `CHECK (approval_mode = 'MANUAL')` constraint is added in V1 and removed in the migration that ships auto-send. This makes accidental enablement a database error, not a support incident.

**`memberships`**

`id` PK · `user_id` FK · `organization_id` FK · `role` ENUM(`OWNER`,`ADMIN`,`MEMBER`) · `invited_by` FK users NULL · timestamps.

- `U (user_id, organization_id)` — no duplicate memberships.
- **`U (user_id)` — one organization per user (V1 decision).** A plain unique constraint on the join table is the entire enforcement; dropping it later is the whole schema change needed to enable multi-org.
- `U (organization_id) WHERE role = 'OWNER'` — exactly one owner per org.
- `IX (organization_id, role)`.

**`invitations`** — `id` · `organization_id` FK · `email` CITEXT · `role` · `token_hash` U · `invited_by` FK users · `expires_at` · `accepted_at` NULL · `accepted_by` FK users NULL · `created_at`.
`U (organization_id, email) WHERE accepted_at IS NULL`. Invitation tokens are single-use, hashed at rest, and short-lived. Acceptance requires an authenticated Clerk session whose verified email matches the invitation — an invite link alone is not sufficient authorization to join an organization holding another company's ledger.

### 4.2 Billing

**`subscriptions`** — one per organization (`U (organization_id)`).

`id` · `organization_id` FK · `stripe_customer_id` U · `stripe_subscription_id` U NULL · `stripe_product_id` NULL · `stripe_price_id` NULL · `plan` ENUM(`STARTER`,`PRO`,`BUSINESS`) NULL · `status` ENUM(`TRIALING`,`ACTIVE`,`PAST_DUE`,`CANCELED`,`INCOMPLETE`,`INCOMPLETE_EXPIRED`,`UNPAID`,`PAUSED`) · `trial_ends_at` · `current_period_end` · `cancel_at_period_end` BOOL · `stripe_event_seen_at` TIMESTAMPTZ (out-of-order webhook guard) · timestamps.

### 4.3 Connections

**`accounting_connections`**

`id` · `organization_id` FK · `provider` ENUM(`QUICKBOOKS`) *(`XERO` reserved)* · `external_company_id` (QBO realmId) · `access_token_ciphertext` BYTEA · `refresh_token_ciphertext` BYTEA · `key_version` SMALLINT · `access_token_expires_at` · `refresh_token_expires_at` · `status` ENUM(`CONNECTED`,`EXPIRED`,`REVOKED`,`ERROR`,`DISCONNECTED`) · `last_error` TEXT NULL · `last_synced_at` · `scopes` TEXT[] · timestamps.

`U (organization_id, provider) WHERE status <> 'DISCONNECTED'` — one live accounting connection per org per provider.
`U (provider, external_company_id) WHERE status = 'CONNECTED'` — **blocks two Chase orgs from connecting the same QuickBooks company**, which would otherwise let one tenant's users see another's invoices through the sync path.

**`email_connections`** — same shape; `provider` ENUM(`GMAIL`) *(`MICROSOFT` reserved)*, `external_account_id` = the Gmail address, plus `capabilities` JSONB (derived from granted scopes) and `watch_expires_at` TIMESTAMPTZ NULL (Gmail push renewal).

Token columns are `BYTEA` ciphertext, never TEXT. `key_version` supports key rotation without a downtime migration. See [SECURITY §4](./SECURITY.md).

### 4.4 Financial core

**`customers`**

`id` · `organization_id` FK · `provider` · `external_id` · `name` · `company_name` NULL · `email` NULL · `phone` NULL · `currency` NULL · `average_payment_delay_days` NUMERIC(6,2) NULL · `payment_delay_stddev_days` NUMERIC(6,2) NULL · `payment_reliability_score` SMALLINT NULL (0–100) · `relationship_value` NUMERIC(18,4) NULL · `invoice_count` INT · `paid_invoice_count` INT · `total_invoiced` NUMERIC(18,4) · `total_outstanding` NUMERIC(18,4) · `last_payment_at` NULL · `metrics_computed_at` NULL · `deleted_at` · timestamps.

`U (organization_id, provider, external_id)` · `IX (organization_id, name)`.

The aggregate columns are a **cache**, recomputed by `CustomerService` after any sync that touches the customer's invoices or payments. They are never the source for a money figure shown next to an invoice — that comes from the invoice rows. `metrics_computed_at` makes staleness visible.

`average_payment_delay_days`, `payment_delay_stddev_days`, and `payment_reliability_score` are **all three** `NULL` below 3 completed invoices — not just the score. A delay average computed from one invoice is a fabricated fact, and policy rule P8 reads that column directly ([AI.md §2.1](./AI.md)). The `NULL` is the signal that rule P8b, not P8, applies.

**`invoices`**

| Column | Type | Notes |
| --- | --- | --- |
| `id` | UUID | PK |
| `organization_id` | UUID | FK |
| `customer_id` | UUID | FK |
| `provider` / `external_id` | | `U (organization_id, provider, external_id)` |
| `invoice_number` | TEXT | Provider `DocNumber`; not unique — providers permit duplicates |
| `amount` | NUMERIC(18,4) | Total |
| `balance` | NUMERIC(18,4) | Remaining |
| `currency` | CHAR(3) | |
| `issue_date` / `due_date` | DATE | `due_date` nullable — some providers allow it |
| `status` | ENUM | `DRAFT`,`OPEN`,`PARTIALLY_PAID`,`PAID`,`VOID`,`OVERDUE_?` → **see note** |
| `payment_link` | TEXT NULL | |
| `provider_updated_at` | TIMESTAMPTZ | Stale-write guard |
| `last_synced_at` | TIMESTAMPTZ | |
| `collection_paused_until` | TIMESTAMPTZ NULL | Set by promise/dispute rules |
| `deleted_at` | | Provider-side delete |

> **Overdue is not a stored status.** `status` reflects provider payment state only (`DRAFT`/`OPEN`/`PARTIALLY_PAID`/`PAID`/`VOID`). Overdue-ness is derived: `status IN ('OPEN','PARTIALLY_PAID') AND balance > 0 AND due_date < today_in_org_timezone`. Storing it would create a column that is wrong every night between the due date passing and the next job run, and would be a second source of truth about money. `days_overdue` is likewise always computed, never stored — except as a snapshot inside an `ai_recommendations` fact blob, where it records what was true at decision time.
>
> **A null `due_date` makes the predicate false, not true.** `due_date < today` evaluates to `NULL` — not `TRUE` — when `due_date IS NULL`, so an invoice with no due date is excluded from every overdue query by SQL's own semantics, with no special-casing required. Computed `days_overdue` is correspondingly `NULL`, never `0`: in the fact blob and in the API, `null` and `0` mean different things and must remain distinguishable. See [AI.md §2.1](./AI.md) and policy rule P5a.

Indexes: `IX (organization_id, status, due_date)`, `IX (organization_id, customer_id)`, partial `IX (organization_id, due_date) WHERE balance > 0 AND status IN ('OPEN','PARTIALLY_PAID') AND deleted_at IS NULL` — this last one serves the Action Center and the daily evaluation sweep, the two hottest queries in the product.

**`payments`**

`id` · `organization_id` FK · `invoice_id` FK NULL (a provider payment can span invoices; we store one row per invoice-linked allocation) · `customer_id` FK · `provider` · `external_id` · `amount` · `currency` · `paid_at` · `created_at`.
`U (organization_id, provider, external_id, invoice_id)` — the invoice in the key handles split payments idempotently.

### 4.5 Communication

**`conversations`** — `id` · `organization_id` · `customer_id` FK · `invoice_id` FK NULL · `provider` · `external_thread_id` NULL · `channel` ENUM(`EMAIL`) · `status` ENUM(`OPEN`,`AWAITING_REPLY`,`REPLIED`,`CLOSED`) · timestamps. `U (organization_id, provider, external_thread_id)`.

**`messages`** — `id` · `organization_id` · `conversation_id` FK · `direction` ENUM(`OUTBOUND`,`INBOUND`) · `sender` · `recipient` · `subject` · `body_text` · `body_html` NULL · `external_message_id` NULL · `rfc822_message_id` NULL · `status` ENUM(`QUEUED`,`SENT`,`DELIVERED`,`FAILED`,`DRAFTED`,`RECEIVED`) · `message_type` ENUM(`REMINDER`,`REPLY`,`MANUAL`,`SYSTEM`) · `sent_at` · `received_at` · `classification` JSONB NULL · `created_at`.

`U (organization_id, provider, external_message_id) WHERE external_message_id IS NOT NULL` — the idempotency key for inbound sync and for retried sends.
`IX (organization_id, conversation_id, created_at)`.

`classification` holds the validated intent output for inbound messages (`{intent, confidence, model, prompt_version}`) so a re-classification can be compared against the original.

### 4.6 Decision and action

**`ai_recommendations`**

`id` · `organization_id` · `invoice_id` FK · `customer_id` FK · `action` ENUM(the 8 spec actions) · `urgency` ENUM(`LOW`,`MEDIUM`,`HIGH`) · `tone` ENUM(`FRIENDLY`,`PROFESSIONAL`,`FIRM`) · `confidence` NUMERIC(4,3) CHECK 0–1 · `reason_codes` TEXT[] · `reason_summary` TEXT · `recommended_send_at` TIMESTAMPTZ NULL · `model` TEXT · `prompt_version` TEXT · `facts` JSONB (the exact deterministic input) · `fact_hash` TEXT · `allowed_actions` TEXT[] (what the policy permitted) · `source` ENUM(`POLICY_ONLY`,`LLM`) · `status` ENUM(`PENDING_REVIEW`,`APPROVED`,`SKIPPED`,`DISMISSED`,`SUPERSEDED`,`EXPIRED`) · `created_at`.

`U (organization_id, invoice_id) WHERE status = 'PENDING_REVIEW'` — at most one live recommendation per invoice; generating a new one supersedes the old in the same transaction. Without this constraint a retried job silently doubles the Action Center.
`IX (organization_id, status, created_at DESC)` for the Action Center feed.

Storing `facts` + `fact_hash` + `allowed_actions` + `prompt_version` is what makes a recommendation *explainable after the fact* and lets us skip regeneration when nothing material changed.

**`collection_actions`**

`id` · `organization_id` · `invoice_id` FK · `recommendation_id` FK · `action_type` ENUM(same action vocabulary) · `status` ENUM(`PENDING`,`APPROVED`,`SENDING`,`SENT`,`FAILED`,`SKIPPED`,`CANCELED`) · `approved_by` FK users NULL · `approved_at` · `executed_at` · `message_id` FK messages NULL · `edited_subject`/`edited_body` TEXT NULL (what the human actually approved) · `failure_reason` TEXT NULL · `idempotency_key` TEXT U · timestamps.

`edited_*` columns are the record of what a human signed off on. The send path reads *these*, not the AI draft — so an edit cannot be lost by a retry re-reading the original.

**`payment_promises`** — `id` · `organization_id` · `invoice_id` FK · `customer_id` FK · `promised_date` DATE · `promised_amount` NUMERIC NULL · `source_message_id` FK messages · `confidence` NUMERIC(4,3) · `status` ENUM(`ACTIVE`,`KEPT`,`BROKEN`,`SUPERSEDED`,`REJECTED`) · `reviewed_by` FK users NULL · timestamps.
`IX (organization_id, invoice_id) WHERE status = 'ACTIVE'`.

**`disputes`** — `id` · `organization_id` · `invoice_id` FK · `customer_id` FK · `source_message_id` FK messages · `reason` TEXT · `confidence` NUMERIC(4,3) · `status` ENUM(`OPEN`,`RESOLVED`,`REJECTED`) · `resolved_by` FK users NULL · `created_at` · `resolved_at`.
`IX (organization_id, invoice_id) WHERE status = 'OPEN'`.

### 4.7 Operations

**`audit_logs`** — `id` · `organization_id` NULL (null for pre-org events like signup) · `user_id` NULL (null for system/worker actors) · `actor_type` ENUM(`USER`,`SYSTEM`,`WEBHOOK`) · `action` TEXT (e.g. `collection_action.approved`) · `entity_type` · `entity_id` · `metadata` JSONB · `request_id` · `ip` · `created_at`.
Append-only: no `UPDATE`/`DELETE` grant for the application role. `IX (organization_id, created_at DESC)`, `IX (organization_id, entity_type, entity_id)`.

**`notifications`** — `id` · `organization_id` · `user_id` NULL (null = whole org) · `type` · `title` · `body` · `entity_type`/`entity_id` NULL · `read_at` NULL · `created_at`.

**`sync_jobs`** — `id` · `organization_id` · `connection_id` · `provider` · `scope` ENUM(`FULL`,`CUSTOMERS`,`INVOICES`,`PAYMENTS`,`MESSAGES`) · `status` ENUM(`QUEUED`,`RUNNING`,`SUCCEEDED`,`FAILED`,`PARTIAL`) · `cursor` JSONB · `records_synced` INT · `error` TEXT NULL · `attempt` INT · `started_at` · `finished_at` · `created_at`.

**`webhook_events`** *(not in the spec's list; required by rules 13–14)* — `id` · `provider` ENUM(`QUICKBOOKS`,`STRIPE`,`GMAIL`,`CLERK`) · `external_event_id` TEXT · `organization_id` NULL (unresolvable at receipt for some providers) · `payload` JSONB · `signature_valid` BOOL · `status` ENUM(`RECEIVED`,`PROCESSED`,`FAILED`,`IGNORED`) · `attempts` INT · `error` NULL · `received_at` · `processed_at`.
**`U (provider, external_event_id)`** — this single constraint is the whole duplicate-webhook defence. Everything else is retry policy.

---

## 5. Derived values — where each one is computed

| Value | Computed | Why not stored |
| --- | --- | --- |
| `days_overdue` | Query/service, in org timezone. `NULL` when `due_date IS NULL` | Changes daily without any write |
| Invoice `is_overdue` | Query predicate | Same |
| `total_outstanding` (dashboard) | Aggregate query over invoices | One source of truth for money |
| Customer aggregates | Job, cached on `customers` | Expensive; staleness is acceptable and timestamped |
| `payment_reliability_score` | Job (see [AI.md §2](./AI.md)) | Deterministic formula, cached |
| Entitlement / quota usage | Service, per request | Must never lag a Stripe state change |

---

## 6. Migration policy

- One Alembic revision per logical change; `down_revision` chain linear on `main`.
- Every migration must be runnable against a populated database: no `DROP COLUMN` in the same release that stops writing it (expand → migrate → contract, across two releases).
- Enum value additions use `ALTER TYPE ... ADD VALUE` in a standalone migration (Postgres forbids using a new value in the same transaction).
- Seed/backfill logic goes in a separate idempotent Celery task, not in the migration, so it can be retried and monitored.
- `alembic check` runs in CI to catch models that drifted from migrations.
