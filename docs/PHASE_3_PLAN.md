# Chase — Phase 3 Plan: Receivables, Invoice & Customer Views, and the Needs Attention Foundation

> Status: **Approved 2026-08-27 (decisions D1-D9); implementation in progress.** Written 2026-08-27 against `main` at `99d3f7a`, after Phase 2 shipped (`a1b9aa7` + `a0afb8b`, merged in PR #2).
> Companion documents: [ARCHITECTURE](./ARCHITECTURE.md) · [DATA_MODEL](./DATA_MODEL.md) · [API](./API.md) · [AI](./AI.md) · [INTEGRATIONS](./INTEGRATIONS.md) · [SECURITY](./SECURITY.md) · [ENVIRONMENT](./ENVIRONMENT.md) · [PHASE_2_PLAN](./PHASE_2_PLAN.md)

Section numbers in headings map to the 24 requested topics, e.g. *(§4, §5)*.

---

## 0. What Phase 3 delivers

One transformation, end to end:

```
Synced QuickBooks ledger (customers · invoices · payments)
  → derived collection facts (outstanding · overdue · aging · delay · reliability)
  → receivables dashboard
  → invoice list, filters, search, detail
  → customer list, detail, payment history
  → deterministic "Needs Attention" shortlist
```

**Phase 3 is not a QuickBooks viewer.** Rendering the ledger back to the user adds nothing they cannot already see in QuickBooks. The value is the derivation: *what is owed, what is late, how late, and who actually pays.* Those facts are what a business owner acts on, and they are the exact input surface Phase 4's decision engine consumes.

**Explicitly not in Phase 3:** AI or Gemini, the collection policy engine, Gmail, Stripe, mobile, auto-send, reminders, message composition, promises, disputes, and every recommendation route. Phase 3 produces *facts*; Phase 4 decides what to do about them.

**No new tables and no schema change.** Every metric in this plan derives from columns that already exist. The behavioural cache columns on `customers` were added in Phase 2 precisely for this phase and have been sitting `NULL` since.

**No new state-changing endpoint.** Every route added here is a `GET`. That is not an oversight — it is how invariant I1 stays enforced by the *absence* of a route rather than by a guard inside one.

### Invariants this phase must not weaken

Carried unchanged from Phases 1 and 2, each with a test that fails if it regresses:

- **I1 — the provider is truth for money.** Phase 3 reads `amount`, `balance`, and `status`; it never writes them and never recomputes them from payments.
- Organization-level tenant isolation: mandatory `organization_id` first arguments, the org-scope lint rule, and PostgreSQL row-level security.
- Audit logging on every mutating service. *(Phase 3 adds no mutating service; the obligation is to not remove any.)*
- Encrypted provider tokens, key outside the database.
- Fail-closed behaviour everywhere a credential or signature is involved.
- The `AccountingProvider` abstraction: no domain module imports a concrete adapter.
- **Overdue is derived, never stored.** No column, no cached flag, no denormalized status.

---

## 1. Starting state — verified against the code, not assumed

Every claim in this section was checked against `main` at `99d3f7a` and against the live sandbox database.

### Already in place — reuse, do not rebuild

| Asset | State |
| --- | --- |
| `customers`, `invoices`, `payments` | Populated by Phase 2 sync; canonical schema; RLS enabled |
| `invoices` partial index | `(organization_id, due_date) WHERE balance > 0 AND status IN ('OPEN','PARTIALLY_PAID') AND deleted_at IS NULL` — built for exactly these queries |
| Behavioural cache columns on `customers` | `average_payment_delay_days`, `payment_delay_stddev_days`, `payment_reliability_score`, `relationship_value`, `invoice_count`, `paid_invoice_count`, `total_invoiced`, `total_outstanding`, `last_payment_at`, `metrics_computed_at` — all present, all `NULL`/`0` |
| Cursor pagination | Signed, opaque, keyset on `(created_at, id)` — **needs generalizing, see §13** |
| `organizations.timezone` | IANA name; the timezone overdue is evaluated in |
| `COLLECTION_*` settings | `DUE_SOON_DAYS`, `NO_DUE_DATE_AGE_DAYS`, `UNKNOWN_HISTORY_GRACE_DAYS`, `MIN_CUSTOMERS_FOR_DECILE` — already configured |
| Three-layer isolation | Signature convention · `tools/lint_org_scope.py` · RLS |
| Reliability formula | Specified in [AI.md §2](./AI.md); Phase 3 implements it verbatim |
| Overdue predicate | Canonical in [DATA_MODEL §4.4](./DATA_MODEL.md), the `Invoice` docstring, and the partial index |

### Must be built from scratch

Invoice and customer repositories · the receivables service · the metrics recompute worker · nine read endpoints · five UI routes · six UI primitives · generalized cursor.

### What does **not** exist — and therefore is not planned

Verified by listing the live schema. Present: `accounting_connections`, `audit_logs`, `customers`, `invitations`, `invoices`, `memberships`, `organizations`, `payments`, `sync_jobs`, `users`, `webhook_events`.

**Absent:** `messages`, `conversations`, `ai_recommendations`, `actions`, `promises`, `disputes`, `notifications`.

That absence decides three things:

| Requested fact | Verdict |
| --- | --- |
| **Previous collection activity** | **Not derivable.** No reminder, message, or conversation has ever been recorded — those tables arrive in Phase 5. `audit_logs` holds sync and membership events only, nothing customer-facing. Phase 3 shows **no** "last contacted" field. Rendering one as "never" would assert a fact we cannot support. |
| `recovered_this_month`, `actions_pending`, `time_saved_minutes` | **Not derivable.** [API.md](./API.md) lists these on `/invoices/summary`; all three depend on Phase 4/5 tables. They are **omitted from the response**, not returned as `0` — a zero reads as "you recovered nothing", which is a different and false statement. |
| `broken_promise_count` (a reliability input) | **Structurally `0`**, and correctly so — no promise can have been made, so none can have been broken. See §8.3; this is the one legitimate zero in the plan and it is documented so nobody later "corrects" it to `NULL`. |

### The sandbox measurement that shapes the UI

Measured on the live connected sandbox before writing this plan:

| Customer cohort | Count | Consequence |
| --- | ---: | --- |
| Metrics computable (≥3 completed invoices) | **0** | — |
| Insufficient history (1–2 completed) | 8 | All three behavioural metrics `NULL` |
| No completed invoices | 21 | All three `NULL` |
| No invoices at all | 10 | Counts `0`, metrics `NULL` |

All 16 payment allocations have both `paid_at` and a due date, so delay *is* computable — the metrics are `NULL` purely because of the 3-invoice threshold, not missing data.

> **Design consequence.** "Not enough payment history yet" is the **default** state of the customer views on a freshly connected ledger, not a rare edge case. It gets a designed empty state and its own tests, and no screen may be laid out assuming a score is present. A dashboard that looks broken until a customer accumulates three paid invoices looks broken on day one for every new user.

---

## 2. Dashboard information architecture *(§1)*

The dashboard answers one question above the fold: **how much money is at risk, and which invoices are causing it?**

`apps/web/src/app/(app)/dashboard/page.tsx` is currently a hardcoded "No ledger connected yet" card that never queries anything. Phase 3 replaces it entirely. Ordering is severity-first, not chronological, because the user opening this screen is deciding where to spend the next twenty minutes.

```
/dashboard
  1  Money at risk          ← the headline; three figures, per currency
       Outstanding · Overdue · Due in next N days
  2  Aging profile          ← where the overdue money actually sits
       1–30 · 31–60 · 61–90 · 90+ · No due date
  3  Needs Attention        ← deterministic shortlist; the Phase 4 seam
       Top 10 collectable invoices ranked by exposure
  4  Recently paid          ← proof the sync is alive, and the news is not all bad
       Last 5 payments received
  5  Ledger freshness       ← every figure above is as of a sync
       last_synced_at · connection status · link to Integrations
```

### Needs Attention — the foundation, not the feature *(§1)*

Phase 4 replaces this ranking with the AI decision engine. Phase 3 builds the deterministic version it will supersede. That serves two purposes: it is useful on its own, and it forces the query shape and fact vocabulary `FactBuilder` will consume.

The ranking is a pure function of stored columns, explainable to the user in one sentence:

```
exposure_rank = balance × age_weight

where age_weight, from days_overdue:
  null (no due date) → 0.5   not overdue; eligible only after
                             COLLECTION_NO_DUE_DATE_AGE_DAYS since issue_date
  <= 0 (due later)   → 0.0   excluded entirely
  1–30               → 1.0
  31–60              → 1.5
  61–90              → 2.0
  > 90               → 2.5
```

Each row carries its reason as **structured data** (`{days_overdue, balance, currency}`), never a prose string assembled server-side. The UI composes the sentence; Phase 4 replaces the ranker without changing the response shape.

> **Why weights rather than sorting by lateness.** Sorting by `days_overdue` alone puts a $40 invoice 200 days late above a $40,000 invoice 45 days late. Sorting by balance alone ignores that older debt is what goes bad. The weights are deliberately coarse and few so the ranking stays explainable, and they live in one module so Phase 4 can delete it cleanly.

### Empty and degraded states, specified up front

- **No connection** — the current placeholder, but conditional on a real `GET /integrations` call, with a link to connect.
- **Connected, sync never run** — "Your first import is still running", polling as the integrations screen does.
- **Connected, zero invoices** — distinct from the above; the ledger is genuinely empty.
- **Connected, nothing overdue** — a real success state, not an error. Show outstanding and due-soon and say so plainly.
- **Stale ledger** — `last_synced_at` older than twice the sync interval gets a visible marker. Money figures presented without their as-of time are what people make decisions on and later regret.

---

## 3. Receivables summary and money metrics *(§2, §3, §4, §5)*

All summary figures come from a **single query** using conditional aggregates — not six round trips — and every one is grouped by currency (§9.3).

```sql
SELECT currency,
  sum(balance)                                      AS outstanding,
  sum(balance) FILTER (WHERE due_date < :today)     AS overdue,
  sum(balance) FILTER (WHERE due_date BETWEEN :today AND :soon)
                                                    AS due_soon,
  count(*)                                          AS open_count,
  count(*) FILTER (WHERE due_date < :today)         AS overdue_count,
  count(*) FILTER (WHERE due_date IS NULL)          AS no_due_date_count
FROM invoices
WHERE organization_id = :org
  AND deleted_at IS NULL
  AND status IN ('OPEN','PARTIALLY_PAID')
  AND balance > 0
GROUP BY currency;
```

`:today` is computed in the organization's timezone by the service and passed as a bound parameter — **never** `CURRENT_DATE`, which is the database server's date. An organization in Auckland and one in Los Angeles disagree about what is overdue for roughly nineteen hours of every day.

### 3.1 Total outstanding *(§3)*

| | |
| --- | --- |
| **Formula** | `sum(invoices.balance)` where `deleted_at IS NULL AND status IN ('OPEN','PARTIALLY_PAID') AND balance > 0` |
| **Source** | `invoices.balance` **only** |
| **Null behaviour** | `balance` is `NOT NULL`; an organization with no invoices returns `0`, which is true and correct to display. An empty currency group is omitted rather than returned as zero. |
| **Currency** | Grouped by `invoices.currency`. Never summed across currencies. |
| **Isolation** | `organization_id` first positional argument; RLS independently; org-scope lint fails the build if the `WHERE` is dropped. |

**Never `sum(amount) - sum(payments.amount)`.** The provider is the sole authority on balance (I1), and recomputing it from payments creates a second, occasionally disagreeing source of truth about money. Credit notes and write-offs move `balance` without producing a payment row.

`DRAFT` and `VOID` are excluded: a draft was never issued, a void invoice is cancelled. `PAID` rows carry `balance = 0` and are excluded by predicate so the partial index can serve the query.

### 3.2 Overdue *(§4)*

The predicate is already canonical. Phase 3 implements it **once**, in a shared fragment, and every caller reuses it:

```
is_overdue := status IN ('OPEN','PARTIALLY_PAID')
          AND balance > 0
          AND deleted_at IS NULL
          AND due_date < :today_in_org_timezone
```

**`days_overdue`**

| | |
| --- | --- |
| **Formula** | `(:today_in_org_tz - due_date)` in whole days, as an integer |
| **Source** | `invoices.due_date` (DATE) against the org's local calendar date from `organizations.timezone` |
| **Null behaviour** | **`NULL` when `due_date IS NULL` — never `0`.** Load-bearing in three places: the API contract, the Phase 4 fact blob, and policy rule P5a. `null` means "no due date on record"; `0` means "due today". One coercion collapses two different facts into one. |
| **Currency** | Not applicable — a count of days. |
| **Isolation** | Computed per row inside an already org-scoped query. |

> **The null case needs no special-casing.** `due_date < :today` evaluates to `NULL`, not `TRUE`, when the date is missing. SQL's three-valued logic excludes such rows from every overdue filter, count, badge, and figure automatically. The correct implementation writes nothing; the bug would be adding a `COALESCE` that "helpfully" treats a missing date as ancient.

`today_in_org_timezone` is computed **once per request** and threaded through as a parameter, so two invoices in one response are always evaluated against the same date. A request straddling midnight that computed per-row dates could report an invoice as both overdue and not.

### 3.3 Due soon *(§5)*

| | |
| --- | --- |
| **Formula** | `due_date BETWEEN :today AND (:today + COLLECTION_DUE_SOON_DAYS)`, over collectable invoices |
| **Source** | `invoices.due_date`; window from `settings.collection_due_soon_days` (default `3`) |
| **Null behaviour** | A null `due_date` is excluded by the same three-valued logic. An invoice cannot be "due soon" without a due date. |
| **Currency** | Grouped by `invoices.currency`. |
| **Isolation** | Org-scoped; the window is organization configuration, never a client parameter. |

**Inclusive of today, exclusive of overdue.** *Due today* counts as due-soon, not overdue. Overdue is `due_date < today`; due-soon starts at `today`. The two sets never intersect, which keeps the dashboard's arithmetic honest.

### 3.4 Aging buckets *(§2)*

| Bucket | Predicate | Note |
| --- | --- | --- |
| 1–30 | `today - due_date BETWEEN 1 AND 30` | |
| 31–60 | `BETWEEN 31 AND 60` | |
| 61–90 | `BETWEEN 61 AND 90` | |
| 90+ | `> 90` | |
| **No due date** | `due_date IS NULL` | **Separate bucket.** Never folded into 1–30. |

Two identities are asserted by test, because a reconciliation error in an AR aging report destroys trust in the product faster than a missing feature does:

```
sum(buckets 1–30, 31–60, 61–90, 90+)                 = overdue
overdue + not_yet_due + no_due_date                  = outstanding
```

---

## 4. Invoice views *(§6, §7)*

### 4.1 List, filter, sort, search *(§6)*

`GET /api/v1/invoices`. Allowlisted parameters only — no generic filter DSL, per the API conventions.

| Parameter | Values | Behaviour |
| --- | --- | --- |
| `status` | `all` · `open` · `overdue` · `due_soon` · `paid` · `no_due_date` | Server-side vocabulary, not raw enum values. `overdue` and `due_soon` are **derived** filters, not status matches. |
| `customer_id` | UUID | `404` if not in this org, never `403` |
| `search` | string | `invoice_number` prefix or `customer.name` substring, case-insensitive |
| `min_amount` | decimal | Against **`balance`**, not `amount` — the user is filtering by what is owed |
| `currency` | ISO 4217 | Required when the org has multiple currencies and a total is displayed |
| `sort` | `due_date` · `-due_date` · `balance` · `-balance` · `-issue_date` | Allowlist; default `due_date` ascending (most urgent first) |
| `limit` / `cursor` | ≤100 / opaque | See §13 |

**Search is deliberately narrow.** Prefix match on invoice number, substring on customer name — no full-text index in Phase 3. A trigram or `tsvector` index is real work with permanent write-amplification cost, and the actual need ("find INV-1042", "find everything for Acme") is served by two `ILIKE` patterns. Revisit when a real ledger makes it slow, not before.

**Every row carries its derived facts.** The response includes `days_overdue` (nullable) and a computed `collection_state` of `overdue` / `due_soon` / `open` / `paid` / `no_due_date`. The client never re-derives lateness from dates — two clients deriving the same predicate independently is how a web app and a future mobile app end up disagreeing about which invoices are late.

### 4.2 Detail *(§7)*

`GET /api/v1/invoices/{id}` returns invoice, customer, and allocated payments in one response. The screen needs all three and a client should not orchestrate three requests to render one page.

```jsonc
{
  "id": "…", "invoice_number": "1042",
  "amount": "4500.0000", "balance": "1500.0000", "currency": "USD",
  "issue_date": "2026-06-01", "due_date": "2026-07-01",
  "status": "PARTIALLY_PAID",
  "days_overdue": 57,                  // null when due_date is null
  "collection_state": "overdue",
  "amount_paid": "3000.0000",          // sum of allocations, DISPLAY ONLY
  "payment_link": null,
  "customer": { "id": "…", "name": "Acme Ltd", "email": "…",
                "payment_reliability_score": null,   // insufficient history
                "metrics_computed_at": null },
  "payments": [ { "amount": "3000.0000", "paid_at": "…", "currency": "USD" } ],
  "last_synced_at": "…"
}
```

> **`amount_paid` is display-only, and named as such in code.** It is `sum(payments.amount)` for this invoice's allocations — useful for showing history, and **not** the source of `balance`. Where the two disagree (a credit note, a write-off, a provider adjustment), `balance` is right and `amount_paid` is merely the sum of payments we know about. The UI shows both without implying one derives from the other.

**Not built in Phase 3:** `GET /{id}/timeline` (every source is a Phase 4/5 table; a timeline containing only payments is a payment list wearing a better name), `/{id}/recommendation`, `/{id}/pause`, `/{id}/resume`. `collection_paused_until` exists as a column and stays untouched — Phase 4's promise and dispute rules write it.

---

## 5. Customer views *(§8, §9)*

### 5.1 List *(§8)*

`GET /api/v1/customers`. Answers "who owes me money, and who is slow about it" — so it sorts by outstanding balance descending by default, not alphabetically.

| Column | Source | When unavailable |
| --- | --- | --- |
| Name / company | `customers.name` | Always present |
| Outstanding | cache: `total_outstanding` | `0` is truthful |
| Overdue amount | live aggregate over invoices | `0` is truthful |
| Invoices (total / paid) | cache: `invoice_count`, `paid_invoice_count` | `0` is truthful |
| Avg. delay | cache: `average_payment_delay_days` | *not enough history* |
| Reliability | cache: `payment_reliability_score` | *not enough history* |

`search` matches name, company name, and email. `sort` is allowlisted to `-total_outstanding`, `name`, `-payment_reliability_score`, `-average_payment_delay_days`.

> **Sorting by a mostly-null column.** On a real ledger most customers have `NULL` metrics. Sorting by reliability must place nulls **last** in both directions — `NULLS LAST` explicitly, since PostgreSQL defaults to nulls first on `DESC` — and the UI labels the null block "not enough history" rather than letting it read as the worst scores.

The `risk` filter from [API.md](./API.md) is **deferred**: it implies a risk classification that does not exist until scores do.

### 5.2 Detail *(§9)*

`GET /api/v1/customers/{id}` — profile, behavioural metrics, and `metrics_computed_at` so staleness is visible. Two supporting routes: `/{id}/invoices` and `/{id}/payments`, both cursor-paginated.

```
/customers/[id]
  Identity    name · company · email · phone
  Position    outstanding · overdue · aging mini-profile
  Behaviour   reliability · avg delay ± stddev · last payment · computed_at
              — or the honest absence of it
  Invoices    filterable, same component as §4.1
  Payments    chronological, including unapplied
```

`PATCH /customers/{id}` (email override) is **deferred**. An override needs a column to hold it — writing to `customers.email` would be destroyed by the next sync, which overwrites provider fields — and adding one is schema work for a capability nothing in Phase 3 needs. Phase 3 customer data is entirely read-only.

> **Rendering an unknown metric.** The copy is fixed and must not drift: **"Not enough payment history yet"**, with a subline naming what is missing — "3 completed invoices needed, 1 so far". Never "0 days average delay", never a dash that could read as zero, never "pays on time". [AI.md §2.1](./AI.md) devotes a paragraph to this distinction: a statement about our own default is not a claim about the customer.

---

## 6. Behavioural metrics *(§10, §11, §12)*

Six cached columns already exist on `customers`, populated by nothing today. Phase 3's `CustomerMetricsService` fills them.

### 6.1 Counts and totals *(§10)*

| | |
| --- | --- |
| **Formula** | `count(*)`, `count(*) FILTER (WHERE status='PAID')`, `sum(amount)`, `sum(balance) FILTER (collectable)` — grouped by `customer_id`, over non-deleted invoices |
| **Source** | `invoices` |
| **Null behaviour** | All four are `NOT NULL` with a `0` default. **Zero is a true statement here** — a customer with no invoices genuinely has none — unlike the behavioural statistics below, where zero would be a fabrication. |
| **Currency** | **Known limitation.** These columns are single-valued and cannot represent a multi-currency customer. Computed in the **organization's** currency, counting only invoices in that currency; the detail view shows a per-currency breakdown from live invoice rows alongside them. The API marks the cached figure with `totals_currency` so no client mistakes it for everything. |
| **Isolation** | Recompute is per-organization; the worker sets the org GUC before touching a row. |

### 6.2 Last payment and relationship value *(§10)*

| | |
| --- | --- |
| **Formula** | `max(payments.paid_at)` · `sum(invoices.amount)` where `issue_date >= today - 365 days` |
| **Source** | `payments`, `invoices` |
| **Null behaviour** | `last_payment_at` is `NULL` when the customer has never paid — correct, and distinct from a zero amount. `relationship_value` is `NULL` when there are no invoices in the window: a customer dormant for 14 months has *unknown* current value, not zero value. |
| **Currency** | Organization currency, same limitation and same disclosure as §6.1. |
| **Isolation** | Org-scoped. |

### 6.3 Payment reliability score *(§11)*

Fixed by [AI.md §2](./AI.md); Phase 3 implements it verbatim. Deterministic and explainable on purpose — a score that drives money conversations must be defensible to the person it describes.

```
base            = 100
punctuality     = clamp(avg_payment_delay_days, 0, 60) × 1.0
volatility      = clamp(payment_delay_stddev_days, 0, 30) × 0.5
broken_promises = broken_promise_count × 10        ← structurally 0 in Phase 3
open_overdue    = overdue_invoice_count × 3
score           = clamp(100 − punctuality − volatility
                            − broken_promises − open_overdue, 0, 100)
```

| | |
| --- | --- |
| **Formula** | As above; rounded to nearest integer, stored `SMALLINT`, range 0–100 |
| **Source** | `average_payment_delay_days` and `payment_delay_stddev_days` (§6.4), plus a live count of the customer's currently overdue invoices |
| **Null behaviour** | **`NULL` below 3 completed invoices — and so are both inputs.** Not a default of 100, not 50, not 0. The `NULL` is a signal Phase 4's policy engine reads directly: it selects rule **P8b** (use the organization's default grace window) instead of **P8** (use this customer's normal behaviour). |
| **Currency** | Not applicable — a unitless 0–100 score, deliberately currency-independent so a multi-currency customer still gets one score. |
| **Isolation** | Computed inside the org-scoped recompute task. |

> **`broken_promise_count` is zero because promises cannot exist.** The `promises` table arrives in Phase 4. In Phase 3 the term evaluates to `0`, and that is *arithmetically correct rather than a placeholder*: no promise has been made, so none can have been broken. This is the **only** case in this plan where a zero is legitimate for an absent feature. The implementation reads a named constant with a comment pointing at the phase that replaces it, so the seam is visible in code rather than buried in a literal.

Stored rather than computed per request, because it feeds list sorting. Recomputed on the same trigger as every other cached metric; `metrics_computed_at` covers it.

### 6.4 Average payment delay and volatility *(§12)*

The most subtle metric in Phase 3, because the obvious implementation measures the wrong thing.

| | |
| --- | --- |
| **Formula** | Per completed invoice: `delay = date(settled_at) - due_date`, where `settled_at = max(payments.paid_at)` across that invoice's allocations. Then `avg(delay)` and `stddev_samp(delay)` over qualifying invoices. **Negative delays are kept**, not floored at zero — a customer who reliably pays a week early is a real and useful fact. |
| **Source** | `payments.paid_at` and `invoices.due_date`. `paid_at` is the provider's date — *when the customer paid*, not when we synced. Using `payments.created_at` would measure our own sync latency and label it customer behaviour. |
| **Null behaviour** | Three exclusions, then one threshold. Excluded: an invoice with `due_date IS NULL` (no deadline to be late against); an invoice whose payments all have `paid_at IS NULL`; a `PARTIALLY_PAID` invoice until settled (§7.1). If fewer than **3** invoices qualify, **both** the average and the stddev are `NULL`, along with the score. `stddev_samp` over fewer than 2 values is `NULL` in PostgreSQL anyway; the 3-invoice floor is stricter and deliberate. |
| **Currency** | Not applicable — days, not money. Invoices in every currency count toward the same statistic, which is correct: punctuality is a behaviour, not an amount. |
| **Isolation** | Org-scoped recompute; the payments→invoices join carries `organization_id` on both sides. |

**Why `max(paid_at)` and not `min`.** An invoice paid in three instalments is settled on the date of the last one. Using the first would report a customer who took six months to finish paying as having paid on time.

### 6.5 When the cache is recomputed

A Celery task, `recompute_customer_metrics(organization_id, customer_ids)`, enqueued by `SyncService` at the end of a **successful** sync, for the customers whose invoices or payments actually changed — not all of them. It reuses the existing per-connection lock pattern and writes `metrics_computed_at` on every pass, so staleness is always visible rather than inferred.

The metrics are a **cache, never a source**. Money shown next to an invoice comes from the invoice row. If the cache is stale the customer list is slightly out of date; if the cache were authoritative, a failed recompute would silently misstate what someone owes.

---

## 7. Hard cases *(§13, §14, §15, §16)*

### 7.1 Partial payments *(§13)*

`PARTIALLY_PAID` is a first-class state, not a rounding case.

| Aspect | Rule |
| --- | --- |
| **Money owed** | Counted at `balance`, never `amount`. A $10,000 invoice with $9,000 paid contributes **$1,000** to outstanding and overdue. Counting the full amount would overstate receivables by everything already collected. |
| **Overdue status** | Included on exactly the same terms as `OPEN`. Part-payment is not an exemption from being late — the remainder is still owed and still past due. |
| **Delay statistics** | **Excluded until settled.** No final settlement date exists yet. Including it using the latest partial payment would systematically understate how slowly the customer actually pays. |
| **Display** | Both figures, always: "$1,000 of $10,000 outstanding", with a progress indicator. Showing only the balance hides that most was collected; showing only the total hides that most is settled. |

Split payments are already correct at the data layer — `invoice_id` is part of the payments natural key, so one provider payment settling three invoices produces three allocation rows. Phase 3 sums allocations per invoice and never assumes one payment row per invoice.

### 7.2 Missing due dates *(§14)*

QuickBooks permits an invoice with no due date. The contract is already in the model docstring, the API spec, and AI.md; Phase 3's job is to honour it in every new query and component.

| Context | Behaviour |
| --- | --- |
| Overdue count / amount | Excluded — by SQL semantics, with no special-casing written |
| Due-soon count / amount | Excluded — same mechanism |
| **Outstanding** | **Included.** The money is owed regardless of whether a deadline was recorded |
| Aging profile | Its own bucket, never folded into 1–30 |
| `days_overdue` | `null` — never `0` |
| Invoice list | Reachable via `?status=no_due_date`; renders "No due date on record" |
| Needs Attention | Eligible only after `COLLECTION_NO_DUE_DATE_AGE_DAYS` (default 30) since `issue_date`, at weight 0.5 |

> **Why these invoices still need a route to the surface.** An invoice with no due date is invisible to every overdue mechanism — correctly, since nothing was promised. But it is still unpaid money, and a ledger where a third of invoices lack due dates would hide a third of the receivables from the primary screen. The aging bucket and the age-based Needs Attention path keep them visible without falsely labelling them late. `COLLECTION_NO_DUE_DATE_AGE_DAYS` was added for exactly this.

### 7.3 Foreign currencies *(§15)*

Invoices carry their own `currency`, stored exactly as the provider reported it (QB8). The organization has a `currency` too. These are not the same thing, and conflating them produces a number that is simply wrong.

> **Never sum across currencies, and never convert.** Adding 1,000 USD to 1,000 EUR produces 2,000 of nothing. Converting requires an exchange rate, and we have no rate source, no rate-date policy, and no mandate to invent one. A dashboard that silently applied yesterday's rate would present a figure the user cannot reconcile against their own accounts.

Every money aggregate is `GROUP BY currency`, and the API returns a list rather than a scalar:

```json
"outstanding": [
  { "currency": "USD", "amount": "12450.0000" },
  { "currency": "EUR", "amount":  "3200.0000" }
]
```

| Situation | UI behaviour |
| --- | --- |
| Single currency (the common case) | One figure, no currency selector, no visual overhead |
| Multiple currencies | Primary figure in the org currency, others listed beneath; currency filter appears on lists |
| Invoice in a non-org currency | Amount always rendered with its own currency code, never the org symbol |
| Cached customer totals | Organization currency only, disclosed via `totals_currency` (§6.1) |

The live sandbox is entirely USD, so **the multi-currency path will not be exercised by manual testing.** It gets dedicated fixtures with mixed-currency invoices and an explicit test that no endpoint ever returns a cross-currency sum.

### 7.4 Deleted and soft-deleted records *(§16)*

All three ledger tables carry `deleted_at`, set when the provider reports a record removed. Nothing is ever hard-deleted — audit logs and, from Phase 5, sent messages reference these rows.

| Query class | Treatment |
| --- | --- |
| Every money aggregate | `deleted_at IS NULL`, mandatory |
| Every list endpoint | Excluded; no `include_deleted` parameter exists |
| Invoice / customer detail by id | **404**, exactly as if it never existed |
| Metric inputs (counts, delays) | Excluded — a deleted invoice was withdrawn, not paid late |
| A payment against a deleted invoice | Excluded from delay statistics with its invoice |
| A live invoice under a deleted customer | **Must not happen silently.** Logged as a data-integrity warning; the invoice stays in money totals, because the money is still owed |

The predicate lives in the shared `collectable()` fragment (§8) so it cannot be forgotten in a new query — the same reasoning as the org-scope lint rule: correctness that depends on every future author remembering a `WHERE` clause is not correctness.

**Retention.** `RETENTION_SYNC_JOB_DAYS` and friends already exist in configuration. Phase 3 adds no purge job — deleting ledger history is a decision with legal weight and is not this phase's to make.

---

## 8. Repository and query design *(§17)*

| Module | Responsibility |
| --- | --- |
| `repositories/invoices.py` | List with filters, detail by id, summary aggregates, aging profile |
| `repositories/customers.py` | List with filters, detail, per-customer invoice and payment pages |
| `repositories/metrics.py` | Recompute queries: counts, delays, reliability inputs |
| `services/receivables.py` | Org timezone resolution, derived fields, currency grouping, Needs Attention ranking |
| `services/customer_metrics.py` | Orchestrates recompute; owns the 3-invoice threshold in exactly one place |
| `workers/metrics_tasks.py` | `recompute_customer_metrics`, enqueued after a successful sync |

### Conventions, inherited and non-negotiable

- `organization_id` is the **first positional argument** of every repository method — layer 1 of tenant isolation; the org-scope lint rule fails the build otherwise.
- Repositories return ORM objects or typed dataclasses; **services** compute derived fields. `days_overdue` is not a column and must not look like one.
- Async SQLAlchemy in the API, sync SQLAlchemy in Celery workers — never mixed. The metrics recompute is a worker path and uses the sync engine, as `SyncService` does.
- No provider-specific anything. These repositories read canonical columns; a Xero adapter would change nothing here.

### One shared predicate, one definition

The collectable/overdue predicate appears in the summary query, the list filter, the aging profile, the Needs Attention ranking, the customer aggregate, and the reliability score's overdue term. Six copies of a business rule about money is six chances to diverge.

```python
# repositories/invoices.py
def collectable(org_id):          # returns a list of SQLAlchemy criteria
    return [Invoice.organization_id == org_id,
            Invoice.deleted_at.is_(None),
            Invoice.status.in_((OPEN, PARTIALLY_PAID)),
            Invoice.balance > 0]

def overdue(org_id, today):
    return [*collectable(org_id), Invoice.due_date < today]
```

Composed as criteria rather than pasted SQL strings, so the query planner still sees the partial index and mypy still checks the columns.

---

## 9. API *(§18)*

Nine routes, every one a `GET`.

| Route | Returns | Role |
| --- | --- | --- |
| `GET /invoices` | Filtered, sorted, cursor-paginated list with derived state | MEMBER |
| `GET /invoices/summary` | Outstanding, overdue, due-soon, counts — per currency | MEMBER |
| `GET /invoices/aging` | Five buckets, amount and count, per currency | MEMBER |
| `GET /invoices/{id}` | Invoice + customer + allocations + derived fields | MEMBER |
| `GET /customers` | List with cached metrics; nulls sorted last | MEMBER |
| `GET /customers/{id}` | Profile + metrics + `metrics_computed_at` | MEMBER |
| `GET /customers/{id}/invoices` | That customer's invoices, paginated | MEMBER |
| `GET /customers/{id}/payments` | That customer's payments, including unapplied | MEMBER |
| `GET /receivables/attention` | Needs Attention shortlist with structured reasons | MEMBER |

`/invoices/aging` and `/receivables/attention` are **additions** to the route map; both are recorded in [API.md](./API.md) with their rationale, following the correction-recording discipline used in Phase 2 rather than silently extending the spec.

**Route ordering.** `/invoices/summary` and `/invoices/aging` must be registered **before** `/invoices/{id}`, or FastAPI's registration-order matching sends `summary` to the parameterised route and rejects it as a malformed UUID. Phase 2 hit exactly this with `/sync/history`.

### Conventions carried forward

- Every response model lists its fields explicitly — no `from_attributes` over a whole ORM object, so a column added later cannot leak.
- Money serialises as a **decimal string** with its currency, never a float. JSON numbers are IEEE 754 doubles and will silently misrepresent a large invoice.
- `404`, never `403`, for a resource in another organization — a `403` confirms the id exists and turns UUIDs into an enumeration oracle.
- The generated TypeScript client is regenerated and committed; determinism is already a CI gate.

---

## 10. UI *(§19)*

The web app currently has three primitives: `button`, `card`, `input`. Phase 3 adds a small, honest set — not a component library.

**Routes:** `/dashboard` (rewritten, real data) · `/invoices` · `/invoices/[id]` · `/customers` · `/customers/[id]`.

Navigation gains **Invoices** and **Customers**. That is the only navigation change — no redesign.

**New primitives:** `table` (responsive, horizontally scrollable) · `badge` (collection state, semantic colour) · `money` (decimal-string and currency aware) · `metric` (large figure + label + null state) · `empty-state` (the four cases from §2) · `select` (filter controls).

> **Two rules for the money component.**
> **Never parse to a JavaScript number.** The API sends `"12450.0000"` as a string precisely because `Number("12450.0000")` is a lossy step nobody would notice until an invoice was large enough. Format from the string via `Intl.NumberFormat` with the currency code the API supplied.
> **A null metric renders as text, never a dash.** "—" reads as zero to most people. The `metric` component takes an explicit `unavailableLabel` with no default, so shipping one without a considered message is a type error.

Data fetching follows the existing TanStack Query pattern in `lib/api.tsx`: one hook per endpoint, types from the generated client, no hand-written URL shapes. Server components are not introduced — the app is client-rendered with Clerk tokens attached per request, and changing that is not Phase 3's business.

---

## 11. Pagination *(§20)*

The existing cursor is a signed keyset anchored to `(created_at, id)`. That is correct for append-ordered lists and **insufficient** for Phase 3, which sorts by due date and balance.

> **The bug this prevents.** A keyset cursor must be anchored to the *same* columns the query sorts by. Sorting by `due_date` while paginating on `created_at` produces a cursor that does not describe a position in the result set: pages silently repeat rows and silently skip others. The failure is invisible — every page looks plausible on its own.

Generalise `Cursor` to carry the sort key alongside the tiebreaker, plus the sort identity it was minted under:

```
Cursor{ sort: "due_date",          // which ordering this cursor belongs to
        key:  "2026-07-01",        // last row's sort value; may be null
        id:   "01a0…" }            // stable tiebreaker, always present
```

Three properties preserved from the existing implementation, all of which matter:

- **Signed with `APP_SECRET`** — a tampered cursor is rejected, not executed against an unintended anchor.
- **Opaque** — clients cannot construct one, so the sort key is not frozen into a public contract.
- **Not a tenancy control** — it carries no organization and grants no access; isolation is the repository argument and RLS.

New: a cursor minted under one `sort` and replayed under another is a **400**, not a silently wrong page. And because `due_date` is nullable, every paginated ordering specifies `NULLS LAST` explicitly and the cursor comparison handles the null boundary — an untested null transition is exactly where keyset pagination breaks in practice.

Offset pagination remains unavailable, for the documented reason: the ledger is rewritten by background sync, and `LIMIT/OFFSET` against a table that gained rows between page 1 and page 2 double-counts.

---

## 12. Organization isolation *(§21)*

Phase 3 adds **no new isolation mechanism**. It inherits three independent layers and must not weaken any — a real risk, because this is the first phase to write complex multi-table joins and aggregate queries.

| Layer | Mechanism | Phase 3 obligation |
| --- | --- | --- |
| 1 — Signature | `organization_id` first positional argument | Every new repository method follows it |
| 2 — Lint | `tools/lint_org_scope.py` | Must stay clean; **no** `lint-org-scope: unscoped` markers added |
| 3 — RLS | `chase.organization_id` GUC, transaction-local | Already covers all three ledger tables from migration `0002` |

### The specific risks this phase introduces

- **Joins.** `invoices → customers` and `payments → invoices` need `organization_id` on **both** sides, not just the driving table. RLS would catch a leak, but a join predicate that relies on RLS to be correct is one `SET ROLE` away from being wrong.
- **Aggregates.** A `GROUP BY` that omits the org filter returns a cross-tenant total that looks entirely plausible — there is no row to inspect and notice is wrong. Aggregate endpoints get explicit two-org isolation tests, not just list endpoints.
- **The metrics worker.** It runs outside a request and must set the org GUC before touching a row, as `SyncService` does. A recompute that ran unscoped would silently write one tenant's statistics onto another's customers — the worst failure mode available in this phase, because it corrupts stored data rather than leaking a read.

The worker is scoped by construction: the task takes `organization_id` as its first argument and opens its session inside `sync_session_scope(org_id)`. There is no "recompute everything" variant.

---

## 13. Performance and indexes *(§22)*

The existing indexes were designed for these queries. The expectation is **no new index in Phase 3** — verified rather than assumed.

| Query | Index | Fit |
| --- | --- | --- |
| Summary, aging, Needs Attention | `ix_invoices_organization_open_due` (partial) | Exact — built for this |
| Invoice list by status + due date | `ix_invoices_organization_status_due` | Exact |
| Customer's invoices | `ix_invoices_organization_customer` | Exact |
| Customer's payments by date | `ix_payments_organization_customer_paid` | Exact |
| Payments for an invoice | `ix_payments_organization_invoice` | Exact |
| Customer list by name / search | `ix_customers_organization_name` | Prefix only; substring search will seq-scan |
| Invoice list sorted by balance | — | **Gap** — no index |

**Two known gaps, deliberately not pre-solved.** Sorting by balance and substring-searching customer names have no supporting index. Both are cheap at small-business ledger scale — the sandbox has 31 invoices; a large real ledger has thousands, not millions. Adding a trigram index and a balance index now is speculative work with permanent write-amplification cost.

Instead: a performance test seeds **10,000 invoices across 500 customers** in one organization and asserts `EXPLAIN` output for the summary, aging, and list queries uses the intended index, plus a wall-clock ceiling. If a gap becomes real, the test says so with evidence and the index is added with the measurement that justified it.

**The ceiling is inherited, not invented.** [IMPLEMENTATION_PLAN — Phase 3](./IMPLEMENTATION_PLAN.md) already specifies **invoice list p95 < 300 ms at 5,000 invoices**. This plan keeps that ceiling and doubles the volume it is measured at.

> **The N+1 that would be easy to write.** The invoice list shows a customer name per row. Loading invoices then fetching each customer is a 50-query page. The list query joins `customers` once and selects the name in the same pass; a test asserts a bounded query count regardless of page size.

---

## 14. Testing *(§23)*

Phase 2 ended at 222 backend and 15 frontend tests, all against real PostgreSQL as the non-owner role. Phase 3 continues that: no mocked database, no mocked RLS.

**Arithmetic correctness — the tests that matter most**
- Aging buckets sum exactly to overdue; `overdue + not_yet_due + no_due_date = outstanding`, to the cent, on a ledger seeded with awkward decimals.
- A partially-paid invoice contributes `balance`, not `amount`.
- Every money figure is `Decimal` end to end; a property test asserts no float appears in a response.

**The null contract — asserted, not assumed**
- A null due date yields `days_overdue: null` in every response shape, never `0`.
- Such an invoice appears in no overdue count, filter, badge, or figure, and does appear in outstanding and its own bucket.
- At 2 completed invoices all three behavioural metrics are `NULL`; at exactly 3 they become present. Tested from both sides.
- A customer with 1 paid invoice never yields a delay average — the fabrication case, tested explicitly.

**Timezone**
- An invoice due "today" is overdue for `Pacific/Auckland` and not yet overdue for `America/Los_Angeles`, at the same instant. This is the test that fails if anyone reaches for `CURRENT_DATE`.

**Currency**
- A mixed USD/EUR organization never receives a summed scalar from any endpoint.
- Cached customer totals in a non-org currency are excluded and disclosed, not silently added.

**Isolation**
- Two-organization fixtures against **every** new endpoint, aggregates included.
- The metrics worker run for org A leaves org B's cached columns untouched.
- Existing RLS-with-GUC-unset assertions extended to the new query paths.

**Pagination**
- Full traversal under each allowed sort returns every row exactly once — no repeats, no gaps — including across the null boundary of `due_date`.
- A cursor minted under one sort and replayed under another is a `400`.
- A tampered cursor is rejected.

**Frontend**
- The existing suite is node-only and transport-focused. Phase 3 adds pure-function tests for formatting and derivation helpers — money formatting from decimal strings, null-metric labelling, collection-state to badge mapping — extracted into plain modules exactly as `lib/sync-job.ts` was.
- Component rendering tests would require adding jsdom and a testing library. That is a real dependency decision and is **flagged in §17**, not made silently.

---

## 15. Implementation order

Each step ends green before the next begins.

1. Shared query fragments (`collectable`, `overdue`) + org-timezone resolution.
2. Generalized cursor (§11), with its tests, before any list endpoint depends on it.
3. `InvoiceRepository` + summary and aging aggregates.
4. `/invoices/summary`, `/invoices/aging` + isolation and arithmetic tests.
5. `/invoices` list with filters, search, sort, pagination.
6. `/invoices/{id}` detail.
7. `CustomerRepository` + `/customers`, `/customers/{id}`, sub-resources.
8. `metrics.py` + `CustomerMetricsService` + `recompute_customer_metrics` worker.
9. Wire the recompute into `SyncService`; verify against the live sandbox.
10. Needs Attention ranking + `/receivables/attention`.
11. Regenerate the API client; build UI primitives.
12. UI routes: dashboard, invoices, customers.
13. Performance test at 10,000 invoices.

---

## 16. Exit criteria *(§24)*

| # | Criterion |
| --- | --- |
| **E1** | A connected organization sees **real outstanding, overdue, and due-soon totals** on `/dashboard`, derived from synced data, correct to the cent, with the ledger's as-of time visible. |
| **E2** | Aging buckets **reconcile exactly**: five buckets sum to overdue; overdue + not-yet-due + no-due-date equals outstanding. Asserted by test, not inspection. |
| **E3** | The overdue predicate is evaluated in the **organization's timezone**, proven by a test where two organizations disagree about the same invoice at the same instant. |
| **E4** | An invoice with no due date has `days_overdue: null` everywhere, appears in **no** overdue figure, appears in outstanding, and is reachable through its own filter and aging bucket. |
| **E5** | A partially paid invoice contributes its **balance** to every money figure, is overdue on the same terms as an open invoice, and is excluded from delay statistics until settled. |
| **E6** | **No endpoint returns a cross-currency sum**, verified against a mixed-currency fixture. |
| **E7** | Soft-deleted invoices, customers, and payments are absent from every list, aggregate, and metric; their detail routes return **404**. |
| **E8** | Invoice list supports the allowlisted filters, search, and sorts, and **full cursor traversal under every sort returns each row exactly once**, including across the null-due-date boundary. |
| **E9** | Customer metrics are computed after a sync, and **all three behavioural metrics are `NULL` below 3 completed invoices** — asserted at both sides of the boundary. |
| **E10** | The reliability score matches the **AI.md formula exactly**, is explainable from stored inputs, and is recomputed with `metrics_computed_at` updated. |
| **E11** | Average payment delay uses `max(paid_at)` against `due_date`, retains negative delays, and is `NULL` when it cannot be honestly computed. |
| **E12** | Needs Attention returns a deterministic, **explainable** ranking with structured reasons — no prose assembled server-side, no AI. |
| **E13** | Every new endpoint passes **two-organization isolation tests**, aggregates included, and the metrics worker cannot write across tenants. |
| **E14** | A **10,000-invoice** organization serves dashboard, aging, and list queries using the intended indexes, within the stated ceiling, with no N+1. |
| **E15** | A freshly connected ledger with **zero qualifying customers** renders correctly everywhere — "not enough history" as a designed state, never a dash and never a fabricated zero. |
| **E16** | All existing gates stay green: pytest, vitest, ruff, ruff format, mypy, eslint, tsc, alembic check, both lint rules, secret scan, generated-client determinism. |
| **E17** | No AI, Gemini, Gmail, Stripe, or mobile code. **No new state-changing endpoint** — invariant I1 remains enforced by the absence of a route. |

### What Phase 4 inherits

Every field on `CollectionFacts` sourced from provider-synced data or customer behaviour is populated and tested by the end of this phase. What remains for Phase 4 is the communication block, promises, disputes, and the recommendation itself — all of which need tables that phase creates. `FactBuilder` should be assembling facts that already exist, not deriving them for the first time.

---

## 17. Decisions — approved 2026-08-27

All nine were approved before implementation began. Recorded here with the reasoning, so a
later reader sees what was decided and why rather than only the outcome.

| # | Decision | Status |
| --- | --- | --- |
| **D1** | **Cached customer totals are organization-currency only.** A customer invoiced in both USD and EUR gets a cached total covering only the org currency, disclosed via `totals_currency`, with per-currency detail computed live. The alternative is a schema change (per-currency rows) that this phase is not authorised to make. | **Approved.** Accept the limitation; never invent exchange rates. Revisit if a real multi-currency ledger appears. |
| **D2** | **Aging bucket boundaries** are 1–30 / 31–60 / 61–90 / 90+. Standard AR practice, but a business with 7-day terms may want tighter buckets. Hard-coded in Phase 3 rather than configurable. | **Approved.** Hard-coded in Phase 3; configurable only in a later phase. |
| **D3** | **Needs Attention weights** (0.5 / 1.0 / 1.5 / 2.0 / 2.5) are a judgement call, not a derived fact. They exist to be replaced by Phase 4. | **Approved.** Kept isolated in one module so Phase 4 can delete it cleanly. |
| **D4** | **`relationship_value` window is 12 months**, per AI.md. Dormant customers get `NULL` rather than `0`. | **Approved.** |
| **D5** | **Frontend component tests need jsdom + a testing library** — new dependencies. Phase 3 otherwise adds none. Without them, UI logic is tested only as extracted pure functions. | **Approved: deferred.** No new frontend dependency in Phase 3. Calculations live in pure, framework-independent modules and are tested as such. |
| **D6** | **`GET /invoices/timeline`, `/pause`, `/resume`, `/recommendation`, `PATCH /customers/{id}`, and the `risk` filter are deferred**, all for lack of the tables or columns they need. | **Approved.** Recorded in API.md. |
| **D7** | **Performance ceiling** — *resolved by an existing criterion.* [IMPLEMENTATION_PLAN — Phase 3](./IMPLEMENTATION_PLAN.md) already specifies **invoice list p95 < 300 ms at 5,000 invoices in one organization**. This plan tests at 10,000 (2× the documented volume) against that same ceiling, and proposes 200 ms for the summary and aging aggregates, which are single-index-scan queries and should be materially faster than a joined list page. | **Approved.** 200 ms confirmed for the summary and aging aggregates; the existing list p95 < 300 ms target is retained. |
| **D8** | **Invoice detail ships without a timeline**, diverging from the Phase 3 summary in IMPLEMENTATION_PLAN. Every source it would merge — messages, recommendations, actions — is a Phase 4/5 table. | **Approved.** No invoice timeline in Phase 3. |
| **D9** | **The onboarding flow is not re-opened.** The summary lists "onboarding completed end to end" as Phase 3 work; signup → organization → QuickBooks → sync progress already ships from Phases 1–2. Phase 3 changes only where it lands: a real dashboard instead of a placeholder. | **Approved.** Onboarding is not reopened; Phase 3 changes the post-integration destination to the real dashboard. |
