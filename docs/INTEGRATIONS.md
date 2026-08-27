# Chase — External Integrations

> Status: **Phase 0 proposal.**
>
> ⚠️ **Verification rule.** Every concrete API detail below is marked as either **[design]** — our decision, stable — or **[verify]** — a claim about a third-party API that must be checked against current official documentation before the corresponding phase begins. Provider behaviour changes; nothing in this file is a substitute for the vendor docs at implementation time. No endpoint, field, scope, or limit is to be implemented from memory.

---

## 1. QuickBooks Online *(Phase 2)*

> **Verified 2026-08-27** against Intuit's OIDC discovery documents, Intuit's developer announcements, and current API guides. The full verification record — every behaviour, its source, and what breaks if it changes — lives in [PHASE_2_PLAN §2](./PHASE_2_PLAN.md). Marks below: **[V]** verified · **[C]** sources conflict, resolve in sandbox · **[S]** single source, provisional · **[design]** ours.
>
> **Four Phase 0 assumptions in this section were wrong and have been corrected.** They are called out inline rather than quietly edited, because the reason each was wrong is the useful part.

### 1.1 OAuth **[verified 2026-08-27]**

Authorization Code flow against Intuit's OAuth 2.0 endpoints, as a **confidential client**.

| Item | Value | Status |
| --- | --- | --- |
| Authorization endpoint | `https://appcenter.intuit.com/connect/oauth2` | **[V]** |
| Token endpoint | `https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer` | **[V]** |
| Revocation endpoint | `https://developer.api.intuit.com/v2/oauth2/tokens/revoke` | **[V]** |
| Sandbox vs production | **The OAuth endpoints above are identical for both.** Only the *API* base URL and the app credentials differ | **[V]** |
| API base URL | `sandbox-quickbooks.api.intuit.com` / `quickbooks.api.intuit.com`, path `/v3/company/{realmId}/` | **[V]** |
| Scope | `com.intuit.quickbooks.accounting` | **[S]** |
| Client authentication | `client_secret_post` / `client_secret_basic` | **[V]** |
| Redirect URI | `{API_URL}/api/v1/integrations/accounting/quickbooks/callback`, registered per environment | **[design]** |
| Callback params | `code`, `state`, and **`realmId`** — persisted as `external_company_id` | **[V]** |
| Access token lifetime | ~1 hour | **[S]** |
| **Reconnect URL** | **Mandatory in the developer portal since January 2026.** Ours is `{APP_URL}/settings/integrations` | **[V]** |

**⚠️ CORRECTION 1 — PKCE is not advertised.** Phase 0 specified "Authorization Code flow with PKCE". Intuit's OIDC discovery document **omits `code_challenge_methods_supported` entirely**, and advertises only `client_secret_post`/`client_secret_basic` — i.e. a confidential client. We still *send* `code_challenge`/`code_verifier` (S256) because it costs nothing and positions us if Intuit adopts it, but **PKCE is not counted as a security control**. The real controls are the Redis-bound single-use `state` and client authentication. Treating an unadvertised mechanism as a control would be self-deception.

**⚠️ CORRECTION 2 — the refresh-token model changed (Intuit announcement, November 2025).** Phase 0 recorded "~100 days". That policy is superseded:

| | Old | Current |
| --- | --- | --- |
| Maximum validity | 100 days | **5 years** |
| Rotation | on use | **every ~24–26 hours** |
| First expiries | — | **Oct 2028** (accounting scope) · **Feb 2027** (granular scopes) |

The operational consequence is the important part: because rotation is time-based rather than only use-based, **a connection that is idle between syncs can die on its own**. Phase 2 therefore implements a proactive keep-alive sweep, not merely refresh-on-demand. Whether the superseded refresh token has a grace period is **unconfirmed and must be established in sandbox** before the refresh path is trusted.

**✅ CORRECTION 2a — what the sandbox actually issues (observed 2026-08-27).** Correction 2 records Intuit's *announced* policy. The sandbox does not yet implement it. A live consent completed on 2026-08-26 23:57:25Z returned a refresh token expiring **2026-12-05 23:57:25Z — 101 days**, not five years:

| | Announced (Correction 2) | **Observed in sandbox, 2026-08-27** |
| --- | --- | --- |
| Refresh-token validity | 5 years | **~101 days** |
| Access-token validity | ~1 hour | ~1 hour (**confirms V13**, previously **[S]**) |

This is consistent with the announcement rather than contrary to it: accounting-scope tokens are stated to begin expiring **Oct 2028**, so the five-year model has not reached this realm yet. **Correction 2 is not withdrawn** — it remains the direction of travel and the reason the keep-alive sweep exists.

What it changes for us: **nothing in the code, and one thing in our assumptions.** No path may treat a refresh token as effectively permanent. `refresh_expiring_tokens` (`QUICKBOOKS_TOKEN_KEEPALIVE_HOURS`) is load-bearing today, not merely forward-looking — a connection left idle past ~100 days dies and requires the user to reconnect. This is an **empirical observation of one sandbox realm on one date**, not a documented Intuit guarantee, and it should be re-checked rather than relied upon.

It does **not** settle the grace-period question above, which remains open: observing the *issued* lifetime says nothing about what happens to a superseded token after rotation.

**[design] `state` and CSRF.** 256-bit random, stored in Redis for 10 minutes bound to `{organization_id, user_id, code_verifier}`, consumed with an atomic **`GETDEL`** — single-use by construction, with no window between read and delete for an attacker to race. The callback rejects unknown, expired, or replayed state.

Without this binding the callback is a confused deputy: an attacker completes their own Intuit consent, then induces a victim's authenticated browser to hit the callback carrying the attacker's `code` and `realmId`, binding the attacker's company to the victim's organization — or the reverse.

**[design] Token refresh.** A single `refresh_connection_tokens` task holds a **per-connection Redis lock**, refreshes within a skew window of expiry, and persists both tokens plus expiries in one transaction. Every provider call goes through a wrapper that refreshes-then-retries exactly once on a 401. **The lock is mandatory, not an optimization** — with a rotating refresh token, concurrent refreshes invalidate each other and permanently kill the connection.

A scheduled sweep refreshes connections approaching rotation, and marks `status = EXPIRED` with a user-facing notification when it cannot. A silently dead integration is the worst failure mode this product has.

### 1.2 Data sync **[verified 2026-08-27]**

| Item | Value | Status |
| --- | --- | --- |
| `minorversion` | **≥ 75 required**; versions 1–74 retired 2025-08-01. Omitting it silently falls back to the 2014 schema | **[V]** |
| Query pagination | `STARTPOSITION` / `MAXRESULTS`, **cap 1000** | **[V]** |
| CDC lookback | **30 days maximum** | **[V]** |
| Entities synced | **customers, invoices, payments — and nothing else** | **[design]** |

**⚠️ CORRECTION 3 — the 30-day CDC ceiling is a correctness constraint, not a footnote.** A connection idle longer than 30 days **cannot be caught up incrementally at all**; the deltas are simply unavailable, and a naive resume would skip the gap while reporting success. Phase 2 therefore forces a full reconciliation when the connection has been idle beyond a threshold set safely below that cap.

**⚠️ CORRECTION 4 — no nightly full reconciliation.** Phase 0 proposed "a nightly full reconciliation". At any scale that is a stampede across every connected organization, against a provider with a 500-request/minute per-realm ceiling. Replaced by **staggered periodic safety reconciliation**, plus the forced full resync above.

- **Initial sync:** full history — customers → invoices → payments (FK order), paged at 1000, ordered by `MetaData.LastUpdatedTime` so pagination stays stable while the ledger mutates. Progress checkpointed to `sync_jobs.cursor` after **each page**, so a crash resumes rather than restarts.
- **Incremental:** CDC, watermark = last successful `provider_updated_at` minus a 5-minute overlap for clock skew. The overlap is safe precisely because upserts are idempotent.
- **Steady state is webhook + CDC driven**, not polling.

**Field mapping** — re-confirmed against the minorversion-75 entity reference before the mapper is written:

| Chase | QuickBooks Invoice |
| --- | --- |
| `external_id` | `Id` |
| `invoice_number` | `DocNumber` |
| `amount` | `TotalAmt` |
| `balance` | `Balance` |
| `issue_date` | `TxnDate` |
| `due_date` | `DueDate` (nullable) |
| `currency` | `CurrencyRef.value` |
| `customer_id` | resolved from `CustomerRef.value` |
| `provider_updated_at` | `MetaData.LastUpdatedTime` |

**[design] Status derivation.** QuickBooks exposes no single paid/overdue field. The mapper computes `PAID` (balance = 0), `PARTIALLY_PAID` (0 < balance < total), `OPEN` (balance = total), plus `VOID`/`DRAFT` where the provider indicates it. **Overdue is never stored** ([DATA_MODEL §4.4](./DATA_MODEL.md)); a null `due_date` yields a null `days_overdue`, never `0`.

**[design] Currency.** Stored exactly as reported, per invoice. A foreign currency is **never** a reason to reject an invoice — that would silently omit money the business is owed.

**[design] Deletions.** Provider-side deletions surface through CDC or webhooks; we set `deleted_at` and exclude them everywhere. We never hard-delete, because audit logs and (from Phase 5) sent messages reference them.

### 1.3 Webhooks **[re-verified 2026-08-27 — format changed]**

> **⚠️ CORRECTION 5 — the legacy webhook format is past its removal deadline.**
> This section previously specified the legacy `eventNotifications` envelope
> (decision QB2) with an idempotency key derived from
> `(realmId, entity, operation, lastUpdated)` (QB3), because Intuit supplied no
> event id. Re-verification immediately before implementation found the
> CloudEvents migration deadline — **2026-07-31**, extended from 2026-05-15 —
> had already passed. **QB2 and QB3 are superseded by QB2a, QB3a, and QB10.**
> The originals are recorded struck-through in
> [PHASE_2_PLAN §3](./PHASE_2_PLAN.md): the reason a decision turned out wrong is
> the part worth keeping.

| Item | Value | Status |
| --- | --- | --- |
| Payload format | **CloudEvents v1.0 — required.** Legacy is not implemented | **[V]** |
| Signature header | `intuit-signature` | **[V]** |
| Algorithm | HMAC-SHA256 over the **raw body**, key = verifier token | **[V]** |
| Encoding | **base64** | **[V]** |
| Idempotency key | **`event.id`** from the envelope | **[V]** |
| Multi-company | **One request may carry events for several companies** | **[V]** |
| Delivery | Aggregated, not real-time. Respond within **3 seconds** | **[V]** |
| Exact field names | Sources conflict — see below | **[C]** |
| Retry schedule | One source cites 20/30/50 minutes; another documents none | **[C]** |

**The envelope.** `specversion`, `id`, `source`, `type`, `time`,
`datacontenttype`, plus a realm id and an entity id.

**[C] Field names are not settled.** Intuit's own CloudEvents sample app shows
`intuitaccountid` (realm) and `intuitentityid` (entity), with `type` as
`qbo.customer.created.v1`. A secondary migration guide shows `subject` for the
realm and `com.intuit.quickbooks.accounting.invoice.updated` for `type`, while
explicitly disclaiming its own accuracy. Object-vs-array is likewise ambiguous.

The parser **accepts both shapes** and logs which one arrived. A few extra lines
inside one isolated function buys immunity from the failure mode that matters: a
parser that silently drops every event because a field is spelled differently
than the docs implied. Live sandbox delivery settles it.

- Verification uses `hmac.compare_digest` against the **raw request body**, so
  the handler reads `await request.body()` before anything parses it — then
  parses **those same bytes**. (Phase 1 finding F9: a vendor helper may return
  `None` rather than the payload.)
- Notifications identify *which entities changed*, never their values. The
  handler verifies → records `webhook_events` → enqueues → returns 200.
  **Data always comes from an authenticated API read, never from the webhook
  body** — otherwise a leaked verifier token would let an attacker rewrite a
  ledger, defeating invariant I1.
- **Each event is routed on its own realm** (QB10). Assuming one realm per
  delivery would misroute another tenant's notification.
- `realmId` → `accounting_connections` → `organization_id` resolution happens in
  the **worker**, not the handler.
- Unknown or disconnected realms are recorded `IGNORED` and return 200 — an error
  would make Intuit retry a notification we will never want.

**[design] Idempotency (QB3a).** `event.id` is a provider-supplied UUID written
straight to `webhook_events.external_event_id`. Phase 1's
`U (provider, external_event_id)` then does exactly what it was built for — no
derived tuple, and no sandbox question gating whether it can be trusted.

### 1.4 Rate limits and failures **[verified 2026-08-27]**

| Item | Value | Status |
| --- | --- | --- |
| Per-realm request rate | **500 requests/minute** | **[V]** |
| Batch endpoint | 120 requests/minute/realm (since 2025-10-31) | **[V]** |
| Concurrency | **Sources disagree: 10 vs 40** | **[C]** |

We take **10** — correct under either reading, and being slower is strictly better than being throttled.

**[design]** A per-realm Redis token bucket sized below the documented limit; exponential backoff **with jitter** on 429/5xx (max 5 attempts, honouring `Retry-After`); a circuit breaker that marks the connection `ERROR` and notifies the organization after repeated failures; and per-page checkpointing so a partial sync is **`PARTIAL`, not lost**. Jitter is not decoration: without it, a provider outage makes every failed task retry in the same instant.

## 2. Xero — architecture only, not implemented *(post-V1)*

No Xero code is written in V1. What exists is the seam:

- `AccountingProvider` protocol + `provider` enum + provider registry.
- Canonical `RawCustomer`/`RawInvoice`/`RawPayment` models, with all QuickBooks-shaped normalization confined to `providers/accounting/quickbooks/mapper.py`.
- `accounting_connections` already carries `provider`, generic token columns, `external_company_id` (which maps to a Xero tenant ID), and a JSONB `cursor` on `sync_jobs` — no schema change is needed to add a second provider.
- A lint rule forbids importing the QuickBooks package from `services/`, `api/`, or `policy/`. This is the enforceable version of "do not hard-code QuickBooks behaviour into core business logic".

Known differences a Xero adapter will have to absorb (recorded now so the seam is shaped for them): tenant selection after consent (a user may authorize multiple organizations under one token), different pagination and rate-limit semantics, and different invoice status vocabulary. All of these are adapter-local under the current design.

---

## 3. Gmail *(Phase 5)* — the highest-risk integration

### 3.1 The scope decision, stated plainly

This is the single most consequential external constraint in the project, and it is a **product decision, not just a technical one**.

**[verify — Google's OAuth scope classification and verification requirements change; confirm current policy before Phase 5.]** Google classifies OAuth scopes as basic / sensitive / restricted. Broadly:

- `gmail.send` — send only, no read access. Believed to be classified **sensitive**: requires app verification and a brand review, but not the third-party security assessment. **[verify]**
- `gmail.readonly`, `gmail.modify`, `gmail.compose` — read access to mail content. Classified **restricted**: verification *plus* an annual independent security assessment (CASA), with real cost and lead time. **[verify]**

The consequence for Chase:

| Capability | Needs | Enables |
| --- | --- | --- |
| Send approved reminders from the user's address | `gmail.send` | §5 steps 1–13 of the spec |
| Read replies → payment promises, dispute detection, threading | a restricted read scope | §7, §8, and push sync |

So **spec §7 (payment promises) and §8 (dispute detection) cannot function on send-only scopes.** This must be surfaced to the user honestly rather than shipped as a feature that silently never fires.

### 3.2 Recommended approach: capability tiers

**[design]** The `EmailProvider.capabilities` property makes this a first-class product state instead of a hidden limitation.

| Tier | Scopes | Product behaviour |
| --- | --- | --- |
| **Tier 0 — Draft** | `gmail.compose` or dev-mode | Approved messages become **Gmail drafts**; the user sends them. The spec's required fallback for un-verified environments. |
| **Tier 1 — Send** | `gmail.send` | Approved messages are sent directly. Reply-dependent features are shown as unavailable, with an explanation, not hidden. |
| **Tier 2 — Send + Read** | `gmail.send` + a read scope | Full product: threading, reply ingestion, promise and dispute detection, push sync. |

Requested incrementally, so a user is never asked for mailbox read access before they have any reason to grant it. Granted scopes are read back from the token response and stored in `email_connections.scopes`/`capabilities` — we trust the **actual grant**, never our request, since Google's granular consent screen lets users deny individual scopes.

The UI reads capabilities and degrades explicitly: at Tier 1 the dispute-detection panel says "Connect read access to detect disputes automatically" rather than displaying an empty state that looks broken.

**[design] Alternative considered and deferred:** routing replies through a `Reply-To` address on our own inbound domain would enable promise/dispute detection with no restricted scope at all. It is rejected for V1 because it breaks the "email comes from and returns to the business's own inbox" property that makes this product trustworthy to the ICP, and because it fragments the customer's conversation across two systems. The seam (`EmailProvider` + `conversations.provider`) leaves it available later.

### 3.3 Setup requirements to document for the operator

A `docs/runbooks/google-oauth.md` will carry the checklist; the substance:

1. Google Cloud project; Gmail API enabled.
2. OAuth consent screen: External, publishing status Testing → In production. App name, logo, support email, **verified domain ownership**, homepage, **privacy policy URL**, **terms of service URL** — all required for verification, all needing the marketing routes (`/`, `/security`, and a privacy page) to exist first.
3. Authorized redirect URIs registered per environment, exact-match.
4. Justification text and a **demo video** showing exactly how each requested scope is used — required for sensitive/restricted verification **[verify]**.
5. If a restricted scope is requested: CASA security assessment, annual, paid, with lead time measured in weeks-to-months **[verify]**.
6. For push: a Cloud Pub/Sub topic, a push subscription pointed at `/api/v1/webhooks/gmail`, and the Gmail service account granted publish rights on the topic **[verify]**.

**Planning consequence:** verification is on the critical path to launch, not to development. Tier 0 (drafts) is the development and unverified-testing mode, controlled by `GMAIL_MODE=draft|send`. Phase 5 builds against Tier 0 and Tier 1; the verification application should be *submitted at the start of Phase 5*, not at launch prep, because the review clock runs independently of our engineering.

### 3.4 Sending **[verify]**

**[design]** `send_message` builds an RFC 2822 MIME message (base64url-encoded per the API's requirement **[verify]**), setting `In-Reply-To` and `References` from the conversation's last message so replies thread correctly in both the customer's client and the user's Gmail. The returned message ID and thread ID are persisted on `messages` and `conversations`.

**Idempotency of sending is the sharpest correctness problem in the product** — a retried job that double-sends a dunning email to a customer is a serious, visible failure. Defence:

1. `collection_actions.idempotency_key` is unique; the send task claims it by transitioning `APPROVED → SENDING` with a conditional `UPDATE`. A second worker's update affects zero rows and it exits.
2. A stable `Message-ID` header is generated once and stored before the send attempt.
3. On an ambiguous failure (timeout with no response), the task does **not** blindly retry: it queries the thread for a message bearing our stored `Message-ID` and only re-sends if absent. If read capability is unavailable to perform that check, the action is marked `FAILED` for manual review. Silence is preferable to a duplicate.

### 3.5 Reading and push **[verify]**

At Tier 2 only: `watch()` registers push notifications against the Pub/Sub topic and returns a `historyId`; the registration **expires and must be renewed** (believed ~7 days **[verify]**) by a scheduled task. Push notifications carry a `historyId`, not message content, so the worker pulls the history delta and fetches new messages. A periodic polling fallback covers missed or expired push registrations — push is an optimization, never the only path.

Only messages belonging to threads Chase started (matched by `threadId`) are ingested. **We do not read the user's general mailbox**, and the sync query is scoped accordingly. This is both a privacy commitment and a materially better verification story.

---

## 4. Stripe billing *(Phase 6)*

### 4.1 Plans **[design]**

| Plan | Price | Active-invoice cap |
| --- | --- | --- |
| STARTER | $19/mo | 25 |
| PRO | $39/mo | 150 |
| BUSINESS | $99/mo | 1,000 |

7-day trial on all plans in V1; no free tier. Price IDs come from `STRIPE_PRICE_STARTER|PRO|BUSINESS`; plan limits are a server-side constant keyed by plan enum, never read from Stripe metadata at request time (a metadata typo must not silently change entitlements).

### 4.2 Flow **[verify]**

Checkout Session in subscription mode with a trial period, `client_reference_id = organization_id`, and metadata carrying `organization_id`. Whether a payment method is collected up front during trial is an open product decision (see [IMPLEMENTATION_PLAN](./IMPLEMENTATION_PLAN.md)); the technical default is to collect it, with trial end behaviour configured to cancel if no method is present **[verify]**.

A Stripe **Customer** is created when the organization is created, not at checkout, so webhook events always resolve to an org.

Billing Portal sessions handle plan changes, payment-method updates, and cancellation — we do not rebuild those flows.

### 4.3 Webhook processing **[design]**

Events subscribed: `checkout.session.completed`, `customer.subscription.created|updated|deleted`, `invoice.paid`, `invoice.payment_failed`, `customer.subscription.trial_will_end`.

Three rules govern the handler, and together they eliminate the entire class of billing-state bugs:

1. **Verify the signature against the raw body** using the Stripe SDK's constructor with `STRIPE_WEBHOOK_SECRET`. Never `json.loads` first.
2. **Idempotency by `event.id`** in `webhook_events (provider, external_event_id)`.
3. **Never trust the event payload's subscription object.** Stripe events can arrive out of order, so on *any* subscription-affecting event the worker re-fetches the subscription from the API and upserts our row from that authoritative read, guarded by `stripe_event_seen_at`. This makes ordering irrelevant.

`invoice.payment_failed` → status moves to `PAST_DUE`, an in-app notification and a system email are sent, and access is retained during Stripe's dunning window (`FULL_WITH_BANNER` in [API §5](./API.md)). `customer.subscription.deleted` → `CANCELED` → read-only. `trial_will_end` → notification 3 days out.

**Local development:** `stripe listen --forward-to localhost:8000/api/v1/webhooks/stripe`, documented in the runbook.

### 4.4 What is not built

No invoice-payment processing for the user's *customers* — Chase never touches the money being collected. That is explicitly out of scope (spec §37) and is also the single largest reduction in our regulatory and security surface. The `payment_link` we display is the provider's own link.

---

## 5. LLM provider *(Phase 4)*

Behind `LLMProvider` ([ARCHITECTURE §6.3](./ARCHITECTURE.md)), selected by `LLM_PROVIDER`. `.env.example` ships `OPENAI_API_KEY` per spec §34.

**[verify]** Before implementation, confirm current model IDs, structured-output/JSON-schema support, pricing, rate limits, and — importantly — the provider's **data retention and training controls**, since customer email content and invoice data pass through this call. Zero-retention or training-opt-out configuration must be enabled and documented ([SECURITY §privacy](./SECURITY.md)).

Operational requirements: per-org monthly token budget, timeouts, one bounded retry, circuit breaker, and a deterministic fallback path so an LLM outage degrades the product rather than stopping it.

---

## 5.5 Clerk — authentication *(Phase 1)*

**[verify against current Clerk documentation before implementation.]**

Clerk is the identity provider ([ARCHITECTURE §3.2](./ARCHITECTURE.md)). We use **Clerk Users only** — not Clerk Organizations — so the integration surface is deliberately small: verify a token, keep a user projection current.

**Setup checklist for the operator** (→ `docs/runbooks/clerk.md`):

1. Separate Clerk instances (or applications) per environment; development, staging, and production must not share an instance, because `azp`/`iss` are the boundary between them.
2. Enable in the dashboard, and record that they are enabled: **bot protection**, **breached-password detection**, and email verification on signup. These are configuration, not defaults.
3. Configure allowed redirect/origin URLs per environment.
4. Session token lifetime: keep it short. Our authorization is re-read per request, so a short token costs us nothing.
5. Webhook endpoint → `/api/v1/webhooks/clerk`, subscribed to `user.created`, `user.updated`, `user.deleted`. Store the Svix signing secret as `CLERK_WEBHOOK_SECRET`.
6. Custom domain for production auth pages (avoids the `*.accounts.dev` origin in front of paying customers).
7. **[verify] Pricing** — MAU-based with a free tier; confirm current thresholds and per-MAU rates against the plan margins ($19–$99/mo) before launch, and model the cost at the top of the BUSINESS plan's seat count.

**Verification** is described in [API §1.2](./API.md). Two failure modes deserve naming because they are silent:

- **Omitting the `azp` check.** Verification still "passes" for a token minted by a different application on the same Clerk instance. Nothing in testing reveals this; only the negative test does.
- **Falling back to unverified decode when JWKS is unreachable.** A tempting availability fix that converts an outage into an authentication bypass. Fail closed.

**Webhook handling** follows the same shape as every other provider: Svix signature over the raw body, `webhook_events` row keyed on the Svix message ID, enqueue, 200. Webhook payloads may update **identity fields only** — a Clerk webhook can never grant a membership, change a role, or touch financial data. That constraint is enforced by the handler writing through a narrow `IdentityService.upsert_projection()` method, not by convention.

**Migration path off Clerk**, kept open at near-zero cost: domain rows key to internal `users.id`, and `clerk_user_id` is a single nullable-in-principle column. Replacing the provider is a projection backfill plus one verification function — not a data migration.

---

## 6. Transactional email *(Phase 1)*

System email (verification, password reset, digests) uses Resend or Postmark from our own domain with SPF/DKIM/DMARC configured. **Never the user's Gmail connection** — see [ARCHITECTURE §3.1](./ARCHITECTURE.md). In local development the provider is a console/file sink so no real mail is sent.

---

## 7. Integration risk summary

| Risk | Impact | Mitigation | Phase |
| --- | --- | --- | --- |
| Clerk JWT verified without `azp`/`iss` checks | Tokens from another app on the same instance accepted | Five mandatory checks, each with a negative test; fail closed on JWKS failure | 1 |
| Clerk per-MAU cost against thin plan margins | Margin erosion at scale | Model cost at BUSINESS-plan seat counts before launch; internal `users.id` keeps migration cheap | 1, 9 |
| Google verification not granted, or slow | Cannot send from user's Gmail at launch | Tier 0 draft mode ships first; submit verification at the *start* of Phase 5 | 5 |
| Restricted scope (CASA) cost/time | Promise & dispute detection unavailable | Capability tiers; honest UI degradation; features gated on `capabilities.can_read` | 5 |
| QuickBooks refresh-token rotation mishandled | Connections silently die | Locked refresh, persist rotated token, expiry sweep + user notification | 2 |
| Two orgs connect the same QBO realm | Cross-tenant financial data exposure | Partial unique index on `(provider, external_company_id)` | 2 |
| Duplicate webhook → duplicate send | Customer receives a reminder twice | `webhook_events` unique key + conditional-update send claim + `Message-ID` check | 2, 5 |
| Stripe events out of order | Wrong entitlement | Always re-fetch from API; never trust payload ordering | 6 |
| LLM outage or schema drift | Action Center empty | Policy-only fallback + template emails | 4 |
| Provider rate limits | Sync stalls | Per-realm token bucket, backoff, `PARTIAL` sync state, checkpointed cursors | 2 |
