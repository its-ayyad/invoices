# Chase — Security, Privacy & Risk Register

> Status: **Phase 0 proposal.** Chase holds other companies' receivables ledgers and sends mail from their inboxes. The blast radius of a defect here is a customer's commercial relationships, not just our data.

---

## 1. Threat model in one paragraph

The assets are: tenant financial data (invoices, customers, balances), OAuth tokens for QuickBooks and Gmail (which are, functionally, keys to a company's accounting system and mailbox), email content, and the *ability to send mail as the user*. The realistic adversaries are: another tenant (accidentally or deliberately), an attacker with a stolen session, an attacker who can send an email to a monitored address (prompt injection), and an attacker who can replay or forge a webhook. Everything below maps to one of those.

---

## 2. Risk register

Severity is impact × likelihood for a product at this stage. **Phase** is when the mitigation must exist — not when it would be nice.

| # | Risk | Sev | Mitigation | Phase |
| --- | --- | --- | --- | --- |
| R1 | **Cross-tenant data access** — a missing `organization_id` predicate | Critical | Three layers: mandatory positional arg in every repository method, CI lint rule over `repositories/`, Postgres RLS as backstop. Isolation tests per resource. | 1 |
| R2 | **OAuth token theft from the database** | Critical | Envelope-encrypted at rest (§4), never returned by any API, never logged, `BYTEA` columns only. | 1–2 |
| R3 | **Two orgs bound to one QuickBooks realm** | Critical | Partial unique index on `(provider, external_company_id) WHERE status='CONNECTED'`; state→org binding on the OAuth callback. | 2 |
| R4 | **Sending a customer email without approval** | Critical | No send path exists that doesn't read an approved `collection_actions` row with a non-null `approved_by`; `approval_mode` CHECK-constrained to `MANUAL`; dedicated test. | 4–5 |
| R5 | **Duplicate dunning email to a customer** | High | Conditional-update state claim + stable `Message-ID` + pre-retry existence check ([INTEGRATIONS §3.4](./INTEGRATIONS.md)). | 5 |
| R6 | **Prompt injection via inbound customer email** | High | Output schema has no state-changing field; delimited data blocks; verbatim-quote verification; classification enters the domain only as typed rows ([AI §6](./AI.md)). | 5 |
| R7 | **Webhook forgery / replay** | High | Signature verification on raw body, constant-time compare; `webhook_events` unique on `(provider, external_event_id)`; timestamp tolerance where the provider supplies one. | 2 |
| R8 | **OAuth CSRF / connection hijack** | High | Random `state` bound in Redis to `{org, user, code_verifier}`, single-use, 10-min TTL; PKCE; exact redirect-URI match. | 2 |
| R9 | **Session token theft / replay** | High | Delegated to Clerk (short-lived JWTs, rotation, revocation). Our obligation is correct verification — R25. | 1 |
| R10 | **Entitlement bypass** (client asserts a plan) | High | Subscription state written *only* by the Stripe webhook worker; no API can write it; entitlement computed server-side per request. | 6 |
| R11 | **Privilege escalation within an org** (MEMBER changes billing/integrations) | High | `require_role` route dependencies; role read from DB per request, never from JWT; role-matrix tests. | 1 |
| R12 | **Harmful or fabricated content in a customer-facing email** | High | ContentGuard deterministic post-checks + banned-phrase list + template fallback + mandatory human approval ([AI §5](./AI.md)). | 4 |
| R13 | **Chasing a customer with an open dispute** | High | Policy rule P2 is terminal and pre-LLM; test-enforced. | 4 |
| R14 | **Account takeover via credential stuffing** | High | Delegated to Clerk: credential storage, lockout, bot protection, breached-password detection, optional MFA. Enable bot protection and breach detection in the Clerk dashboard — they are configuration, not defaults, and the setting is recorded in the runbook. | 1 |
| R15 | **PII/financial data in logs or error responses** | Medium | Structured logging with an explicit allowlist of fields; redaction filter for token-shaped strings; generic client error envelope; no stack traces past the boundary. | 1 |
| R16 | **SSRF / open redirect** via OAuth `redirect_uri` or return URLs | Medium | Redirect targets from config only; post-auth return paths validated against a relative-path allowlist. | 2 |
| R17 | **Stale authorization** after a role change or removal | Medium | Role and membership are read from our DB per request, never from the JWT — a demotion or removal takes effect on the caller's very next request regardless of token lifetime. | 1 |
| R18 | **Audit log tampering** | Medium | Append-only: application DB role has no UPDATE/DELETE grant on `audit_logs`. | 7 |
| R19 | **Denial of wallet** — unbounded LLM spend | Medium | Per-org token budget, fact-hash-gated regeneration, per-org AI rate limit, policy short-circuit. | 4 |
| R20 | **Mass-assignment on update endpoints** | Medium | Explicit Pydantic input DTOs with `extra="forbid"`; never `**payload` into a model. | 1 |
| R21 | **Dependency / supply chain** | Medium | Locked manifests, `pip-audit` + `pnpm audit` in CI, Dependabot, no unpinned base images. | 7 |
| R22 | **Backup exfiltration** | Medium | Encrypted backups; encryption key held outside the database so a dump alone yields no usable tokens (§4). | 9 |
| R23 | **CSRF on the web client** | Medium | The API accepts credentials **only** via an `Authorization: Bearer` header — never an ambient cookie — so cross-site requests cannot carry authentication. Strict CORS allowlist. This is a genuine simplification from the Clerk decision, not a hand-wave. | 1 |
| R24 | **Email deliverability / spoofing complaints** | Low–Med | Sending is via the user's own authenticated Gmail (their SPF/DKIM); our system mail has SPF/DKIM/DMARC on our domain. | 5–6 |
| R25 | **Clerk JWT verified incorrectly** — missing `azp`/`iss` check, or fallback to unverified decode on JWKS failure | **Critical** | All five checks in [API §1.2](./API.md) are mandatory and individually unit-tested, including a forged-token-from-another-instance case. JWKS failure fails closed. This is now the single most security-critical function we own. | 1 |
| R26 | **Clerk webhook forgery** → attacker-controlled user projection | High | Svix signature verification on the raw body with `CLERK_WEBHOOK_SECRET`; timestamp tolerance; `webhook_events` idempotency. Webhooks may only update identity fields — they can never grant a membership or change a role. | 1 |
| R27 | **Identity-provider outage or account lockout** | Medium (availability) | Accepted trade-off, documented. Already-issued JWTs verify locally against cached JWKS, so an in-flight session survives a brief Clerk outage; new logins do not. Domain data is keyed to internal `users.id`, so provider migration is a projection backfill, not a data migration. | 1 |
| R28 | **Invitation link abuse** — joining an org holding another company's ledger | High | Tokens single-use, hashed, short-TTL; acceptance requires an authenticated session whose **Clerk-verified** email matches the invitation; rate-limited; every acceptance audited. | 1 |

---

## 3. Tenant isolation — the specifics

Because R1 is the defining risk of a multi-tenant financial product, it gets three independent controls (detailed in [DATA_MODEL §2](./DATA_MODEL.md)):

1. **Signature-level:** `def get_invoice(organization_id: UUID, invoice_id: UUID)` — org first, positional, no default. A caller physically cannot forget it.
2. **CI-level:** a lint rule parses `repositories/` and fails on any `select()` over an org-owned model without an `organization_id` filter.
3. **Database-level:** RLS policies keyed to a per-transaction GUC set from the authenticated context.

Plus, at the API boundary: an org the caller doesn't belong to returns **404, never 403** — a 403 confirms existence and turns UUIDs into an enumeration oracle.

**Test requirement (blocking for Phase 1 exit):** a parametrized suite that, for *every* org-scoped endpoint, creates two orgs with data and asserts that org A's token cannot read, update, or act on org B's resources. New endpoints are added to the parametrize list; a missing entry fails a coverage assertion.

---

## 4. Cryptography

| Purpose | Mechanism |
| --- | --- |
| Passwords | **Not ours.** Clerk stores and verifies credentials; we never receive a password |
| Session tokens | **Not ours.** Clerk-issued JWTs, verified locally against cached JWKS ([API §1.2](./API.md)) |
| Provider tokens at rest | AES-256-GCM with a data key; the data key is wrapped by a KMS key in production (`ENCRYPTION_KEY_ARN`) or derived from `ENCRYPTION_KEY` in local/dev. `key_version` column enables rotation via re-wrap without downtime |
| Invitation tokens | 256-bit random, SHA-256 hashed at rest, single-use, short TTL |
| OAuth `state` | 256-bit random, Redis-bound to `{org, user, code_verifier}`, single-use |
| Webhook signatures | Provider-specified HMAC, `hmac.compare_digest` |
| Transport | TLS 1.2+ enforced; HSTS; no HTTP in production |

The encryption key never lives in the database. A database dump without the KMS key yields no usable QuickBooks or Gmail access — that separation is the point of R22.

---

## 5. Application security controls

- **Input validation:** Pydantic v2 DTOs with `extra="forbid"` on every request body, query, and path parameter. Response models are explicit, so a field can't leak by accident from an ORM object.
- **SQL injection:** SQLAlchemy parameterized queries only. Raw SQL is confined to migrations and reviewed.
- **Authorization:** route dependencies, never in-handler checks. A new endpoint without an auth dependency fails a test that enumerates the router and asserts each route declares one (or is on an explicit public allowlist).
- **Secrets:** all access through `config.py` (pydantic-settings). No `os.environ` elsewhere — enforced by lint. `.env` is git-ignored; `.env.example` carries placeholders only. A secret-scanning pre-commit hook and CI check run on every commit.
- **Security headers:** CSP, HSTS, `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options: DENY` on web responses.
- **Uploads:** none in V1 — deliberately, as it removes an entire vulnerability class.

---

## 6. Privacy & data handling

- **Data minimization.** We store the invoice and customer fields the product actually reasons over. We do **not** copy the user's mailbox: message sync is scoped to threads Chase initiated ([INTEGRATIONS §3.5](./INTEGRATIONS.md)).
- **No sale of data. No model training on customer content.** The LLM provider must be configured for zero-retention / training-opt-out, verified and documented before Phase 4 ships.
- **Sub-processors** (Clerk, LLM provider, Stripe, email provider, hosting) are listed publicly on `/security` and in the privacy policy — this is also a prerequisite for Google OAuth verification.
- **Retention defaults** (configurable, documented): audit logs 24 months · message bodies 24 months · webhook event payloads 30 days · sync job records 90 days · deleted-org data purged 30 days after deletion request · application logs 30 days.
- **Account & org deletion:** a request marks the org `deleted_at`, immediately revokes provider tokens at the provider, blocks all access, and schedules a hard purge after the grace window. Revoking upstream tokens *first* matters: a deleted account must not leave a live grant on someone's QuickBooks company.
- **Integration disconnect:** revokes the token upstream, zeroes the ciphertext columns, sets `DISCONNECTED`, and retains previously synced records unless the user also requests data deletion (they may be mid-collection on a real invoice).
- **Export:** `GET /api/v1/organizations/{id}/export` producing the org's data as JSON — required in practice for GDPR-style requests and cheap to build on existing serializers.

---

## 7. Content and communication safety

Chase writes messages that go to a third party (our user's customer) under our user's name. That asymmetry deserves explicit rules:

- Every outbound message requires a recorded human approval with a `user_id` (V1).
- ContentGuard blocks legal threats, fabricated commitments, AI self-reference, and any monetary figure not present in the fact set ([AI §5](./AI.md)).
- Frequency caps are policy-enforced (`min_days_between_reminders`, quiet hours, per-invoice escalation ceilings) so the system cannot produce a harassment pattern even across many invoices for one customer.
- Chase never claims to be a debt collector, never threatens credit reporting, and never implies legal proceedings.

**Not legal advice, recorded as a known unknown:** first-party B2B collections generally sit outside consumer debt-collection statutes, but rules vary by jurisdiction and by whether a receivable has been assigned. Before launch, counsel should confirm the position for target markets, and the banned-phrase list should be reviewed against that advice. This is a launch-checklist item in [IMPLEMENTATION_PLAN Phase 9](./IMPLEMENTATION_PLAN.md).

---

## 8. What is explicitly deferred

Not in V1, and knowingly so: enterprise SSO/SAML, SCIM, field-level encryption beyond tokens, HSM-backed key custody, SOC 2 audit (the controls above are chosen to make it achievable later, but the audit itself is not V1 work), IP allowlisting, and a bug bounty programme. Each is a scaling concern, not a correctness concern, for a product serving 2–30-person businesses.
