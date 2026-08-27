# Chase — Phase 2 Plan: QuickBooks Online & the First Data Pipeline

> Status: **Steps 1-9 complete and tested (202 backend tests). Step 10 (live sandbox OAuth + sync) requires a browser and is outstanding.** Written 2026-08-27, after Phase 1 shipped (`173ea3c`, merged to `main` in PR #1).
> Companion documents: [ARCHITECTURE](./ARCHITECTURE.md) · [DATA_MODEL](./DATA_MODEL.md) · [API](./API.md) · [INTEGRATIONS](./INTEGRATIONS.md) · [SECURITY](./SECURITY.md) · [ENVIRONMENT](./ENVIRONMENT.md) · [IMPLEMENTATION_PLAN](./IMPLEMENTATION_PLAN.md)

---

## 0. What Phase 2 delivers

One flow, end to end:

```
Business owner → Connect QuickBooks Online → OAuth authorization
  → Chase receives permission → initial synchronization
  → customers imported → invoices imported → payments imported
  → normalized into Chase's canonical schema → stored in PostgreSQL
  → sync status visible in the web UI
```

**A business must never have to type its invoices into Chase.** The product's premise is that it reads a ledger the business already maintains. Manual entry is not a fallback path in Phase 2 and is not built.

**Explicitly not in Phase 2:** AI recommendations, the collection policy engine, Gmail, Stripe, mobile, auto-send, and any collection decision logic. Phase 2 produces *data*; Phases 3–5 act on it.

**Entities synced — exactly three:** customers, invoices, payments. Expenses, vendors, bills, purchase orders, estimates, payroll, inventory, journal entries, and every other QuickBooks entity are **out of scope**. They are not needed to decide whether an invoice is overdue, and each one added is a mapper, a table, a migration, and a permanent maintenance obligation.

### Invariants this phase must not weaken

Carried unchanged from Phase 1, and each has a test that fails if it regresses:

- **I1 — the provider is truth for money.** Phase 2 is the first phase where this becomes load-bearing rather than aspirational. Invoice amounts, balances, and paid status are written **only** by a sync path that read them from QuickBooks.
- Organization-level tenant isolation: mandatory `organization_id` arguments, the org-scope lint rule, and PostgreSQL row-level security.
- Audit logging on every mutating service.
- Idempotent webhook processing through `webhook_events`.
- Encrypted provider tokens, with the key outside the database.
- Fail-closed behaviour everywhere a credential or signature is involved.

---

## 1. Starting state — verified, not assumed

Inspected against `origin/main` on 2026-08-27.

### Must be built from scratch

Phase 0 designed these; Phase 1 did **not** implement them.

| Seam | Reality today |
| --- | --- |
| `AccountingProvider` protocol | Does not exist. `providers/` contains only `system_email/` |
| `RawCustomer` / `RawInvoice` / `RawPayment` | Do not exist |
| Provider-import lint rule | Does not exist. `tools/` holds org-scope, secret-scan, gen-secrets, clerk-check |
| AES-256-GCM token encryption | Does not exist. `core/crypto.py` covers invitation tokens only |

### Already in place — reuse, do not rebuild

| Asset | Consequence for Phase 2 |
| --- | --- |
| `cryptography==50.0.0`, `httpx==0.28.1` already pinned | **No new Python dependency is required for the adapter.** See §14 |
| `Settings.encryption_key_bytes()` | 32-byte key validation already written and tested |
| `webhook_events` + `U (provider, external_event_id)` | The duplicate-delivery defence exists |
| `WebhookProvider.QUICKBOOKS` enum value | **Already created in Phase 1** (plan C11). No `ALTER TYPE` migration needed |
| Two-GUC RLS + `after_begin` re-application | New tables follow the established pattern |
| `AuditService`, `core/ratelimit.py`, `core/pagination.py`, Celery `BaseTask` retry/backoff | All directly reusable |
| `api/v1/webhooks/clerk.py` | The structural template for the QuickBooks handler |

### Phase 1 findings that apply directly

From [IMPLEMENTATION_PLAN § Phase 1 build findings](./IMPLEMENTATION_PLAN.md):

- **F9** — a vendor SDK's `verify()` may return `None` rather than the payload. Verify, then parse the *same raw bytes* yourself.
- **F10** — `INSERT … RETURNING` is subject to `SELECT` policies, and SQLAlchemy's ORM flush always uses `RETURNING`. Every new table's INSERT and SELECT policies must express the same predicate.
- **F12** — ruff's `TC001`–`TC003` stay disabled; FastAPI and Pydantic resolve annotations at runtime.
- **F16** — nothing may assume a fixed path depth; the container layout differs from the repo.

---

## 2. Verification record

Every QuickBooks-specific behaviour Phase 2 depends on, with the source that established it and what breaks if it changes. Checked **2026-08-27**.

Marking follows the [INTEGRATIONS](./INTEGRATIONS.md) rule: **[V]** verified today against a live source · **[C]** sources conflict, resolve in sandbox · **[S]** single source, treat as provisional · **[D]** our design decision, stable.

| # | Behaviour | Status | Source | If it changes |
| --- | --- | --- | --- | --- |
| V1 | Authorize `https://appcenter.intuit.com/connect/oauth2`; token `https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer`; revoke `https://developer.api.intuit.com/v2/oauth2/tokens/revoke`. **Identical for sandbox and production** — only the API base URL and app credentials differ | **[V]** | Intuit OIDC discovery documents | OAuth breaks entirely; caught at connect time |
| V2 | **PKCE is not advertised.** `code_challenge_methods_supported` is absent from discovery. `token_endpoint_auth_methods_supported` = `client_secret_post`, `client_secret_basic` — a **confidential** client | **[V]** | Same | If PKCE is later required, we already send it (QB1) |
| V3 | **Refresh-token policy changed (Nov 2025).** Was 100 days. Now **5-year maximum, rotating every ~24–26 hours**. Accounting-scope tokens begin expiring **Oct 2028**; granular scopes **Feb 2027** | **[V]** | Intuit developer announcement, 2025-11-12 | Connections die silently — the worst failure mode this product has |
| V4 | **"Reconnect URL" mandatory** in the developer portal since **Jan 2026** | **[V]** | Intuit developer portal changelog | App submission is rejected |
| V5 | **CloudEvents v1.0 is REQUIRED.** The legacy `eventNotifications` format's migration deadline was **2026-07-31** (extended from 2026-05-15) and has passed. CloudEvents carries `specversion`, **`id`**, `source`, `type`, `time`, `datacontenttype`, plus realm and entity ids. Both formats use `intuit-signature` | **[V]** re-verified 2026-08-27 | Intuit sample app + migration guides | Superseded QB2/QB3 -> QB2a/QB3a/QB10 |
| V16 | **CloudEvents field names conflict between sources.** Intuit's sample: `intuitaccountid` / `intuitentityid`, `type` = `qbo.customer.created.v1`. Secondary guide: `subject`, `type` = `com.intuit.quickbooks.accounting.invoice.updated` (self-disclaimed). Object vs array also ambiguous | **[C]** | Two sources | The parser accepts BOTH shapes; live sandbox delivery settles it |
| V6 | Webhook signature: header `intuit-signature`, HMAC-SHA256 over the **raw body**, key = verifier token, value **base64**-encoded | **[V]** | Multiple corroborating sources | Every webhook 401s; fails closed, so safe |
| V7 | `minorversion` **≥ 75 required**; 1–74 retired 2025-08-01. Omitting it silently falls back to the 2014 schema | **[V]** | API guides | Fields silently disappear — the dangerous kind of breakage |
| V8 | Query pagination: `STARTPOSITION` / `MAXRESULTS`, **cap 1000**. CDC lookback: **30 days maximum** | **[V]** | API guides | The 30-day cap is a correctness constraint — see §8 |
| V9 | Webhooks are **aggregated, not real-time**; the endpoint must respond within **3 seconds** | **[V]** | API guides | Slow handler ⇒ dropped notifications |
| V10 | Rate limit **500 requests/min/realm**. Batch endpoint 120/min/realm (since 2025-10-31) | **[V]** | API guides | 429 storms |
| V11 | **Concurrency limit: sources say 10 vs 40.** Unresolved | **[C]** | Two guides disagree | We take **10** (QB4). Conservative side is safe either way |
| V12 | **Webhook retry schedule: one source cites 20/30/50 minutes; another says none documented** | **[C]** | Conflicting | Affects only how long a missed notification takes to reappear; reconciliation covers it |
| V13 | Access token lifetime ~1 hour | **[S]** | Single source | Refresh triggers on expiry-minus-skew, so a shorter life degrades gracefully |
| V14 | Scope `com.intuit.quickbooks.accounting` | **[S]** | Phase 0 + guides; one source wrote `com.quickbooks.accounting` | Consent fails immediately at connect |
| V15 | API base: `sandbox-quickbooks.api.intuit.com` / `quickbooks.api.intuit.com`, path `/v3/company/{realmId}/` | **[V]** | API guides | Caught on first call |
| V17 | **Sandbox still issues ~100-day refresh tokens, not 5-year.** A live consent on 2026-08-26 23:57:25Z returned `refresh_token_expires_at = 2026-12-05 23:57:25Z` — **101 days**. Access token ~1 hour, confirming V13 | **[V]** observed in sandbox 2026-08-27 | **Our own live sandbox connection**, not a document | Does not contradict V3: accounting-scope tokens begin expiring Oct 2028, so the 5-year model has not reached this realm. Makes the keep-alive sweep load-bearing **today** — an idle connection dies in ~100 days |

### The standing verification rule, restated for Phase 2

Carried from [IMPLEMENTATION_PLAN § The standing rule](./IMPLEMENTATION_PLAN.md) and **not weakened**:

1. **Nothing above is implemented from memory.** Every **[V]** row is re-checked against official Intuit documentation immediately before the code that depends on it is written.
2. Every **[C]** row is resolved **in the sandbox**, empirically, before the dependent code is trusted — not by picking whichever source reads more confidently.
3. Every **[S]** row is treated as provisional and confirmed at implementation.
4. **QB9 specifically requires re-verifying `minorversion=75` immediately before implementation.** Intuit retired 1–74 in August 2025; the floor moves.
5. A correction is recorded **here**, in this table, with the constraint that decided it — the same discipline that produced the Phase 1 findings F1–F16.
6. Dependency pins follow the existing policy: re-resolve against the live registry before installing, and record the constraint next to any pin that changes.

---

## 3. Approved decisions

Numbered **QB1–QB9** to avoid collision with the existing global decisions D1–D8 in [IMPLEMENTATION_PLAN § Open decisions](./IMPLEMENTATION_PLAN.md).

| # | Decision | Rationale |
| --- | --- | --- |
| **QB1** | **Send PKCE, but rely on Redis-bound single-use `state` + client authentication as the real control** | PKCE is not advertised (V2) and may be ignored. It costs nothing to send and positions us if Intuit adopts it. Treating an unadvertised mechanism as a security control would be self-deception |
| ~~**QB2**~~ | ~~Legacy webhook format for V1, isolated behind one parser function~~ **SUPERSEDED 2026-08-27 -> QB2a** | The legacy format's migration deadline (2026-07-31, extended from 2026-05-15) had **already passed** when implementation began. Kept, struck through, because the reason a decision was wrong is the useful part |
| ~~**QB3**~~ | ~~Idempotency key derived from `(realmId, entity, operation, lastUpdated)`~~ **SUPERSEDED 2026-08-27 -> QB3a** | Obsolete, and favourably: CloudEvents carries a real `id`. This removed what this plan called the highest-risk unknown in the phase |
| **QB4** | **Per-realm concurrency 10** | V11 is unresolved; 10 is correct under either reading. Being slower is strictly better than being throttled |
| **QB5** | **Proactive refresh / keep-alive for rotating refresh tokens**, subject to sandbox verification | V3 changed the model. Rotation every ~24–26h means an idle connection can die between syncs |
| **QB6** | **Reconnect URL = `{APP_URL}/settings/integrations`** | Mandatory since Jan 2026 (V4). Points at the screen that can actually fix the problem |
| **QB7** | **Do not persist raw QuickBooks JSON** | It is another company's financial data — a retention and breach liability with no Phase 2 consumer. Revisit only if mapper defects demand it |
| **QB8** | **Store invoice currency exactly as reported; never reject a foreign currency** | Rejecting an invoice because of its currency would silently omit money the business is owed. Presentation is Phase 3's problem |
| **QB9** | **Pin `minorversion=75`; re-verify immediately before implementation** | "Latest" is the floating-version trap the `postgres:18.6` pin exists to avoid. But the floor moves (V7), so the pin is re-checked, not trusted |
| **QB2a** | **CloudEvents v1.0 only. The legacy format is not implemented at all** | Approved 2026-08-27. Legacy is past its removal deadline; building it would ship dead code on day one |
| **QB3a** | **`event.id` from the CloudEvents envelope is the idempotency key**, stored in the existing `webhook_events.external_event_id` | A provider-supplied event id is exactly what `U (provider, external_event_id)` was designed for in Phase 1. No derived tuple, no sandbox question gating it |
| **QB10** | **One request may carry events for several companies. Iterate and route each event independently** | Approved 2026-08-27. Assuming one realm per delivery would misroute another tenant's notification -- a cross-tenant bug in the most security-sensitive handler we have |

### Product decisions

| # | Decision |
| --- | --- |
| **P1** | Initial sync imports **full relevant history**, not a recent window. A business's payment behaviour cannot be learned from 90 days |
| **P2** | Sync **customers, invoices, payments** — nothing else |
| **P3** | No expenses, vendors, bills, payroll, inventory, estimates, or journal entries |
| **P4** | Steady state is **webhook + incremental (CDC)** driven, not polling |
| **P5** | **No nightly full reconciliation for every organization.** Periodic safety reconciliation, plus a *forced* full resync when the connection has been idle beyond the CDC window (§8) |
| **P6** | Integration UI stays simple: status · connected company · last sync · record counts · sync now · error state · disconnect/reconnect |
| **P7** | Preserve every existing control — isolation, audit, encryption, provider abstraction, idempotency, fail-closed |
| **P8** | No AI, Gmail, Stripe, mobile, or collection decision logic |

---

## 4. OAuth architecture

Authorization Code flow, **confidential client** (V2). Scope `com.intuit.quickbooks.accounting` (V14).

```
[ADMIN] POST /integrations/accounting/quickbooks/connect
    → mint state (256-bit) + code_verifier
    → store in Redis, 10-min TTL, bound to {organization_id, user_id, code_verifier}
    → return { authorization_url }
                                    ↓ user consents at Intuit
GET /integrations/accounting/quickbooks/callback?code&state&realmId
    → GETDEL the state (atomic, single-use)
    → reject unknown / expired / replayed
    → exchange code at the token endpoint
    → bind realmId, encrypt tokens, persist, audit
    → enqueue the initial sync
    → redirect to /settings/integrations
```

### State and CSRF — §5 in the requested list

`state` is 256 bits from `secrets.token_urlsafe`, stored at `qbo:oauth:state:{state}` for 10 minutes, bound to `{organization_id, user_id, code_verifier, created_at}`, consumed with an atomic **`GETDEL`**.

**This binding is the entire CSRF defence, and its absence is not a small bug.** Without it the callback is a confused deputy: an attacker completes their *own* Intuit consent, then induces a victim's authenticated browser to hit the callback with the attacker's `code` and `realmId`. The victim's organization is now bound to the attacker's QuickBooks company — or, worse in the other direction, the victim's company is bound into an organization the attacker controls. `GETDEL` rather than `GET` + `DELETE` because a replay window between the two is exactly what an attacker races.

PKCE (`S256`) is sent per QB1 and **is not counted as a control**.

---

## 5. Token storage, refresh, and expiry

### Storage

New AES-256-GCM helpers in `core/crypto.py` — additive; the invitation-token code is untouched.

```
encrypt_token(plaintext, key, aad) -> bytes    # nonce || ciphertext || tag
decrypt_token(blob, key, aad) -> str
```

`aad` binds ciphertext to `{organization_id, provider, connection_id}`. A token row copied to another tenant **fails to decrypt** rather than working — an exit criterion tests exactly this.

Columns are `BYTEA`, never `TEXT`. `key_version SMALLINT` enables re-wrap rotation without downtime. Key from `ENCRYPTION_KEY` locally, KMS-wrapped in production. Tokens appear in no log line, audit metadata, API response, or `__repr__`.

### Refresh — §12

A single `refresh_connection_tokens` task holds a **per-connection Redis lock**, refreshes when within skew of `access_token_expires_at`, and persists **both** tokens plus expiries in one transaction. Every provider call goes through a wrapper that refreshes-then-retries **exactly once** on a 401.

**The lock is mandatory, not an optimization.** With a rotating refresh token, two concurrent refreshes invalidate each other and permanently kill the connection.

### Keep-alive (QB5)

V3 changed the model: rotation every ~24–26 hours, not merely on use. A sweep therefore refreshes connections approaching their rotation window **even when idle**, and marks `status = EXPIRED` with a user-facing notification when it cannot.

**Sandbox must establish, before this code is trusted:** whether the superseded refresh token has a grace period, whether rotation is time-based or use-based, and what an expired refresh returns.

> **Partially resolved by sandbox observation, 2026-08-27 — see V17.**
>
> The question above was open when this section was written, and it is recorded here as it stood. What the sandbox has now settled is the **issued lifetime**: a refresh token minted 2026-08-26 23:57:25Z expires 2026-12-05 23:57:25Z, i.e. **~101 days, not the announced 5 years**. V3's policy is not wrong — accounting-scope tokens are stated to begin expiring Oct 2028 — but it has not reached this realm, so **no code may assume a long-lived refresh token**. That makes the keep-alive sweep in this section a present-tense requirement rather than future-proofing.
>
> **Still open:** grace period for a superseded token, and what an expired refresh returns. Neither is answered by observing an issued lifetime, and neither has been exercised in sandbox yet.

---

## 6. Realm binding

`realmId` from the callback → `accounting_connections.external_company_id`. Two partial unique indexes:

```sql
U (organization_id, provider) WHERE status <> 'DISCONNECTED'
U (provider, external_company_id) WHERE status = 'CONNECTED'
```

The second **blocks two Chase organizations from connecting the same QuickBooks company**. Without it, one tenant's users would see another's invoices through the sync path — a cross-tenant leak that no amount of RLS would catch, because both rows would legitimately belong to their own organizations. Violation ⇒ `409 REALM_ALREADY_CONNECTED`, audited.

---

## 7. Provider abstraction and canonical models

```
providers/accounting/
├── base.py          # AccountingProvider protocol + canonical models
├── registry.py      # provider enum -> implementation
└── quickbooks/
    ├── client.py    # HTTP, auth, retry, throttle, pagination
    ├── mapper.py    # QBO JSON -> canonical.  NOTHING ELSE MAY IMPORT THIS
    └── webhook.py   # legacy-format parser (QB2)
```

Canonical frozen dataclasses in `base.py`: `RawCustomer`, `RawInvoice`, `RawPayment`, `ProviderTokens`, `ConnCtx`, `SyncCursor`, `Page[T]`, `ChangeNotification`.

**No QuickBooks vocabulary crosses this boundary** — no `DocNumber`, no `TotalAmt`, no `MetaData`, no realm ids in service signatures.

**Enforcement, not convention:** a new `tools/lint_provider_imports.py` fails CI when `providers.accounting.quickbooks` is imported from `services/`, `api/`, `policy/`, or `repositories/`. It ships with a deliberately-violating fixture and a test asserting the rule **rejects** it — the same discipline as `lint_org_scope.py`, for the same reason: a rule nobody has watched fail is a rule nobody knows still works.

### Mapping — §17

| Chase | QuickBooks Invoice |
| --- | --- |
| `external_id` | `Id` |
| `invoice_number` | `DocNumber` (not unique — providers permit duplicates) |
| `amount` / `balance` | `TotalAmt` / `Balance` |
| `issue_date` / `due_date` | `TxnDate` / `DueDate` (**nullable**) |
| `currency` | `CurrencyRef.value` (QB8 — stored as reported) |
| `customer_id` | resolved from `CustomerRef.value` |
| `provider_updated_at` | `MetaData.LastUpdatedTime` |

**Status derivation happens in the mapper**, because QuickBooks exposes no single paid/overdue field: `PAID` (balance = 0), `PARTIALLY_PAID` (0 < balance < total), `OPEN` (balance = total), plus `VOID`/`DRAFT` where indicated.

**Overdue is never stored.** It is derived per [DATA_MODEL §4.4](./DATA_MODEL.md), in the organization's timezone. A null `due_date` yields a null `days_overdue` — **never 0**. `null` and `0` mean different things and must stay distinguishable all the way to the UI.

Every field above is re-confirmed against the minorversion-75 entity reference before the mapper is written (V7, QB9).

---

## 8. Synchronization

### Initial full sync — §7, P1

Order is **customers → invoices → payments**, forced by foreign keys. `MAXRESULTS` 1000 (V8), ordered by `MetaData.LastUpdatedTime` so pagination stays stable while the ledger mutates underneath it. The cursor is checkpointed to `sync_jobs.cursor` **after every page**, so a crash resumes instead of restarting.

Full history (P1), not a recent window.

### Incremental — §8, P4

CDC endpoint, watermark = last successful `provider_updated_at` **minus a 5-minute overlap** for clock skew and eventual consistency. The overlap is safe precisely because upserts are idempotent.

### The 30-day CDC ceiling is a correctness constraint

V8 caps CDC lookback at 30 days. **A connection idle longer than that cannot be caught up incrementally at all** — the deltas simply are not available, and a naive resume would silently skip everything in the gap while reporting success.

Per P5:

- **Periodic safety reconciliation** — a staggered, low-frequency full pass per connection, not a nightly stampede across every organization.
- **Forced full resync** when `now - last_synced_at` exceeds a threshold set safely below the CDC window (25 days against a 30-day cap).

---

## 9. Webhooks — §9, §10, §11 *(revised 2026-08-27)*

> **Decision history — superseded, not overwritten.** QB2 chose the legacy
> `eventNotifications` envelope, and QB3 derived an idempotency key from
> `(realmId, entity, operation, lastUpdated)` because Intuit supplied no event
> id. Re-verification immediately before implementation found the legacy
> format's migration deadline — **2026-07-31**, extended from 2026-05-15 — had
> **already passed**. QB2a, QB3a, and QB10 replace them. The original reasoning
> is kept struck-through in §3 because the reason a decision turned out wrong is
> the part worth keeping.

```
POST /api/v1/webhooks/quickbooks
  read raw body
  → verify intuit-signature: HMAC-SHA256(verifier, raw_body), base64, compare_digest
  → parse THOSE SAME BYTES as CloudEvents v1.0
  → for EACH event:
        external_event_id = event.id          (QB3a)
        realm             = per event         (QB10)
        webhook_events.record_if_new()
  → commit → enqueue a targeted sync per realm → 200, under 3 seconds
```

**Enqueue-only.** No domain work in the handler (V9). Realm → organization
resolution happens in the **worker**, not the handler.

**Data always comes from an authenticated read, never from the webhook body.**
A notification names *which* entity changed, never its new values. A handler that
wrote financial data straight from a payload would defeat invariant I1 and hand
anyone with a leaked verifier token the ability to rewrite a customer's ledger.

**Idempotency (QB3a).** `event.id` is a provider-supplied UUID and goes straight
into `webhook_events.external_event_id`. Phase 1's `U (provider,
external_event_id)` then does exactly the job it was built for. The derived tuple
is gone, and with it the sandbox question that gated trusting it.

**Multi-company deliveries (QB10).** One request may carry events for several
QuickBooks companies. Each event is recorded and routed on its own realm.
Treating the first realm as authoritative for the whole batch would misroute
another tenant's notification — a cross-tenant bug in the most security-sensitive
handler in the system.

**[C] The exact field names are not fully settled, and the parser reflects that.**
Intuit's own CloudEvents sample app shows `intuitaccountid` (realm) and
`intuitentityid` (entity), with `type` as `qbo.customer.created.v1`. A secondary
migration guide shows `subject` for the realm and
`com.intuit.quickbooks.accounting.invoice.updated` for `type` — and explicitly
disclaims its own accuracy. Whether the body is a bare object or an array is
likewise ambiguous between the two.

The parser therefore **accepts both shapes**: either realm field, either entity
field, both `type` conventions, and either a single object or an array. That
costs a few lines inside the one isolated parser function and removes the failure
mode that actually matters — a parser that silently drops every event because a
field is spelled differently than the documentation suggested. It logs the shape
it received, so **live sandbox delivery is what settles this**, and the log says
which variant arrived.

## 10. Reliability — §13, §14, §15, §16, §18

| Concern | Mechanism |
| --- | --- |
| Rate limits | Per-realm Redis token bucket sized **below** 500/min (V10), reusing `core/ratelimit.py`. Concurrency **10** (QB4) |
| Backoff | Exponential with jitter on 429/5xx, max 5 attempts, honouring `Retry-After`. Jitter matters: without it, a provider outage makes every failed task retry in the same instant |
| Circuit breaker | Repeated failure ⇒ connection `ERROR` + user notification |
| Job lifecycle | `QUEUED → RUNNING → SUCCEEDED \| PARTIAL \| FAILED` |
| Per-connection lock | Redis lock, TTL > job timeout — prevents interleaved upserts on one connection |
| Stale-write guard | Upsert by `(organization_id, provider, external_id)` with `ON CONFLICT DO UPDATE`, **guarded by `provider_updated_at`**, so an out-of-order page cannot overwrite newer data with older |
| Interrupted workers | `task_acks_late` (already configured) redelivers; checkpointed cursor + idempotent upserts make resumption safe |
| Partial syncs | A run that fetched some pages then failed is **`PARTIAL`, not `FAILED`** — the difference between "retry the rest" and "start over" |

### Deletions — §19

Provider-side deletion arrives via CDC or webhook ⇒ set `deleted_at`, exclude from every query. **Never hard-delete.** Audit logs reference these rows today, and sent messages will from Phase 5.

---

## 11. Schema — §20

Five tables, per [DATA_MODEL §4.3–4.4](./DATA_MODEL.md): `accounting_connections`, `customers`, `invoices`, `payments`, `sync_jobs`. One Alembic revision, `0002_quickbooks`.

```sql
-- natural keys
U (organization_id, provider, external_id)              -- customers, invoices
U (organization_id, provider, external_id, invoice_id)  -- payments: invoice in the key
                                                        -- handles split payments idempotently
-- read paths
IX (organization_id, status, due_date)
IX (organization_id, customer_id)
IX (organization_id, due_date)
   WHERE balance > 0
     AND status IN ('OPEN','PARTIALLY_PAID')
     AND deleted_at IS NULL   -- serves the Action Center and the daily sweep,
                              -- the two hottest queries in the product
```

RLS on all five, following Phase 1's pattern — **including symmetric INSERT and SELECT policies (F10)**, because SQLAlchemy's flush always uses `RETURNING` and an asymmetric pair fails with a message that points at the wrong policy.

Money is `NUMERIC(18,4)` — never float, never integer minor units. Currency is `CHAR(3)` per invoice (QB8).

---

## 12. API — §21

```
GET    /api/v1/integrations                                    connection status
POST   /api/v1/integrations/accounting/quickbooks/connect      → {authorization_url}  [ADMIN]
GET    /api/v1/integrations/accounting/quickbooks/callback     OAuth redirect target
POST   /api/v1/integrations/accounting/disconnect              + upstream revoke      [ADMIN]
POST   /api/v1/integrations/accounting/sync                    → {sync_job_id}        [ADMIN]
GET    /api/v1/integrations/accounting/sync/{job_id}
GET    /api/v1/integrations/accounting/sync/history
POST   /api/v1/webhooks/quickbooks                             signature-authenticated
```

No client-supplied organization identifier anywhere (API §2) — the org still comes from the caller's membership. Rate limit `POST /sync` at 6/hour/org.

**Every new endpoint is added to the isolation-coverage and audit-coverage parametrize lists.** Those suites fail when an endpoint is missing from them, which is what stops them decaying into green tests that cover a shrinking fraction of the API.

---

## 13. UI — §22, P6

`/settings/integrations`, deliberately small:

- Connection status badge · connected company name · last sync time · record counts (customers / invoices / payments)
- **Sync now** · error state with a plain-language cause · disconnect / reconnect

`/onboarding` gains its QuickBooks step and a sync-progress screen polling `sync/{job_id}`. `packages/api-client` is regenerated by `make gen-client`; hand-editing remains a CI failure.

---

## 14. Dependencies

**Expected: none.** `httpx==0.28.1` and `cryptography==50.0.0` are already pinned and sufficient for the adapter, the OAuth exchange, and AES-GCM.

**We deliberately do not adopt `intuit-oauth` or `python-quickbooks`.** The security-critical surface here is OAuth state binding, token encryption, and webhook signature verification — the same reasoning that led Phase 1 to verify Clerk JWTs itself rather than take an SDK: the exit criteria demand negative-case tests over code we own.

If a dependency does prove necessary, the existing policy applies unchanged — re-resolve against the live registry, pin exactly, and record the constraint that decided the version.

---

## 15. Security risks — §23

| Risk | Control |
| --- | --- |
| CSRF on callback ⇒ attacker's company bound to a victim's org | Redis-bound single-use `state` (`GETDEL`) |
| Two orgs connect one realm ⇒ cross-tenant ledger leak | `U (provider, external_company_id) WHERE status='CONNECTED'` |
| Token theft from a database dump | AES-256-GCM, key outside the DB, AAD tenant-bound |
| Forged webhook injecting financial data | HMAC verification **and** never trusting the payload — always re-fetch |
| Tokens in logs | Existing redaction + a log-capture test |
| Refresh race permanently killing a connection | Per-connection Redis lock |
| SSRF via `realmId` | Strict validation; the realm is never interpolated into a host |
| A silently dead integration | Expiry sweep + `EXPIRED` status + user notification |

---

## 16. Testing — §24

- **Intuit sandbox company** for the live path and for resolving every **[C]** and **[S]** row in §2.
- **`FakeAccountingProvider`** in `chase/testing/`, alongside the existing `FakeSystemEmailProvider`. **CI must not depend on Intuit's availability** — a suite that fails when a vendor has an incident teaches everyone to ignore it.
- Recorded sandbox fixtures for mapper tests, with tokens and company identifiers scrubbed.
- Property test: run the full sync twice ⇒ **zero row changes**, proven by row-hash comparison.
- Negative tests mirroring Phase 1's auth suite: forged signature, replayed delivery, out-of-order page, expired token mid-sync, worker killed mid-sync.

---

## 17. Implementation order

Approved sequence. Each step is independently verifiable; nothing later is started before the step it depends on is proven.

```
 1. QuickBooks OAuth (connect + callback + state binding)
 2. Connection persistence (accounting_connections + realm binding)
 3. Token encryption + refresh + keep-alive
 4. Provider abstraction (protocol, registry, import lint rule)
 5. Canonical models + mapper
 6. Initial full sync (checkpointed)
 7. Incremental sync (CDC + watermark + overlap)
 8. Webhook ingestion (verify → persist → enqueue)
 9. Sync jobs, retries, locking, PARTIAL handling
10. API endpoints
11. Integrations UI
12. Sandbox verification of every [C] and [S] row
```

---

## 18. Exit criteria

Phase 0's nine, plus four the verification work made necessary.

*Data correctness*
- [ ] Sandbox company connects; customers, invoices, and payments sync with correct amounts, balances, dates, and derived status
- [ ] Re-running a full sync changes **no rows** (row-hash comparison)
- [ ] An out-of-order page cannot overwrite newer data with older (`provider_updated_at` guard, tested directly)

*Resilience*
- [ ] Killing the worker mid-sync and restarting resumes from the checkpoint — no duplicates, no gaps
- [ ] Provider 429/5xx backs off and leaves the job **`PARTIAL`, not `FAILED`**
- [ ] A connection idle beyond the CDC window recovers via forced full reconciliation **(new — V8)**

*Auth and tokens*
- [ ] An expired access token refreshes transparently mid-sync, and the **rotated refresh token is persisted**
- [ ] Decrypting a token row copied to another organization **fails** (AAD binding) **(new)**

*Isolation and integrity*
- [ ] A second organization cannot connect the same realm
- [ ] A replayed webhook produces exactly one processed event and no duplicated data
- [ ] The cross-org isolation and audit-coverage suites pass **with the new endpoints included**
- [ ] The provider-import lint rule fails on its deliberate fixture **(new)**

*Fixtures*
- [ ] `make seed` gains ledger fixtures: varied payment behaviour, invoices across every state, partial and split payments, **an invoice with no due date**, and **a customer with exactly one completed invoice** — so Phases 3 and 4 are built against the missing-data cases from the start rather than discovering them later **(new, sharpened)**

---

## 19. Blockers requiring action outside this repository

| # | Blocker | Owner |
| --- | --- | --- |
| B1 | Create the Intuit developer app; obtain **sandbox and production** client id/secret | You |
| B2 | Register the redirect URI per environment | You |
| B3 | Register the **Reconnect URL** — mandatory since Jan 2026 (V4, QB6) | You |
| B4 | Enable the webhook endpoint and obtain the **verifier token** | You |
| B5 | Create/populate a **sandbox company** with enough history to exercise P1 | You |
| B6 | A public tunnel (ngrok) for webhook delivery to localhost | You |
| B7 | **Sandbox questions that gate code:** does the superseded refresh token have a grace period (QB5); is the webhook tuple stable across redeliveries (QB3); what is the real concurrency ceiling (V11) | Resolved together during step 12 |
| B8 | Carried from Phase 1: `ruff`/`mypy` blocked by Application Control; GNU `make` not installed | You |
