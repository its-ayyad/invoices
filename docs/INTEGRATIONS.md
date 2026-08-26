# Chase — External Integrations

> Status: **Phase 0 proposal.**
>
> ⚠️ **Verification rule.** Every concrete API detail below is marked as either **[design]** — our decision, stable — or **[verify]** — a claim about a third-party API that must be checked against current official documentation before the corresponding phase begins. Provider behaviour changes; nothing in this file is a substitute for the vendor docs at implementation time. No endpoint, field, scope, or limit is to be implemented from memory.

---

## 1. QuickBooks Online *(Phase 2)*

### 1.1 OAuth **[verify]**

Authorization Code flow with PKCE against Intuit's OAuth 2.0 endpoints.

| Item | Value / decision |
| --- | --- |
| Scopes | `com.intuit.quickbooks.accounting` (+ `openid profile email` only if we use Intuit sign-in, which V1 does **not**) |
| Redirect URI | `{APP_URL}/api/v1/integrations/accounting/quickbooks/callback`, registered per environment |
| Callback params | authorization `code`, `state`, and **`realmId`** — the company identifier we persist as `external_company_id` |
| Access token lifetime | ~1 hour **[verify]** |
| Refresh token lifetime | ~100 days, and **rotates** — a refresh may return a *new* refresh token that must be persisted, or the connection dies **[verify]** |
| Environments | Separate sandbox and production base URLs and app credentials **[verify]** |

**[design]** `state` is a random 256-bit value stored in Redis for 10 minutes bound to `{organization_id, user_id, code_verifier}`. The callback rejects unknown, expired, or already-used state. Without this binding, the callback is a CSRF hole that attaches an attacker's QuickBooks company to a victim's organization.

**[design] Token refresh strategy.** A single `refresh_connection_tokens` task holds a per-connection Redis lock, refreshes when `access_token_expires_at` is within a skew window, and persists both tokens plus the new expiry in one transaction. Every provider call goes through a wrapper that refreshes-then-retries exactly once on a 401. Concurrent refreshes on a rotating-refresh-token provider will invalidate each other, so the lock is mandatory, not an optimization.

A scheduled sweep refreshes connections whose refresh token is approaching expiry and marks `status = EXPIRED` with a user-facing notification when it cannot — a silently dead integration is the worst failure mode for this product.

### 1.2 Data sync **[verify]**

- Reads use the Query endpoint (SQL-like `SELECT` statements) and the change-data-capture endpoint for incremental pulls. Pagination via start-position/max-results, with a documented page cap **[verify]**.
- **Initial sync:** full pull of customers → invoices → payments, in that order (FK dependency), paged, with progress written to `sync_jobs.cursor` after each page so a crash resumes rather than restarts.
- **Incremental sync:** cursor = last successful `provider_updated_at` watermark; pull entities changed since, minus a safety overlap window (5 minutes) to tolerate clock skew and eventual consistency. Overlap is safe because upserts are idempotent.
- **Scheduled cadence:** every 30 minutes per connected org (configurable), plus webhook-triggered targeted syncs, plus a nightly full reconciliation that catches anything the deltas missed.

**[verify] Field mapping** — to be confirmed against the current API reference, but the expected shape:

| Chase | QuickBooks Invoice |
| --- | --- |
| `external_id` | `Id` |
| `invoice_number` | `DocNumber` |
| `amount` | `TotalAmt` |
| `balance` | `Balance` |
| `issue_date` | `TxnDate` |
| `due_date` | `DueDate` |
| `currency` | `CurrencyRef.value` |
| `customer_id` | resolved from `CustomerRef.value` |
| `provider_updated_at` | `MetaData.LastUpdatedTime` |

**[design] Status derivation.** QuickBooks does not expose a single "paid/overdue" status field the way our model does; payment state is derived from `Balance` versus `TotalAmt`, and overdue-ness from `DueDate`. Our mapper computes `PAID` (balance = 0), `PARTIALLY_PAID` (0 < balance < total), `OPEN` (balance = total), plus `VOID`/`DRAFT` where the provider indicates it **[verify]**. Overdue is never stored ([DATA_MODEL §4.4](./DATA_MODEL.md)).

**[design] Deletions.** Entities removed in QuickBooks surface through the change-data-capture feed; we set `deleted_at` and exclude them from all queries. We never hard-delete, because audit logs and sent messages reference them.

### 1.3 Webhooks **[verify]**

- Intuit signs webhook payloads with an HMAC using a per-app verifier token, delivered in a signature header **[verify — exact header name, algorithm, and encoding]**. Signature verification uses a constant-time comparison against the **raw request body**, which means the FastAPI handler must read `await request.body()` before any JSON parsing middleware touches it.
- Notifications identify *which entities changed*, not their new values. The handler therefore: verifies → persists `webhook_events` → enqueues a targeted sync for the named entity IDs → returns 200. Data always comes from an authenticated API read, never from the webhook body.
- Resolution from `realmId` → `accounting_connections` → `organization_id` happens in the worker, not the handler.
- Unknown or already-disconnected realms are recorded as `IGNORED` and return 200 — returning an error would cause the provider to retry a notification we will never want.

### 1.4 Rate limits and failures **[verify]**

Per-realm request-rate and concurrency limits exist and must be confirmed. **[design]** We implement: a per-realm token bucket in Redis sized below the documented limit, exponential backoff with jitter on 429/5xx (max 5 attempts), a circuit breaker that marks the connection `ERROR` and notifies the org after repeated failures, and per-page checkpointing so a partial sync is `PARTIAL`, not lost.

---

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
