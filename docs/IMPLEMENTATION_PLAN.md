# Chase — Implementation Plan

> Status: **Phase 1 complete and merged. Phase 2 approved, not yet implemented.**
> Phase 1: see "Phase 1 — build findings" for what the build changed about this document.
> Phase 2: the approved plan lives in [PHASE_2_PLAN](./PHASE_2_PLAN.md); the section below is the summary.
> Strategy: **MVP-first.** The phase sequence below is ordered so that the smallest shippable version of the product — connect QuickBooks, see your receivables, get a defensible recommendation, approve a draft, send it from your own Gmail — is feature-complete at the end of Phase 5. Everything after that is expansion.
> Each phase has **exit criteria** that are checkable, not aspirational. A phase is not done when the code exists; it is done when its criteria pass.

---

## 0. The MVP, defined

The MVP is exactly these eleven capabilities. Nothing else ships in it.

| # | Capability | Phase |
| --- | --- | --- |
| 1 | Clerk authentication | 1 |
| 2 | Organization onboarding | 1, 3 |
| 3 | QuickBooks connection | 2 |
| 4 | Customer / invoice / payment synchronization | 2 |
| 5 | Dashboard | 3 |
| 6 | Invoice and customer views | 3 |
| 7 | Deterministic collection policy | 4 |
| 8 | AI recommendations | 4 |
| 9 | AI-generated email drafts | 4 |
| 10 | Human approval workflow | 4 |
| 11 | Gmail draft/send integration | 5 |

**Explicitly out of the MVP** — deferred, not cancelled. Each already has a seam in the architecture; none gets an implementation until its phase:

| Deferred | Existing seam | Phase |
| --- | --- | --- |
| Stripe billing | `SubscriptionService`, entitlement dependencies | 7 (test mode) / 10 (live) |
| Inbound Gmail reading, promise detection, dispute detection | `EmailProvider.sync_messages`, `capabilities`, `payment_promises`, `disputes` | 8 |
| Mobile (Expo) | `packages/api-client`, one REST API, no web-only endpoints | 9 |
| Xero | `AccountingProvider` protocol + provider enum | — |
| Outlook / Microsoft Graph | `EmailProvider` protocol + capabilities | — |
| Auto-send | `collection_actions` state machine + `organizations.approval_mode`, CHECK-constrained to `MANUAL` | — |
| SMS / WhatsApp | `messages` channel column | — |
| Multi-org membership UI | `memberships` join table + `U (user_id)` | — |
| Advanced analytics | `audit_logs` as event source | — |

**Rule: the existence of an abstraction is not a reason to implement what sits behind it.** A protocol with one implementation is the correct state of the codebase until a second implementation is actually needed.

---

## 1. Phase sequence and rationale

```
0  Architecture ✅
1  Foundation ✅ ────────┐
2  QuickBooks  ← approved │
3  Core product          ├─ MVP
4  Policy + AI           │
5  Gmail (send/draft) ───┘
6  MVP hardening & launch readiness   ← first external users
7  Billing (Stripe, test mode)
8  Gmail inbound intelligence
9  Mobile (Expo)
10 GA (Stripe live, production app reviews, store listings)
```

Four deliberate changes from the Phase 0 draft sequence:

1. **Stripe moves from Phase 6 to Phase 7, behind hardening.** Billing is not part of the value proposition being tested. Building entitlement gates before anyone has used the product means guessing at plan boundaries and then rewriting them. Until Phase 7, `BILLING_ENABLED=false` and no entitlement dependency exists on any route.
2. **Gmail splits in two.** Phase 5 is the minimum viable send/draft path — the thing that makes the approval workflow mean something. Reply ingestion, promise detection, and dispute detection move to Phase 8. This is the single largest scope reduction in the plan: it removes Gmail restricted-scope read access, Pub/Sub push subscriptions and their renewal, the polling fallback, inbound classification, and the injection-hardening corpus from the MVP critical path.
3. **Mobile moves from Phase 8 to Phase 9, after billing.** No mobile code is written in the MVP. The architecture that makes mobile cheap later — one REST API, `packages/api-client` generated from OpenAPI, no web-only endpoints, no cookie-dependent auth — is built in Phase 1 and enforced from Phase 1. `apps/mobile/` is not created.
4. **Hardening (was Phase 7) moves ahead of Stripe as Phase 6**, and absorbs the MVP-relevant half of the old Phase 9. The MVP goes in front of real businesses' real receivables; it is hardened before it does, not after billing exists.

Two adjustments carried over from the Phase 0 draft, both still correct:

- **Google OAuth verification is submitted on day one of Phase 5.** The review clock runs independently of our engineering and it gates send mode. Building against `GMAIL_MODE=draft` with a test-user allowlist while the application is in review costs nothing and saves weeks. The MVP is not blocked on verification completing — draft mode is a first-class, shippable mode.
- **Fixture seeding lands as early as the schema allows.** It is now split: org/user fixtures in Phase 1, ledger fixtures (customers, invoices, payments across every state) in Phase 2 when those tables first exist. This is a direct consequence of incremental migrations, and it still achieves the original goal — Phases 3 and 4 are never blocked on a live QuickBooks sandbox connection.

### 1.1 Migration strategy: incremental, not schema-first

The Phase 0 draft created every table in the Phase 1 migration. **That is reversed.** Each phase ships its own Alembic revisions, creating only the tables that phase's code actually reads or writes.

Why the reversal is worth the extra migrations:

- A table with no code is an unreviewed table. Columns get named, typed, and constrained months before anything exercises them, and the errors surface as a data-model rewrite under deadline.
- `alembic check` and the org-scope lint rule are only meaningful against tables that have repositories. A schema-first migration makes both tools green while proving nothing.
- Phase 1's own exit criteria become checkable: *no table exists in the database beyond the Phase 1 set* is an assertion; "all tables exist" is not.

The trade-offs are accepted explicitly: more revisions to maintain, a linear `down_revision` chain that must not fork, and cross-phase foreign keys that must be added in the phase owning the *referencing* table. [DATA_MODEL §6](./DATA_MODEL.md) already contains the rules that make this safe (expand → migrate → contract; standalone migrations for `ALTER TYPE ... ADD VALUE`; backfills as idempotent Celery tasks, never inside a migration).

**Table ownership by phase:**

| Phase | Tables created |
| --- | --- |
| 1 | `users`, `organizations`, `memberships`, `invitations`, `audit_logs`, `webhook_events` |
| 2 | `accounting_connections`, `customers`, `invoices`, `payments`, `sync_jobs` |
| 3 | *(none — Phase 3 is read paths and UI over Phase 2 tables)* |
| 4 | `ai_recommendations`, `collection_actions`, `notifications` |
| 5 | `email_connections`, `conversations`, `messages` |
| 6 | *(none)* |
| 7 | `subscriptions` |
| 8 | `payment_promises`, `disputes` |
| 9–10 | *(none)* |

Phase 4 builds `CollectionPolicy` rules P2 and P3 (active dispute, active promise) against a `FactBuilder` that reports `active_dispute = False` and `active_promise = None`, because those tables do not yet exist. **The rules and their property tests are written and passing in Phase 4 anyway** — the safety rules must exist before the tables that feed them, not after. Phase 8 wires the real sources in behind the same fact fields, and the Phase 4 tests keep passing unchanged. This is the one place where building ahead of the data is correct, and it is deliberate.

---

## Phase 0 — Architecture ✅

**Delivered:** [ARCHITECTURE](./ARCHITECTURE.md) · [DATA_MODEL](./DATA_MODEL.md) · [API](./API.md) · [AI](./AI.md) · [INTEGRATIONS](./INTEGRATIONS.md) · [SECURITY](./SECURITY.md) · [ENVIRONMENT](./ENVIRONMENT.md) · this plan.

Repository confirmed empty (one commit, `README.md` only). No existing code, configs, or agent rules to accommodate.

**Retained without change:** Clerk authentication · one organization per user in V1 · PostgreSQL row-level security · repository-level organization scoping · audit logging from day one · the three provider abstractions (`AccountingProvider`, `EmailProvider`, `LLMProvider`) · the deterministic AI policy architecture (facts → policy → allowed set → optional model call → validator → human approval).

### 0.1 Companion-document edits — complete

Applied before any application code, so Phase 1 starts from a consistent document set rather than one carrying known contradictions:

| Document | Change |
| --- | --- |
| [AI.md](./AI.md) | `CollectionFacts.days_overdue` → `int \| None`; new `days_since_issue` field; the **null rule** (no `None → 0` coercion, anywhere); new **§2.1** on absent facts; rules **P5a** and **P8b** added to the policy table; P8 and P13 gained explicit not-`None` guards; "skipping is not passing" made explicit and P5a made terminal; `ReasonCode` gained `NO_DUE_DATE_ON_RECORD` and `NO_PAYMENT_HISTORY`; the `<3 completed invoices` threshold extended from the score to the delay statistics that P8 reads; two ContentGuard rows added; prompt rendering of absent facts specified; two rows added to the §7 "structurally prevented" column; eval corpus gained both scenarios |
| [ENVIRONMENT.md](./ENVIRONMENT.md) | `COLLECTION_NO_DUE_DATE_AGE_DAYS`, `COLLECTION_UNKNOWN_HISTORY_GRACE_DAYS`, `COLLECTION_MIN_CUSTOMERS_FOR_DECILE` added with rationale, plus a row in §12; `postgres:18.6` / `redis:8` with the exact-tag pinning rationale |
| [ARCHITECTURE.md](./ARCHITECTURE.md) | Tech table → PostgreSQL 18 / Redis 8; new **§3.4** recording the four pinned runtimes, the "18 is a version choice, not a feature dependency" constraint, and the Redis client/server version split |
| [DATA_MODEL.md](./DATA_MODEL.md) | Header → PostgreSQL 18; the SQL three-valued-logic note explaining why a null `due_date` excludes itself from overdue queries with no special-casing; `days_overdue` derived-values row; the `<3 invoices → all three columns NULL` rule on `customers` |
| [API.md](./API.md) | `due_date` and `days_overdue` documented as nullable in every invoice response, with the client rendering contract and the guarantee that `?status=overdue` never returns one |

One consistency defect was found and fixed while re-checking: P8 read `average_payment_delay_days` unguarded, so on a customer with no history it would have compared against `None`. P8 now carries an explicit not-`None` condition and P8b covers the case it no longer handles.

---

## Phase 1 — Foundation ✅

Monorepo, backend skeleton, database, Clerk authentication, organizations, memberships, invitations, audit logging, base UI shell.

### 1.A Database tables

Six tables. Nothing else is created.

| Table | Why it is in Phase 1 |
| --- | --- |
| `users` | The Clerk user projection. Every other table's actor column references `users.id`, never `clerk_user_id` |
| `organizations` | Tenancy root. FK target of every org-owned table in every later phase |
| `memberships` | Authorization. Carries `role` and the `U (user_id)` constraint that is the entire one-org-per-user enforcement |
| `invitations` | Hashed single-use tokens, TTL, verified-email-match acceptance |
| `audit_logs` | Append-only, wired into every mutating service from the first commit |
| `webhook_events` | **Required by Phase 1, not borrowed from later.** The Clerk webhook consumer needs `U (provider, external_event_id)` for duplicate-delivery defence; that constraint is the whole mechanism |

**Enum types created in Phase 1:** `member_role` (`OWNER`/`ADMIN`/`MEMBER`), `actor_type` (`USER`/`SYSTEM`/`WEBHOOK`), `org_tone` (`FRIENDLY`/`PROFESSIONAL`/`FIRM`), `approval_mode` (`MANUAL`/`AUTO`, with the V1 `CHECK (approval_mode = 'MANUAL')`), `webhook_provider` (all four values — see C11), `webhook_status`.

**RLS** is enabled on the org-owned tables that exist: `memberships`, `invitations`, `audit_logs`. `users` is not org-owned; `organizations` is protected by membership resolution rather than a self-referential policy.

**Explicitly not created:** `subscriptions`, `accounting_connections`, `email_connections`, `customers`, `invoices`, `payments`, `conversations`, `messages`, `ai_recommendations`, `collection_actions`, `payment_promises`, `disputes`, `notifications`, `sync_jobs`.

### 1.B Build

*Repository and toolchain*
- Repo layout per [ARCHITECTURE §4](./ARCHITECTURE.md), **minus `apps/mobile/`** — not created in the MVP.
- `Makefile` (`bootstrap`, `up`, `migrate`, `seed`, `dev`, `test`, `lint`, `gen-client`); `docker-compose.yml` (postgres, redis, api, worker, beat); `.env.example`.
- CI: ruff, mypy (strict on `services/` and `policy/`), eslint, tsc, pytest, vitest, `alembic check`, secret scan, the org-scope lint rule.

*Backend skeleton*
- FastAPI app factory; middleware chain per [API §1.3](./API.md); one error envelope; `structlog` JSON logging with request IDs; `GET /health` (liveness, no dependency checks) and `GET /ready` (DB + Redis).
- `config.py` (pydantic-settings) as the only place `os.environ` is read, including the boot-time validation of `CLERK_AUTHORIZED_PARTIES` and `CLERK_ISSUER`.
- Async session factory (asyncpg) for requests, sync session factory (psycopg) for workers, one set of declarative models — [ARCHITECTURE §3.3](./ARCHITECTURE.md).
- Celery app, beat schedule, retry/backoff base task class, job logging. No domain tasks yet beyond invitation email dispatch.

*Database*
- SQLAlchemy models and Alembic revisions for the six tables in §1.A.
- RLS policies; per-transaction `chase.organization_id` GUC set from the authenticated context; migration role bypasses.
- `tools/lint_org_scope.py` plus its deliberately-failing fixture.
- Append-only grants on `audit_logs` (no `UPDATE`/`DELETE` for the application role).

*Clerk integration*
- Clerk application + dev instance; JWT verification against JWKS with Redis-cached keys and background refresh; **all five mandatory claim checks** ([API §1.2](./API.md)): signature by `kid`, `iss`, `azp`, `exp`/`nbf`, `sub`.
- Unknown-`kid` refetch, rate-limited so a forged-`kid` flood cannot amplify against Clerk. JWKS-unavailable fails closed with 401.
- `IdentityService`: user projection with just-in-time upsert on first authenticated request, reading verified claims only.
- `POST /webhooks/clerk` with Svix signature verification on the raw body, `webhook_events` persistence, enqueue-only handling of `user.created` / `user.updated` / `user.deleted`.
- `@clerk/nextjs` on web with Clerk-hosted auth pages.

*Domain*
- `OrganizationService`: create (one per user, 409 on a second), settings, memberships, role matrix, invitations.
- `AuditService` wired into every mutating service from day one. Retrofitting audit coverage costs far more than starting with it.
- Transactional email provider behind `EMAIL_PROVIDER`, console sink locally. Invitation mail only — this is the *system email* path and shares no code with the Gmail integration ([ARCHITECTURE §3.1](./ARCHITECTURE.md)).

*Web*
- Next.js shell: marketing routes, Clerk auth pages, authenticated app layout, shadcn setup, `/onboarding` (org creation step only — the QuickBooks step lands in Phase 2), `/settings/members`.
- `packages/api-client` generated from the OpenAPI schema by `make gen-client`, consumed by web. Hand-editing is a lint failure. **This package is the entire reason mobile is cheap in Phase 9, and it is built now.**

*Fixtures*
- `make seed`: a demo organization, an owner, an admin, a member, and a pending invitation. Ledger fixtures follow in Phase 2 when those tables exist.

### 1.C Bootstrap and dependency installation

Run in this order. **Step 0 is not optional** — it is what makes the pins in this document trustworthy on the day they are used rather than the day they were written.

**0 — Re-verify before installing anything.**
```bash
# Confirm the toolchain is present and at the intended versions
python --version        # expect 3.13.x   (NOT 3.14 — Celery)
node --version          # expect v24.x    (NOT 26 — not LTS)
pnpm --version          # expect 11.x
uv --version            # expect 0.12.x
docker --version

# Re-resolve the pins in this document against the live registries.
# A pin that is yanked, unavailable, or superseded gets corrected HERE,
# with the constraint that decided it recorded next to it.
```

**1 — Repository skeleton and configuration.**
```bash
git checkout -b phase-1-foundation
# apps/api/, apps/web/, packages/api-client/, packages/tsconfig/, tools/
# Makefile, docker-compose.yml, .env.example   ← NO apps/mobile/
cp .env.example .env && make gen-secrets      # APP_SECRET, ENCRYPTION_KEY
```

**2 — Python dependencies.** `uv lock` resolves the whole graph and **fails loudly on a conflict** — which is exactly how the `redis`/`kombu` incompatibility surfaces rather than silently resolving to something ancient. Treat a resolution failure as information.
```bash
cd apps/api
uv init --python 3.13
uv add fastapi==0.141.1 'uvicorn[standard]==0.52.4' 'sqlalchemy[asyncio]==2.0.52' \
       alembic==1.19.1 asyncpg==0.31.0 'psycopg[binary]==3.3.4' \
       pydantic==2.13.4 pydantic-settings==2.15.0 \
       'celery[redis]==5.6.3' redis==6.4.0 \
       'pyjwt[crypto]==2.13.0' cryptography==50.0.0 svix==2.0.0 \
       structlog==26.1.0 httpx==0.28.1
uv add --dev ruff==0.16.4 mypy==2.3.1 pytest==9.1.1 pytest-asyncio==1.4.0
uv lock && uv sync          # lock BEFORE sync; a failed lock is a finding, not a blocker to route around
```

**3 — Node dependencies.**
```bash
cd ../..                                    # repo root
pnpm init && pnpm add -w -D typescript@6.0.3 eslint@10.9.0 typescript-eslint@8.67.0 \
                            @types/node@26.2.0 vitest@4.1.11 @playwright/test@1.62.1
cd apps/web
pnpm add next@16.3.2 react@19.2.8 react-dom@19.2.8 @clerk/nextjs@7.8.0 \
          @tanstack/react-query@5.102.0 zod@4.4.3
pnpm add -D tailwindcss@4.3.3               # v4: CSS-first, no tailwind.config.js
pnpm dlx shadcn@4.19.0 init
```
Do **not** float React: `@clerk/nextjs@7.8.0` peers `react: ~19.2.3`, which rejects 19.3.

**4 — Infrastructure, schema, and run.**
```bash
make up          # docker compose: postgres:18.6, redis:8, api, worker, beat
make migrate     # alembic upgrade head  → the six tables of §1.A, and nothing else
make seed        # demo org + owner/admin/member + one pending invitation
make gen-client  # OpenAPI → packages/api-client (deterministic; committed)
make dev         # api (reload) + web (next dev) + worker
make lint && make test
```

**5 — Prove the pins, then commit the lockfiles.** `uv.lock` and `pnpm-lock.yaml` are committed. They, not this document, are the source of truth once Phase 1 begins; this document explains *why* each pin is what it is, which is the part a lockfile cannot record.

### 1.D Exit criteria

*Functional*
- [ ] A user can sign up through Clerk, land in onboarding, create an org, invite a colleague, and have that colleague join — on web.
- [ ] A second `POST /organizations` from the same user returns 409, not a second org.
- [ ] An invitation cannot be accepted by a session whose verified email differs from the invited address.
- [ ] A user with no membership receives `409 ONBOARDING_REQUIRED`, and the web client routes them to `/onboarding`.

*Authentication — all preserved from the Phase 0 draft*
- [ ] JWT verification tests pass, including the negative cases: wrong `iss`, wrong `azp`, expired, bad signature, unknown `kid`, and JWKS-unavailable — the last must return 401, never fall through to unverified decoding.
- [ ] A forged Clerk webhook (bad Svix signature) is rejected and cannot create or alter a user.
- [ ] A replayed Clerk webhook with the same event ID produces exactly one processed event.
- [ ] First authenticated request from a user whose webhook hasn't arrived yet succeeds via JIT upsert, and the later webhook converges on the same row.

*Isolation and authorization*
- [ ] Cross-org isolation suite passes for every org-scoped endpoint that exists; the coverage assertion fails if an endpoint is missing from it.
- [ ] Role matrix tests pass for OWNER/ADMIN/MEMBER on every protected route.
- [ ] With the `chase.organization_id` GUC unset, a query against an org-owned table returns **zero rows, not all rows** — RLS proven live, not merely declared.
- [ ] The org-scope lint rule fails CI on a deliberately unscoped fixture query.

*Audit and data handling*
- [ ] Every mutating endpoint writes an `audit_logs` row; a coverage test enumerates mutating routes and fails on any that does not.
- [ ] `UPDATE` and `DELETE` on `audit_logs` as the application role raise `InsufficientPrivilege`.
- [ ] Invitation tokens are stored hashed; the plaintext token appears in no log line and no database column (asserted by a log-capture test).
- [ ] Rate limits on organization creation and invitation send return 429 with `Retry-After`.

*Migrations and build*
- [ ] `alembic check` is clean; `upgrade head → downgrade base → upgrade head` succeeds against a seeded database.
- [ ] **The database contains no tables beyond the six in §1.A** — an assertion over `information_schema`, enforcing the incremental-migration rule.
- [ ] `make gen-client` is deterministic: running it twice produces byte-identical output, and the result typechecks.
- [ ] `make bootstrap && make up && make migrate && make seed && make dev` works from a clean clone on a machine with nothing installed but Docker, `uv`, and `pnpm`.
- [ ] `uv.lock` and `pnpm-lock.yaml` are committed, and CI fails on a lockfile that drifts from the manifests (`uv lock --check`, `pnpm install --frozen-lockfile`).
- [ ] CI green: ruff, mypy (strict on `services/` and `policy/`), eslint, tsc, pytest, vitest.

---

## Phase 1 — build findings

Recorded per the standing rule: *a pin without a reason is a pin nobody can safely change later.* Everything below was found by building Phase 1 on **2026-08-24**, not by reading a changelog.

### Corrections to the pins

| # | Finding | Constraint that decided it |
| --- | --- | --- |
| F1 | **`eslint-config-next@16.3.2` cannot be used with `eslint@10.9.0`.** Not a warning — a crash: `TypeError: Error while loading rule 'react/display-name': contextOrFilename.getFilename is not a function`. The aggregate pulls `eslint-plugin-react@7.37.5`, `eslint-plugin-import`, and `eslint-plugin-jsx-a11y`, all declaring `eslint <= ^9`; `context.getFilename()` was removed in ESLint 10. **We depend on `@next/eslint-plugin-next@16.3.2` directly instead**, which has no such floor and carries the rules that matter (`no-img-element`, `no-html-link-for-pages`, `no-sync-scripts`). `typescript-eslint@8.67.0` *does* declare `eslint: ^10.0.0`, so the eslint pin is right and the aggregate is what had to go. Revisit when those plugins ship ESLint 10 support |
| F2 | **`email-validator==2.3.0` added** — not in the Phase 0 list. `EmailStr` is a requirement rather than a nicety: invitation acceptance matches the invited address against Clerk's *verified* address, so both sides must normalise identically. A hand-rolled regex that disagrees with `email-validator` in either direction turns an authorization check into a string-comparison bug |
| F3 | **`@types/react` is `19.2.18`, `@types/react-dom` is `19.2.5`** — they track React's *minor*, not its patch, so `19.2.8` does not exist for either |
| F4 | **`openapi-typescript@7.13.0` declares `typescript: ^5.x`**, and the repo pins TS 6.0.3 (finding 2). Rather than install outside a declared peer range or downgrade the workspace, `packages/api-client` carries its own `typescript@5.9.3` **as a build tool only**; pnpm's isolated `node_modules` keeps it there, and the emitted types are consumed by `apps/web` under TS 6 |
| F5 | **TypeScript 6 deprecates `baseUrl` (TS5101)** and errors on it by default. `paths` resolves relative to the tsconfig without it, so `baseUrl` is simply gone |
| F6 | **Next 16 renamed the `middleware` convention to `proxy`.** `src/middleware.ts` warns on every build; the file is `src/proxy.ts`. Clerk's `clerkMiddleware` keeps its name and works unchanged |
| F7 | **`typedRoutes` cannot see through Clerk's optional catch-all segments.** `/login` is not a known route to it even though `[[...rest]]` resolves it at runtime. Affected links pass a `UrlObject` instead of a string literal — `typedRoutes` stays on for everything else |

### Infrastructure and library behaviour

| # | Finding |
| --- | --- |
| F8 | **`postgres:18.6` moved its data directory.** The volume must mount at `/var/lib/postgresql`, **not** `/var/lib/postgresql/data`. 18 stores data in a major-version-specific subdirectory so `pg_upgrade --link` need not cross a mount boundary; the old path makes the image refuse to start with *"there appears to be PostgreSQL data in … (unused mount/volume)"*. Every pre-18 compose snippet on the internet shows the old path |
| F9 | **svix 2.0's `Webhook.verify` returns `None`, not the parsed payload** — the concrete form of the risk flagged in finding 8 of the dependency review. In 1.x it returned the payload, which is what every published Clerk snippet still shows. Assigning its result yields `None`, and the handler then processes an empty event while reporting success. The handler verifies, then parses the *same raw bytes* itself. There is also no `sign_headers` helper in 2.0 — only `sign(msg_id, timestamp, data)` — so the test signer assembles the three Svix headers itself |
| F10 | **`INSERT … RETURNING` is subject to `SELECT` policies.** SQLAlchemy's ORM flush always uses `RETURNING`, so an `audit_logs` row permitted by `WITH CHECK` but hidden by the `SELECT` policy failed to insert — reported as `new row violates row-level security policy`, which points at the wrong policy. Fixed by making both express the same predicate ([DATA_MODEL §2.1](./DATA_MODEL.md)) |
| F11 | **Row-level security on `memberships` blocks org resolution itself.** Fixed with a second GUC (`chase.user_id`) and an additive self-read policy rather than by weakening the org policy. This was a silent failure: `/me` returned `role: null` and the one-org-per-user guard counted zero for a user who already had an organization. See [DATA_MODEL §2.1](./DATA_MODEL.md) |
| F12 | **Ruff's `TC001`/`TC002`/`TC003` are wrong for this codebase and are disabled.** They move runtime imports into `if TYPE_CHECKING:` blocks; FastAPI resolves handler annotations at runtime to build its dependency graph and Pydantic resolves field annotations to build validators. `from __future__ import annotations` does not save either — both call `get_type_hints`. Following the rules produces a clean lint run and a `NameError` on the first request |
| F13 | **`structlog.stdlib.add_logger_name` requires a stdlib logger factory.** Paired with `PrintLoggerFactory` it raises `AttributeError` *from inside the logging call*, which would have broken every error path in production while looking like an unrelated crash |
| F14 | **The just-in-time user projection must commit.** `GET` handlers never commit, so the JIT `INSERT` was rolled back on every request: the user existed during the request and never afterwards, `last_seen_at` never moved, and the Clerk webhook kept finding no row to converge on. Safe to commit mid-request only because the `after_begin` listener re-applies both GUCs to the next transaction |
| F15 | **`.env.example` must not use trailing inline comments.** `APP_SECRET=    # 32+ random bytes` parses as a non-empty value, so `make gen-secrets` silently skipped it and the file shipped with a blank secret. Every comment is now on its own line, and the generator strips inline comments as a backstop |
| F16 | **`Path(__file__).parents[N]` is not portable across the container.** The image copies source to `/app/src/chase/`, where `parents[4]` is past the filesystem root — `IndexError` at import, so every container crashed before reading a setting. `.env` discovery now walks the ancestry |

### Environment divergences at build time

| Prerequisite | Plan | Actual | Consequence |
| --- | --- | --- | --- |
| Node | 24 LTS (24.19.0) | **26.7.0** (Current, not LTS) | None observed — Next 16 and `@clerk/nextjs` 7.8.0 both require `>=20.9.0`, and the lockfile is unaffected. `package.json` declares `engines.node: ">=24.0.0"` and CI builds on 24 |
| uv | 0.12.5 | **0.11.32** | None — resolved and locked the full graph without incident |
| `make` | assumed present | **not installed** | The `Makefile` is written and correct, but every target must currently be run as its underlying command. Installing GNU Make is the only outstanding prerequisite |

---

## Phase 2 — QuickBooks *(approved 2026-08-27)*

> **The authoritative plan is [PHASE_2_PLAN](./PHASE_2_PLAN.md).** It carries the full
> verification record (every QuickBooks behaviour, its source, and what breaks if it
> changes), the approved decisions QB1–QB9, the implementation order, and the blockers.
> What follows is the summary; where the two differ, PHASE_2_PLAN wins.

**Four Phase 0 assumptions were found wrong during verification** and are corrected in
[INTEGRATIONS §1](./INTEGRATIONS.md): PKCE is not advertised by Intuit; the refresh-token
policy changed in Nov 2025 (5-year max, rotating every ~24–26h, not 100 days); CDC has a
hard 30-day lookback ceiling that makes idle connections a correctness problem; and the
proposed nightly full reconciliation is replaced by staggered periodic reconciliation.

**Scope is exactly three entities — customers, invoices, payments.** No expenses, vendors,
bills, payroll, inventory, or estimates: none of them is needed to decide whether an
invoice is overdue, and each would be a permanent maintenance obligation.

**Build**
- `AccountingProvider` protocol, canonical raw models, provider registry, QBO adapter + mapper. The lint rule forbidding imports of `providers.accounting.quickbooks` outside `providers/accounting/` lands with it.
- Alembic revisions for `accounting_connections`, `customers`, `invoices`, `payments`, `sync_jobs`, with RLS policies and org-scoped repository contracts.
- OAuth: connect, PKCE + bound `state`, callback, realm binding with the uniqueness guard, disconnect with upstream revocation.
- Token encryption (`core/crypto.py`), locked refresh, expiry sweep, user notification on failure.
- `SyncService`: full initial sync, incremental deltas with watermark + overlap, checkpointed cursors, per-connection Redis lock, `sync_jobs` lifecycle.
- Webhook endpoint: signature verification on the raw body, `webhook_events` persistence, enqueue-only, targeted re-fetch.
- Rate limiting, backoff, circuit breaker, `PARTIAL` handling.
- `/settings/integrations` UI: connect, status, last sync, manual sync, error states, disconnect. Onboarding gains its QuickBooks step and sync-progress screen.
- **Ledger fixtures** extend `make seed`: customers with varied payment behaviour, invoices across every state, partial payments, split payments, an invoice with **no due date**, and a customer with **one** completed invoice. The last two exist so Phases 3 and 4 are built against the missing-data cases from the start rather than discovering them later.

**Exit criteria**
- [ ] Sandbox company connects; customers, invoices, and payments sync with correct amounts, balances, dates, and derived status.
- [ ] Re-running a full sync changes no rows (idempotency proven by row-hash comparison).
- [ ] A replayed webhook payload produces exactly one processed event and no duplicated data.
- [ ] An expired access token refreshes transparently mid-sync, and the rotated refresh token is persisted.
- [ ] A second org cannot connect the same realm.
- [ ] Killing the worker mid-sync and restarting resumes from the checkpoint without duplicates or gaps.
- [ ] Provider 429/5xx responses back off and leave the job `PARTIAL`, not `FAILED`.
- [ ] An out-of-order page cannot overwrite newer data with older (`provider_updated_at` guard, tested directly).
- [ ] The cross-org isolation and audit-coverage suites still pass with the new endpoints included.

---

## Phase 3 — Core product *(planned 2026-08-27)*

> **The authoritative plan is [PHASE_3_PLAN](./PHASE_3_PLAN.md).** It carries the exact
> formula, source, null behaviour, currency behaviour, and isolation requirement for every
> metric, the repository and query design, the cursor change, and seventeen exit criteria.
> What follows is the summary; where the two differ, PHASE_3_PLAN wins.
>
> **Three deviations from the summary below, decided during inspection:**
> *Invoice detail ships without a timeline* — messages, recommendations, and actions are all
> Phase 4/5 tables, and a timeline containing only payments is a payment list under a better
> name. *No collection-activity facts of any kind* — nothing customer-facing has ever been
> recorded, so "last contacted" is not rendered at all rather than rendered as "never".
> *The onboarding flow is not re-opened* — it was completed in Phases 1–2 and the dashboard
> is simply its new destination.

**Build**
- `InvoiceService`, `CustomerService`; list/filter/detail endpoints; cursor pagination; `/invoices/summary`.
- Customer behavioural metrics job (delay average, stddev, reliability score, relationship value) with `metrics_computed_at`. **Insufficient history yields `NULL`, never a computed-from-nothing number** — see §"AI behaviour on missing facts".
- Web: dashboard, invoice list + filters, invoice detail with timeline, customer list, customer profile, empty and loading states.
- Onboarding flow completed end to end (business info → QuickBooks → sync progress → dashboard).

**Exit criteria**
- [ ] Dashboard figures reconcile exactly against direct SQL over synced rows.
- [ ] Every spec §5 filter works and is covered by a test.
- [ ] Invoice list p95 < 300 ms at 5,000 invoices in one org (seeded benchmark).
- [ ] `days_overdue` is correct across a timezone boundary (org in `Pacific/Auckland`, tested at UTC midnight).
- [ ] Customers with fewer than 3 completed invoices show "not enough history", not a fabricated score.
- [ ] An invoice with no due date renders as "No due date on record" and is **never** counted in any overdue total, badge, or dashboard figure.

---

## Phase 4 — Deterministic policy, AI recommendations, approval workflow

**Build**
- Alembic revisions for `ai_recommendations`, `collection_actions`, `notifications`.
- `FactBuilder`; `CollectionPolicy` (rules P1–P13, plus P5a and P8b); `RecommendationService`; `LLMProvider` + OpenAI adapter; output validator + fallback; message generator; ContentGuard + per-tone deterministic template fallbacks.
- Recommendation generation jobs: on invoice change (fact-hash gated), nightly sweep, on demand.
- Action Center API (single-call feed) and UI: cards, Approve/Edit/Skip/View, keyboard-driven.
- `collection_actions` state machine and approval audit trail. **No sending in this phase** — approval terminates in an `APPROVED` action row, which Phase 5 picks up.
- AI evaluation fixture corpus in CI against a recorded-response fake, including the missing-fact scenarios.
- *(The companion-document edits for the nullable-fact rules are **done** — see "Phase 0 §0.1". Phase 4 implements against them rather than revising them.)*

**Exit criteria** — every Phase 0 AI-safety criterion preserved, plus the missing-fact criteria
- [ ] An active dispute never yields a reminder action — property-tested over generated fact sets.
- [ ] An active, unexpired promise never yields a reminder action — same.
- [ ] A model response naming an out-of-set action is rejected, falls back safely, and increments the violation counter.
- [ ] A model response is structurally incapable of asserting an amount or a paid status (schema test).
- [ ] Malformed / timeout / empty LLM responses all produce a usable policy-only recommendation.
- [ ] ContentGuard rejects a draft containing a legal threat, a fabricated discount, an AI self-reference, and a monetary figure absent from the facts.
- [ ] Single-allowed-action invoices produce **zero** LLM calls (asserted via the fake's call counter).
- [ ] Action Center feed p95 < 500 ms for 50 pending recommendations.
- [ ] No code path can transition a `collection_action` to `APPROVED` without a non-null `approved_by`.
- [ ] The six missing-fact criteria below.

---

## Phase 5 — Gmail: minimum viable send and draft — **MVP feature-complete**

**Submit the Google OAuth verification application on day one of this phase.** The MVP does not block on its completion; `GMAIL_MODE=draft` with a test-user allowlist is a shippable state.

**Scope note:** this phase implements the *outbound half* of `EmailProvider` only. `sync_messages`, `get_thread`, and `get_message` are declared on the protocol and raise `NotImplementedError` in the Gmail adapter until Phase 8. `FEATURE_REPLY_INGESTION` stays `false`.

**Build**
- Alembic revisions for `email_connections`, `conversations`, `messages`.
- `EmailProvider` protocol + `capabilities`; Gmail adapter (send + draft); OAuth connect/disconnect with upstream revocation; scope tier 0/1 only.
- Send path: MIME construction, threading headers, stable `Message-ID`, conditional-update claim on the action row, ambiguous-failure existence check, `messages` persistence.
- Draft mode (`GMAIL_MODE=draft`) as a first-class mode, not a stub.
- UI: capability-aware `/settings/integrations`; invoice timeline showing real sent messages and drafts; honest degradation where a capability is absent.

**Exit criteria**
- [ ] Approving an action in draft mode creates a Gmail draft and **no sent mail**.
- [ ] Approving in send mode sends exactly one message, threaded correctly, recorded with provider IDs.
- [ ] A retried send job after an ambiguous timeout sends **zero** additional messages.
- [ ] No code path can send without an `APPROVED` action carrying a non-null `approved_by` — asserted by a test that attempts it directly against the service.
- [ ] A revoked or expired Gmail token surfaces as an actionable reconnect prompt, and queued sends fail visibly rather than retrying silently.
- [ ] Reply-dependent surfaces (promises, disputes) are absent from the UI entirely — not present-but-empty, and not present-but-broken.
- [ ] **MVP acceptance:** on a clean environment, one person completes signup → org creation → QuickBooks sandbox connection → sync → dashboard → Action Center → approve → Gmail draft, without developer intervention.

---

## Phase 6 — MVP hardening and launch readiness

First external users arrive at the end of this phase. Everything here is about the MVP surface as it actually exists — not about surfaces that do not.

**Build**
- Rate limiting across all buckets; security headers; CSP. *(CSRF defence is out of scope by construction — the API is bearer-only and carries no ambient credentials. Recorded here so it is not mistaken for an omission.)*
- Audit log append-only DB grants re-verified; audit coverage test over every mutating endpoint that now exists.
- Error taxonomy sweep: no stack traces, SQL, tokens, or prompts in any response.
- Log redaction filter; PII review of every log call site.
- Sentry/OTel wiring; job and integration dashboards; alerting on AI violation counters, sync failures, send failures, and webhook backlog.
- Load test on the Action Center and the invoice list; N+1 elimination.
- Dependency audit, container hardening, backup + restore rehearsal.
- Runbooks: `docs/runbooks/{clerk,google-oauth,quickbooks-app,deploy,incident,restore}.md`.
- Production infrastructure config; zero-downtime migration procedure; backup schedule + retention.
- Legal for the MVP: privacy policy, terms, sub-processor list, `/security` page; **counsel review of collection-message language** ([SECURITY §7](./SECURITY.md)).
- Google verification completion; QuickBooks production app review **[verify current Intuit requirements]**.

**Exit criteria**
- [ ] Full risk register ([SECURITY §2](./SECURITY.md)) walked, each row either mitigated-and-tested or explicitly accepted in writing.
- [ ] Coverage ≥ 85% on `services/`, `policy/`, and `providers/`.
- [ ] A restore from backup into a clean environment succeeds and is timed.
- [ ] Zero high/critical findings from `pip-audit` and `pnpm audit`.
- [ ] Two people can independently follow the deploy runbook.
- [ ] A simulated provider outage (QuickBooks down, LLM down, Gmail 401) degrades gracefully with correct user-facing messaging in each case.
- [ ] The spec §41 quality-bar checklist passes **for the MVP surface** against staging with real sandbox integrations. Rows covering deferred features are marked deferred with their phase number, not silently passed.

---

## Phase 7 — Billing (Stripe, test mode)

**Test mode only.** Live-mode activation is Phase 10 and is a separate, reviewed change.

**Build**
- Alembic revision for `subscriptions`.
- Stripe customer on org creation, plus an idempotent backfill task for orgs created before this phase; plan catalogue as a server-side constant keyed by the plan enum; Checkout; Billing Portal.
- Webhook handler: signature on the raw body, `event.id` idempotency, always re-fetch the subscription, `stripe_event_seen_at` ordering guard.
- Entitlement evaluation, quota counting, `require_active_subscription` / `require_quota` dependencies, upgrade prompts.
- `/pricing` and `/settings/billing`.

**Exit criteria**
- [ ] Full lifecycle exercised against Stripe **test mode**: trial start → active → past_due → canceled, with correct access at each step.
- [ ] Replayed and out-of-order webhook events converge to correct state.
- [ ] A canceled subscription blocks sending and AI generation but preserves read access to all data.
- [ ] Exceeding the plan cap limits action generation with an explicit upgrade prompt naming the excluded count — and does **not** stop syncing or hide invoices.
- [ ] No API endpoint can write subscription state (asserted by route enumeration).
- [ ] No live-mode key is accepted by any non-production environment (boot-time assertion on the key prefix).

---

## Phase 8 — Gmail inbound intelligence

The deferred half of Gmail. Requires restricted scopes and, in most cases, a CASA assessment.

**Build**
- Alembic revisions for `payment_promises`, `disputes`.
- Tier 2 scopes; message sync scoped to Chase-initiated threads; Gmail push subscription + renewal; polling fallback.
- Inbound classification → `payment_promises` / `disputes`; collection pause; notifications.
- `FactBuilder` wired to the real promise/dispute sources. **`CollectionPolicy` P2 and P3 are not modified** — they were written and tested in Phase 4; this phase only makes their inputs non-trivial.
- UI: dispute and promise surfaces; invoice timeline showing received messages.

**Exit criteria**
- [ ] A reply saying "we'll pay Friday" creates an ACTIVE promise, pauses reminders, and notifies the user.
- [ ] A reply saying "this invoice is wrong" opens a dispute, pauses collection, and shows the reason in the UI.
- [ ] An injection attempt in a reply body changes no invoice state and produces a schema-valid classification (corpus test).
- [ ] An `evidence_quote` that is not a verbatim substring of the message invalidates the classification.
- [ ] The Phase 4 P2/P3 property tests still pass **unmodified** against the real data sources.
- [ ] Tier 1 connections show reply features as unavailable with an explanation, not as broken empty states.

---

## Phase 9 — Mobile (Expo)

**Build**
- `apps/mobile/` created; Expo app consuming `packages/api-client` unchanged; secure token storage; optional biometric unlock.
- Screens: Login, Home, Action Center, Invoice Detail, Customer Detail, Notifications, Settings, Profile.
- Push notifications for actions needing approval, disputes, and promise-due events.
- Billing intentionally **web-only**: mobile links out to the portal, avoiding app-store subscription rules (spec §37 excludes native subscriptions).

**Exit criteria**
- [ ] Approve-and-send works end to end from a phone.
- [ ] **No backend change was required to ship mobile** — the diff to `apps/api/` for this phase is empty apart from push-notification delivery. This is the criterion that proves the Phase 1 architecture decision was real.
- [ ] No mobile-only backend endpoint exists (route diff vs web is empty).
- [ ] Tokens live in `expo-secure-store`, never `AsyncStorage`.
- [ ] Offline launch shows cached data with a clear staleness indicator rather than an error screen.

---

## Phase 10 — GA

**Build**
- Stripe live-mode activation and the reviewed key rotation.
- App Store / Play Store listings and privacy disclosures.
- DPA template; remaining legal review.

**Exit criteria**
- [ ] A real card completes a real subscription in production and the resulting entitlement is correct.
- [ ] The full spec §41 quality-bar checklist passes with **no** rows marked deferred.

---

## AI behaviour on missing facts

The governing rule: **the system never fabricates a fact it does not have, and never lets a null become a zero.** A missing due date is not "due today"; an unknown payment history is not "pays on time". Both were under-specified in Phase 0; both are specified here and tested in Phase 4.

### Invoices with no due date

`invoices.due_date` is nullable — QuickBooks permits it, and Phase 2's fixtures include one.

| Concern | Rule |
| --- | --- |
| Fact shape | `CollectionFacts.days_overdue` becomes `int \| None`. It is `None` when `due_date is None`. It is **never** `0` as a stand-in. |
| Overdue derivation | The overdue predicate ([DATA_MODEL §4.4](./DATA_MODEL.md)) already requires `due_date < today`; `NULL` fails it in SQL. No such invoice appears in any overdue count, badge, filter, or dashboard figure. |
| Policy | New rule **P5a**, evaluated with P1–P4 and terminal: `due_date IS NULL` → `{NO_ACTION}` while `days_since_issue <= COLLECTION_NO_DUE_DATE_AGE_DAYS` (default 30), then `{NO_ACTION, SEND_FRIENDLY_REMINDER}` with reason code `NO_DUE_DATE_ON_RECORD`. Escalation beyond FRIENDLY is never available for these invoices — you cannot escalate against a deadline that was never set. |
| Rules skipped | P5–P12 are **skipped**, not evaluated against a substituted value. The skip is recorded in the recommendation's `allowed_actions` provenance so it stays explainable. |
| Message generation | The generator receives the literal string `"not specified"` for the due date, and receives **no** days-overdue value at all. |
| ContentGuard | Rejects any draft containing `overdue`, `past due`, `was due`, a days-late figure, or a date presented as the due date, when `due_date is None`. |
| UI | "No due date on record", with a link to fix it in QuickBooks. Never "Due today", never "0 days overdue". |

### Customers with insufficient payment history

Fewer than 3 completed invoices means `payment_reliability_score`, `average_payment_delay_days`, and `payment_delay_stddev_days` are all `NULL`. [AI.md §2](./AI.md) already requires this for the score; it is extended here to the delay statistics that P8 depends on.

| Concern | Rule |
| --- | --- |
| Fact shape | The three fields stay `None`. `FactBuilder` performs **no** `None → 0` coercion anywhere; a unit test asserts this over every nullable fact field. |
| P8 (customer behaving normally for them) | Cannot be evaluated without `average_payment_delay_days`. It is **skipped**. |
| Replacement | New rule **P8b** applies an *organization policy* grace window, `COLLECTION_UNKNOWN_HISTORY_GRACE_DAYS` (default 3), with reason code `NO_PAYMENT_HISTORY`. This is explicitly an org default, never a claim about the customer, and the UI labels it that way: "no payment history yet — using your default grace period", not "this customer usually pays 3 days late". |
| P13 (top-decile relationship value) | Undefined below `COLLECTION_MIN_CUSTOMERS_FOR_DECILE` (default 10) customers in the org. Skipped, not assumed. |
| Prompt rendering | Unknown values render as JSON `null` in the data block. The system prompt states that `null` means *not known*, must never be described as a number or a range, and must never be inferred from other fields. |
| Output | `reason_codes` may include `NO_PAYMENT_HISTORY` / `NO_DUE_DATE_ON_RECORD`; the closed enum gains both. |
| ContentGuard | Rejects drafts referencing payment history, reliability, or a customer's "usual" behaviour when the underlying fact is `None`. |
| UI | "Not enough history", never a score derived from one invoice. |

### Exit criteria (Phase 4)

- [ ] `FactBuilder` performs no `None → 0` coercion — asserted over every nullable field on `CollectionFacts`.
- [ ] An invoice with `due_date IS NULL` never produces `SEND_PROFESSIONAL_REMINDER`, `SEND_FIRM_REMINDER`, or any overdue-based action — property-tested.
- [ ] An invoice with `due_date IS NULL` never appears in any overdue count or filter (query-level test).
- [ ] ContentGuard rejects a draft asserting a due date or a days-overdue figure for such an invoice.
- [ ] A customer with one completed invoice produces `payment_reliability_score = None`, and the generated draft contains no claim about their payment behaviour.
- [ ] The `facts` JSONB blob persisted on `ai_recommendations` round-trips `null` as `null`, distinguishable from `0`, for every nullable field.

---

## Dependencies to install

Versions verified against the npm registry, PyPI, nodejs.org, and Docker Hub on **2026-08-23**. Re-verify at the start of each phase that first introduces a package — the Phase 0 draft's versions were already stale, and these will be too.

### Runtimes and infrastructure

| Component | Version | Note |
| --- | --- | --- |
| Python | **3.13** | Not 3.14 — **Celery 5.6.3 does not declare 3.14 support**. Celery is the binding constraint; FastAPI, SQLAlchemy, pydantic, and asyncpg all support 3.14. |
| Node | **24 LTS ("Krypton", 24.19.0)** | Node 26.7.0 is *Current*, not LTS. Next 16 requires `>=20.9.0`. |
| pnpm | **11.22.0** | Workspaces. |
| uv | **0.12.5** | |
| PostgreSQL | **18.6** (`postgres:18.6`) | **Decided** (was 16 in the spec). Major 18, pinned to an exact minor. **No PostgreSQL-18-only feature is used** — the schema runs unchanged on 16 ([ARCHITECTURE §3.4](./ARCHITECTURE.md)). |
| Redis (server) | **8** (`redis:8`) | Was 7 in the spec; 8 is current stable and wire-compatible for our usage (broker, cache, locks, rate limits). |

### Python — Phase 1

```
fastapi==0.141.1
uvicorn[standard]==0.52.4
sqlalchemy[asyncio]==2.0.52
alembic==1.19.1
asyncpg==0.31.0
psycopg[binary]==3.3.4
pydantic==2.13.4
pydantic-settings==2.15.0
celery[redis]==5.6.3
redis==6.4.0                 # NOT 8.1.0 — see finding 1
pyjwt[crypto]==2.13.0
cryptography==50.0.0
svix==2.0.0
structlog==26.1.0
httpx==0.28.1
# dev
ruff==0.16.4
mypy==2.3.1
pytest==9.1.1
pytest-asyncio==1.4.0
```

### Python — later phases

| Package | Version | Phase |
| --- | --- | --- |
| `openai` | 3.3.1 | 4 |
| `stripe` | 15.5.1 | 7 |
| `google-api-python-client` / `google-auth-oauthlib` | verify at phase start | 5 |
| `anthropic` | 1.0.0 | optional alternate `LLMProvider` |
| `clerk-backend-api` | 7.0.0 | optional — only if we need Clerk's management API. **Not** needed for JWT verification, which we do ourselves against JWKS ([API §1.2](./API.md)) because the Phase 1 exit criteria require negative-case tests over code we own. |

### Node — Phase 1

```
next@16.3.2
react@19.2.8   react-dom@19.2.8
@clerk/nextjs@7.8.0
typescript@6.0.3          # NOT 7.0.2 — see finding 1
eslint@10.9.0   typescript-eslint@8.67.0
tailwindcss@4.3.3
@tanstack/react-query@5.102.0
zod@4.4.3
vitest@4.1.11
@playwright/test@1.62.1
@types/node@26.2.0
shadcn@4.19.0             # CLI
```

### Node — Phase 9 (mobile; not installed in the MVP)

`expo@57.0.15` · `react-native@0.87.0` · `@clerk/clerk-expo@2.20.0` · `expo-secure-store`

### Version findings worth acting on

Three of these are **corrections to the latest published version**, made because the latest release is not the correct one for this stack. Each names the constraint that decided it.

1. **`redis` is 6.4.0, not the latest 8.1.0** — *the one hard blocker found.* `celery[redis]` pulls `kombu[redis]`, and `kombu` 5.6.2 pins `redis!=4.5.5,!=5.0.2,<6.5,>=4.5.2`. 6.4.0 is the newest release inside that range and talks to a Redis **server** 8.x without issue. The client and the server are different things and have diverged in numbering.

   **Refined by empirical check on 2026-08-23** — the constraint lives in the *extra*, not the base package, which is a sharper and more dangerous distinction than first documented:

   | Declaration | `uv lock` result |
   | --- | --- |
   | `celery==5.6.3` + `redis==8.1.0` | **Resolves cleanly** — base Celery declares no redis dependency at all |
   | `celery[redis]==5.6.3` + `redis==8.1.0` | **Unsatisfiable** — rejected by the resolver |
   | `celery[redis]==5.6.3` + `redis==6.4.0` | ✅ Correct, 70 packages |

   So the manifest must declare **`celery[redis]==5.6.3`**, not plain `celery`. Plain `celery` would let redis-py 8.1.0 resolve without complaint and leave kombu's redis transport importing an untested client at runtime — a quiet production failure in place of a loud resolve-time one. The extra is what makes this constraint enforced by `uv lock` rather than remembered by a human.
2. **`typescript` is 6.0.3, not the latest 7.0.2.** `typescript-eslint@8.67.0` declares `typescript: ">=4.8.4 <6.1.0"`. Installing TS 7 breaks typed linting on day one — and typed linting is what enforces several of our conventions. TS 6.0.3 is current-minus-one-major and Next 16 accepts it. Revisit when typescript-eslint ships TS 7 support.
3. **Python is 3.13, not the latest 3.14.** Celery 5.6.3 declares support only through 3.13. FastAPI, SQLAlchemy, pydantic, asyncpg, structlog, and uvicorn all support 3.14 — Celery alone is the binding constraint, and it is not optional for us.
4. **Node is 24 LTS, not 26.** Node 26.7.0 is *Current*, not LTS. Next 16 requires `>=20.9.0`; `@clerk/nextjs` 7.8.0 requires `>=20.9.0`.

Verified compatible, no change needed:

5. **`@clerk/nextjs@7.8.0` peer ranges check out** against our pins: `next: ^16.1.0-0` accepts 16.3.2, and `react/react-dom: ~19.2.3` accepts 19.2.8. This is a tight peer range that would reject React 19.3 — do not float React.
6. **`pytest-asyncio@1.4.0` pins `pytest<10,>=8.4`** — pytest 9.1.1 is inside it.
7. **`fastapi@0.141.1` needs `pydantic>=2.9`, `svix@2.0.0` needs `pydantic>=2.10`, `pydantic-settings@2.15.0` needs `pydantic>=2.7`** — pydantic 2.13.4 satisfies all three. `alembic@1.19.1` needs `SQLAlchemy>=1.4.23` — 2.0.52 satisfies it.

Verify at the phase that introduces them, not now:

8. **`svix` 2.0.0 is a major release.** Check Clerk's current webhook-verification snippet against the v2 API before writing `/webhooks/clerk` in Phase 1 — most published examples predate it.
9. **`mypy` 2.x is a major release** and changed strictness defaults. Expect the initial `--strict` pass over `services/` and `policy/` to surface findings that 1.x would not have.
10. **`openai` 3.x is a major release** whose surface differs from the 1.x era most examples target. Verify at Phase 4 start.
11. **Tailwind 4 is CSS-first** — no `tailwind.config.js`. `shadcn@4` supports it; follow the v4 install path, not v3 tutorials.

### The standing rule

**No version in this document is immutable, including after this verification.** Before running an install command in any phase, re-resolve against the registry and the package's own metadata. If a pin here is unavailable, yanked, or no longer the current stable *compatible* release, choose the correct version and record the constraint that decided it — as findings 1–4 do. A pin without a reason is a pin nobody can safely change later.

The mechanical check that catches finding 1's class of problem: `uv lock` resolves the full graph and **fails** on a conflict rather than silently installing something older. Run it before `uv sync`, and treat a resolution failure as information, not an obstacle.

---

## Architecture decisions that changed

Everything in [ARCHITECTURE](./ARCHITECTURE.md) §2 (invariants I1–I3), §3.2 (the Clerk boundary), §3.3 (async/sync split), §5 (layering), and §6 (provider abstractions) is unchanged. So are one-org-per-user, RLS, repository-level org scoping, audit logging, and the deterministic AI policy architecture.

| # | Changed | From | To | Why |
| --- | --- | --- | --- | --- |
| C1 | Migration strategy | One Phase 1 migration creating every table | Incremental Alembic revisions per phase; Phase 1 creates six tables | §1.1 |
| C2 | Phase order | Stripe 6, Hardening 7, Mobile 8 | Hardening 6, Stripe 7, Gmail-inbound 8, Mobile 9, GA 10 | MVP-first |
| C3 | Gmail scope | One phase, tiers 0–2 including reply ingestion | Split: outbound-only in Phase 5, inbound in Phase 8 | Largest single reduction in the MVP critical path |
| C4 | `apps/mobile/` | Created in the Phase 1 layout | Not created until Phase 9 | No mobile in the MVP. `packages/api-client` still lands in Phase 1 — that is what keeps Phase 9 cheap |
| C5 | `CollectionFacts.days_overdue` | `int` | `int \| None` | A null due date must not become "0 days overdue" |
| C6 | Policy rules | P1–P13 | P1–P13 plus **P5a** (no due date) and **P8b** (unknown-history grace) | Missing facts were unspecified |
| C7 | `ReasonCode` enum | Closed set as listed | Plus `NO_DUE_DATE_ON_RECORD`, `NO_PAYMENT_HISTORY` | Codes drive UI copy; these two cases now have copy |
| C8 | PostgreSQL | 16 | **18, pinned `postgres:18.6`** | ✅ Decided. Current stable major, exact-minor pin. **No 18-only feature is used** — the schema runs unchanged on 16, so this stays a reversible version choice rather than a lock-in ([ARCHITECTURE §3.4](./ARCHITECTURE.md)) |
| C9 | Redis | 7 | Server 8; **Python client `redis==6.4.0`** | Server: current stable. Client: capped by `kombu`'s `redis<6.5` pin — see dependency finding 1 |
| C10 | Python | 3.12 | 3.13 | Current stable within Celery's support matrix |
| C11 | `webhook_provider` enum | Implied per-phase | All four values (`CLERK`, `QUICKBOOKS`, `GMAIL`, `STRIPE`) created in Phase 1 | An enum value is not a table. Adding values later needs standalone non-transactional migrations; there is no benefit to paying that three times |
| C12 | CSRF defence | Listed as hardening work | Removed as out-of-scope-by-construction | The API is bearer-only; cross-site requests carry no credentials. Recorded so it is not mistaken for an omission later |
| C13 | `make seed` | All fixtures in Phase 1 | Org/user fixtures in Phase 1, ledger fixtures in Phase 2 | Consequence of C1. Still lands before Phases 3–4 need it, preserving the original decoupling |

---

## Open decisions

| # | Decision | Options | Needed by |
| --- | --- | --- | --- |
| ~~D1~~ | ~~Auth: first-party vs hosted~~ | **Decided: Clerk.** Identity is Clerk's; organizations, memberships, and roles remain ours | ✅ |
| D2 | LLM provider | `.env.example` ships `OPENAI_API_KEY` per spec; the `LLMProvider` seam makes it swappable | Phase 4 |
| D3 | Card required to start the trial? | Card up front (higher conversion quality) vs no card (higher trial volume) | Phase 7 |
| D4 | Sending allowed during trial? | Recommended **yes** — a collections product that cannot send during trial cannot be evaluated | Phase 7 |
| D5 | Gmail scope tier at MVP launch | **Now a smaller question:** tier 0 (compose/draft) or tier 1 (send). Tier 2 is no longer an MVP decision — it is Phase 8 | Phase 5 start |
| D6 | Hosting target | Affects secrets management, KMS, and job scheduling specifics | Phase 6 |
| ~~D7~~ | ~~Multi-org membership in the UI~~ | **Decided: one org per user.** Enforced by `U (user_id)` on `memberships`; no client-supplied org identifier exists anywhere in the API | ✅ |
| ~~D8~~ | ~~PostgreSQL 18 vs 16~~ | **Decided: 18, pinned `postgres:18.6`**, with no 18-only feature dependency (C8) | ✅ |

No Phase 1 blockers remain. D2–D6 sit behind existing seams and can be decided in-phase without rework.

### Phase 2 decisions — QB1–QB9, all approved 2026-08-27

Numbered **QB**-prefixed deliberately: the D1–D8 above are global open decisions and the
numbering would otherwise collide. Full rationale in [PHASE_2_PLAN §3](./PHASE_2_PLAN.md).

| # | Decision |
| --- | --- |
| QB1 | Send PKCE, but rely on Redis-bound single-use OAuth `state` + client authentication as the real control — PKCE is **not advertised** by Intuit |
| ~~QB2~~ | ~~Legacy webhook format for V1~~ — **SUPERSEDED 2026-08-27**: the legacy format's migration deadline (2026-07-31) had already passed when implementation began |
| ~~QB3~~ | ~~Derived webhook idempotency key~~ — **SUPERSEDED 2026-08-27**: obsolete, and favourably. CloudEvents supplies a real `event.id` |
| QB4 | Per-realm concurrency **10** (sources conflict 10 vs 40; conservative side is correct either way) |
| QB5 | Proactive refresh / keep-alive for rotating refresh tokens, subject to sandbox verification |
| QB6 | Reconnect URL = `{APP_URL}/settings/integrations` (mandatory since Jan 2026) |
| QB7 | Do **not** persist raw QuickBooks JSON in Phase 2 |
| QB8 | Store invoice currency exactly as reported; never reject a foreign currency |
| QB9 | Pin `minorversion=75`, **re-verified immediately before implementation** |
| QB2a | **CloudEvents v1.0 only.** The deprecated legacy format is not implemented at all |
| QB3a | **`event.id` is the idempotency key**, stored in the existing `webhook_events.external_event_id` |
| QB10 | **One request may carry events for several companies**; each is routed independently |

Product decisions: full history on initial sync, not a recent window · customers/invoices/payments
only · webhook + CDC driven steady state · **no** nightly full reconciliation for every org ·
simple integration UI · no AI, Gmail, Stripe, mobile, or collection logic in Phase 2.

### Consequences of D1 and D7, recorded

Removed from scope: password storage, session/refresh rotation, reuse detection, email verification, password reset, lockout, the `sessions` / `email_verification_tokens` / `password_reset_tokens` tables, cookie handling, and CSRF defence (C12). That is a meaningful reduction in both Phase 1 size and long-term security surface.

Added to scope: correct Clerk JWT verification (now the most security-critical function we own — R25), the Clerk webhook consumer with Svix verification, the user-projection JIT upsert path, and a hard availability + per-MAU cost dependency on Clerk.
