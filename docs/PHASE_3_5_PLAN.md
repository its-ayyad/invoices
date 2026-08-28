# Chase — Phase 3.5: Live Sync, Automatic Updates, and Product Clarity

> Status: **Implemented, not committed.** Written 2026-08-28 against `main` at `a759662`, after Phase 3 shipped (`a99b50f`, merged in PR #3).
> Companion documents: [ARCHITECTURE](./ARCHITECTURE.md) · [DATA_MODEL](./DATA_MODEL.md) · [API](./API.md) · [INTEGRATIONS](./INTEGRATIONS.md) · [SECURITY](./SECURITY.md) · [PHASE_3_PLAN](./PHASE_3_PLAN.md)

A focused pass between Phase 3 and Phase 4. No AI, no Gemini, no Gmail, no Stripe, no mobile, no recommendations, no promises or disputes, no collection messages.

---

## 0. What Phase 3.5 delivers

Phase 3 made the ledger legible. Phase 3.5 makes it **live**: it updates itself without anyone clicking a button, and it says what it is doing while it does it.

Four things changed materially:

1. **Sync progress is observable**, including for an import the browser never started.
2. **QuickBooks changes reach Chase automatically** — and three sweeps that silently did nothing now work.
3. **Newly discovered customers are marked**, without marking the whole ledger on day one.
4. **Dates and terminology** that a business owner can read: issue dates, customer since, plain-language definitions.

Plus a small Light/Dark/System theme.

---

## 1. Automatic synchronization — exact semantics

### The three paths, and the one sync they share

```
QuickBooks change
  → CloudEvents webhook (signed, event-id idempotent)      ← fast path
  → process_quickbooks_event
       ↘
QuickBooks unchanged, or a webhook never arrived
  → reconcile_connections, every QUICKBOOKS_SYNC_INTERVAL_MINUTES   ← safety net
       ↘
User clicks "Sync now"                                      ← explicit force-refresh
       ↘
  → run_accounting_sync  (per-connection Redis lock, checkpointed, idempotent)
       → incremental CDC fetch → canonical upsert → watermark advance
       → recompute_customer_metrics for customers that actually changed
```

All three converge on **one** task. There is no second sync implementation to keep in step, which is why the New-customer stamp, the stale-write guard, and the org scoping behave identically no matter what triggered the run.

| Property | Value |
| --- | --- |
| Webhook verification | `intuit-signature`, HMAC-SHA256 over the raw body, **fails closed** — unchanged |
| Idempotency | `(provider, external_event_id)` on `event.id` — unchanged |
| Handler behaviour | verify → record → enqueue → **202**, never synchronous work |
| Reconciliation cadence | `QUICKBOOKS_SYNC_INTERVAL_MINUTES` (default 30) |
| Reconciliation scope | **Incremental, never forced-full.** A full pass on a timer would burn the provider's rate limit re-reading unchanged data |
| Eligible for reconciliation | `CONNECTED` **and** (`last_synced_at` older than the interval **or** never synced) |
| Never swept | `DISCONNECTED` — calling a provider we were told to stop calling would be a real breach |
| Manual "Sync now" | Retained, unchanged, still the explicit force-refresh (and the only way to force a full pass) |

### ⚠️ Three system sweeps were silently doing nothing

Found while verifying this path, and fixed here.

`accounting_connections` is RLS-protected on `organization_id = chase_current_organization_id()`. Three background jobs opened `sync_session_scope()` **without an organization**, leaving that GUC unset — so every query returned zero rows, and each job logged success having done nothing:

| Task | Consequence before the fix |
| --- | --- |
| `refresh_expiring_tokens` | The keep-alive sweep never refreshed a token. Idle connections would die at ~100 days (INTEGRATIONS Correction 2a) and only be discovered by a user. |
| `process_quickbooks_event` | **The webhook path never resolved a realm.** Every verified notification was filed "unknown realm" and no sync ran — automatic updates did not work at all. |
| `reconcile_connections` | New in this phase; would have shipped broken. |

**The fix preserves RLS rather than escaping it.** Each sweep now enumerates organizations — `organizations` is not an org-owned table and carries no RLS policy, so a system job may read ids from it — and then does the actual work inside a properly scoped session per tenant.

The rejected alternative was running sweeps as the owner role, which has `BYPASSRLS`. That would hand every background task the ability to read across tenants in order to fix what is really just "the job forgot to say which tenant it is acting for". Enumerating ids and scoping per tenant keeps the isolation boundary intact and costs one indexed query per organization.

At most one organization can own a given realm: a partial unique index binds a connected realm to exactly one tenant, so webhook resolution stops at the first match.

---

## 2. Live sync progress — exact semantics

Polling, not WebSockets or SSE. There is no demonstrated need for a persistent connection to watch a job that finishes in seconds, and a push channel is infrastructure to run, secure, and reason about.

### Two cases, one observable state

| Case | How the client learns about it |
| --- | --- |
| The user clicked **Sync now** | `POST /sync` returns the job; the client polls `GET /sync/{id}` |
| The **automatic first import** after OAuth | The browser arrived via a redirect from Intuit and holds no job id. `GET /integrations` now carries **`active_sync_job`** |

`active_sync_job` is the sync currently `QUEUED` or `RUNNING` for the caller's organization, or `null`.

| Aspect | Behaviour |
| --- | --- |
| Poll interval | 2 s, and **only while a job is active** — both hooks stop on their own |
| Terminal states | `SUCCEEDED` · `PARTIAL` · `FAILED`, each shown with its record count and, where present, its error |
| On completion | `active_sync_job` becomes `null`; the client refreshes integrations, sync history, receivables, invoices, and customers |
| Orphaned jobs | Cannot be reported: the API creates exactly one job row per sync and hands its id to the worker (Phase 2, F1) |
| Cross-tenant | Scoped by `organization_id`; another organization never sees your import |

The `Sync now` button is disabled while **either** signal says a run is live, so a user cannot stack a manual sync on top of the automatic import.

---

## 3. The "New" customer badge — exact semantics

### The rule

> A customer is **New** when Chase first observed them **after** the initial import completed, and only for **24 hours** from that moment.

### Persistence: one nullable column

`customers.first_seen_at TIMESTAMPTZ NULL` (migration `0003_customer_provenance`).

| Question | Answer |
| --- | --- |
| **Source** | Our own clock, at the moment a sync first **inserts** the row. Not the provider's date, not `created_at`, not `updated_at`. |
| **Timezone** | `TIMESTAMPTZ`, stored UTC; rendered in the organization's timezone. |
| **`NULL` means** | **Baseline** — the customer arrived in the initial full import. Never New. |
| **Written** | On `INSERT` only. The upsert's `ON CONFLICT DO UPDATE` clause deliberately omits it. |
| **Expiry** | Evaluated **at read time**: `now - first_seen_at < 24h`. No sweep, no second write, no flag to flip. |

### Why not the obvious alternatives

- **`updated_at`** — every sync touches it. Every customer would be permanently New.
- **`created_at`** — that is when the row was inserted, which for an initial import is *all* of them at once. The whole ledger would light up on day one.
- **A stored `is_new` boolean** — needs a job to clear it, and is therefore wrong for up to one job interval every night. A read-time comparison cannot be.

### The baseline

`SyncService.run` captures `is_baseline_import = connection.last_synced_at is None` **before** the successful-run block advances `last_synced_at`. During that first run every inserted customer gets `first_seen_at = NULL`.

Existing rows at migration time stay `NULL` — the column is nullable with **no `server_default`**, precisely so an existing ledger is not marked new on the day the feature ships. Verified against the live sandbox: all 29 customers are baseline.

### Detection paths

Manual, webhook-triggered, and periodic syncs all run the same `SyncService`, so all three stamp identically. There is no path that can produce a different result.

### What updates do *not* do

A webhook firing because a phone number changed re-upserts the customer. `first_seen_at` is untouched, so an old customer never becomes New again, and a still-New customer's clock does not restart.

---

## 4. `provider_created_at` — "customer since"

`customers.provider_created_at TIMESTAMPTZ NULL`, from QuickBooks' `MetaData.CreateTime`.

| Question | Answer |
| --- | --- |
| **Source** | The provider. **Never our clock.** |
| **Timezone** | `TIMESTAMPTZ` as Intuit reports it, offset included. |
| **`NULL` means** | The provider supplied none, or this customer has not synced since the migration. Backfills naturally on the next sync. |

The customer detail page prefers it and **says which basis it used**: falling back to the first invoice on record is a different claim, and the UI labels it as such rather than conflating the two. When neither exists, nothing is shown — no invented date.

---

## 5. UI changes

| Screen | Change |
| --- | --- |
| Integrations | Live progress for both manual and automatic syncs; all terminal states; auto-refresh of counts and history on completion |
| Invoice list | **Issued** column added; order is Invoice · Customer · Issued · Due · Status · Balance. Filters, sorting, pagination and currency behaviour unchanged |
| Invoice detail | Issue date already present; unchanged |
| Customer list | Columns renamed to **Invoices paid** and **Payment reliability**; explanatory subtitle; **New** badge beside the name |
| Customer detail | **New** badge · customer-since line with its basis · invoice-history counts (total / paid / partially paid / outstanding / overdue) · first and most recent invoice dates · invoice table gains Issued and Amount |
| Dashboard | Plain-language hints for outstanding, overdue, and due-soon; aging section retitled and explained; Needs Attention gains an **Issued** column showing how long each invoice has been open |
| Everywhere | Light / Dark / System selector in the header |

### Theme

Three states, not two. "System" stamps **no** attribute so `prefers-color-scheme` decides; an explicit choice stamps `data-theme` on `<html>`, and the stylesheet honours it in both directions. The preference lives in `localStorage`, and a pre-paint inline script applies it so there is no light-then-dark flash. Storage access is wrapped — a private window that throws must not break the page.

---

## 6. Preserved from Phase 3

Unchanged and re-verified by the existing suite:

- QuickBooks is the source of truth for money.
- No cross-currency arithmetic, no invented exchange rates.
- Behavioural metrics stay `NULL` below three completed invoices.
- A null due date never becomes zero overdue days.
- Soft-deleted records stay invisible.
- Organization isolation, RLS, and audit behaviour — **strengthened**, not weakened: three sweeps that bypassed nothing but saw nothing now scope correctly per tenant.
- No raw QuickBooks JSON is stored. `provider_created_at` is one typed column, not a payload.

---

## 7. Exit criteria

| # | Criterion |
| --- | --- |
| **P1** | A manual sync shows RUNNING, cumulative records, and its terminal state without a page refresh |
| **P2** | The automatic first import is observable via `active_sync_job` with no job id in hand |
| **P3** | Every terminal state clears `active_sync_job` and triggers a refresh of counts and history |
| **P4** | No orphaned job is ever reported as active |
| **P5** | A webhook-triggered change resolves its realm and runs an incremental sync |
| **P6** | The reconciliation sweep enqueues only stale connections, never disconnected ones, always incremental |
| **P7** | The initial full import marks **no** customer New |
| **P8** | A customer first seen after the baseline is New, and stops being New after 24 hours with no write |
| **P9** | Updating an existing customer never resets or grants New |
| **P10** | Issue dates appear in the invoice list, customer detail, and Needs Attention |
| **P11** | Customer detail shows the full financial relationship, with explicit "not enough history" |
| **P12** | Light / Dark / System works and persists; "System" stays reactive |
| **P13** | All Phase 3 rules and identities still hold; all gates green |
