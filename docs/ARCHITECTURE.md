# Chase — System Architecture

> Status: **Phase 1 implemented; Phase 2 approved.** Sections 3–6 and 9 are live in `apps/api`. The `AccountingProvider` seam in §6.1 is **designed but not yet built** — it lands in Phase 2 ([PHASE_2_PLAN](./PHASE_2_PLAN.md)). Phases 3–10 remain proposals. Deviations found while building are recorded in [IMPLEMENTATION_PLAN — Phase 1 build findings](./IMPLEMENTATION_PLAN.md).
> Companion documents: [DATA_MODEL](./DATA_MODEL.md) · [API](./API.md) · [INTEGRATIONS](./INTEGRATIONS.md) · [AI](./AI.md) · [SECURITY](./SECURITY.md) · [ENVIRONMENT](./ENVIRONMENT.md) · [IMPLEMENTATION_PLAN](./IMPLEMENTATION_PLAN.md)

---

## 1. Repository state at Phase 0

| Item | Finding |
| --- | --- |
| Tracked files | `README.md` (contents: `# invoices`) |
| Commits | 1 (`e76a75d Initial commit`) |
| Existing app | None |
| Build system | None |
| Agent configs (`.cursor`, `.github/copilot-instructions.md`, `.codex`, `.gemini`) | None |

Conclusion: greenfield. No existing code to understand, preserve, or migrate around.

---

## 2. Architectural stance

Chase is a **multi-tenant, integration-heavy, AI-assisted financial workflow product**. The dominant risks are not algorithmic — they are:

1. cross-tenant data leakage,
2. incorrect or unsafe outbound communication to a customer's customers,
3. drift between provider state (QuickBooks) and local state,
4. billing entitlement bugs.

Every structural decision below optimizes for those four, in that order. Boring, explicit, and auditable beats clever.

Three invariants hold everywhere in the codebase:

- **I1 — Provider is truth for money.** Invoice amounts, balances, and paid status are only ever written by a sync path that read them from the accounting provider. No other code path may write those columns.
- **I2 — The LLM proposes, the policy engine disposes.** Model output is a *suggestion inside a pre-computed allowed set*. A deterministic policy layer computes the allowed set before the call and re-validates after it.
- **I3 — Nothing leaves the building without a human.** In V1, no outbound customer email is sent without a recorded, attributable approval event.

---

## 3. Technology selection

| Layer | Choice | Rationale |
| --- | --- | --- |
| Backend | **Python 3.13** · FastAPI | Spec mandates SQLAlchemy/Alembic/Celery; FastAPI is the coherent partner. Pydantic v2 gives one validation model for HTTP boundaries *and* LLM output. 3.13 rather than 3.14 — see §3.4. |
| ORM / migrations | SQLAlchemy 2.0 · Alembic | Mandated. Typed `Mapped[]` models. |
| Database | **PostgreSQL 18** (pinned `postgres:18.6`) | Mandated as PostgreSQL; 18 is the current stable major. Used for JSONB, partial indexes, CITEXT, and row-level security — **all of which exist in 16**. See §3.4. |
| Jobs | Celery 5 · **Redis 8** | Mandated. Redis doubles as rate-limit and lock store. Note the client/server version split in §3.4. |
| Frontend | **Next.js 16** (App Router) · TypeScript · Tailwind v4 · shadcn/ui | Mandated; 16 is current stable. Tailwind 4 is CSS-first — no `tailwind.config.js`. |
| Mobile | React Native · Expo (managed) · TypeScript | Mandated. Same REST API. |
| Package mgmt | `uv` (Python), `pnpm` workspaces (TS) | Fast, lockfile-deterministic. |
| Task running | `make` at repo root | One entry point across two ecosystems; avoids a JS task runner owning Python. |
| Testing | pytest + httpx (API), Vitest + Playwright (web) | |
| Authentication | **Clerk** (hosted) | Decided. Clerk owns identity; Chase owns organizations, membership, and roles — see §3.3. |
| Transactional email | Resend or Postmark | **Distinct from the Gmail integration** — see §3.1. |

### 3.1 Two email systems, never conflated

This is a distinction that is easy to get wrong and expensive to unwind:

| | System email | Customer email |
| --- | --- | --- |
| Examples | Verification, password reset, "4 actions need approval" | Invoice reminders |
| Sender | `noreply@chaseapp.…` (our domain) | The **user's own Gmail account** |
| Transport | Transactional provider (Resend/Postmark) | `GmailEmailProvider` via OAuth |
| Approval required | No | **Yes, always, in V1** |
| Failure mode | Retry, log | Surface to user, never silently retry a send |

They share no code path beyond a template renderer. `NotificationService` handles the left column; `CollectionService` + `EmailProvider` handle the right.

### 3.2 The Clerk boundary

Clerk is the identity provider. It is **not** the authorization system, and it does not own domain data.

| Concern | Owner |
| --- | --- |
| Signup, login, email verification, password reset, MFA | **Clerk** |
| Session issuance, refresh, revocation, device list | **Clerk** |
| Credential storage, lockout, breach detection, enumeration resistance | **Clerk** |
| Hosted auth UI (web + Expo) | **Clerk** |
| Organizations, memberships, roles, invitations | **Chase** (our database) |
| Every permission decision | **Chase** (per request, from our database) |
| All financial and communication data | **Chase** |

Two consequences worth being explicit about:

**We use Clerk Users, not Clerk Organizations.** Clerk offers an org/roles feature, but adopting it would make every authorization check depend on a webhook-synced copy of state we already have to store — `organizations` is the FK target of every table in the schema, and `memberships.role` gates billing and integration access. Putting the source of truth for that outside our database buys nothing and adds a sync-lag failure mode on the hot path. Clerk tells us *who the caller is*; we decide *what they may do*.

**The `users` table becomes a projection.** It holds `clerk_user_id`, email, and name, kept current by Clerk webhooks with a just-in-time upsert on first authenticated request (the webhook can lag the first login by seconds, and a new user must not hit a 500 in that window). Domain rows reference our `users.id`, never a Clerk ID, so the identity provider stays swappable and a Clerk outage doesn't orphan foreign keys.

The trade-off accepted: **Clerk availability becomes Chase availability for logged-out users**, and Clerk's per-MAU pricing becomes a variable cost against a $19/mo plan. Both are noted in the risk register ([SECURITY §2](./SECURITY.md), R25–R27). In exchange we delete the entire password/session/reset/lockout surface from our codebase — the single largest source of security defects in a product this size.

### 3.3 Async/sync split (a real, load-bearing detail)

FastAPI request handlers use **async SQLAlchemy** (`asyncpg`). Celery workers use **sync SQLAlchemy** (`psycopg`). The same declarative models and the same repository interfaces are used by both; only the session factory differs. Attempting to run async SQLAlchemy inside Celery prefork workers is a known source of event-loop corruption, and we will not do it.

Consequence: service-layer functions that must be callable from both contexts are written against a repository protocol, with a thin sync and async implementation. Services that are worker-only (sync engine) or request-only (invoice list endpoints) are not forced into this shape.

### 3.4 Pinned runtime versions, and one constraint worth knowing about

Verified against PyPI, the npm registry, nodejs.org, and Docker Hub on 2026-08-23. The full list with rationale lives in [IMPLEMENTATION_PLAN](./IMPLEMENTATION_PLAN.md) § "Dependencies to install"; these four are recorded here because they are architectural.

| Runtime | Pinned | Constraint that decided it |
| --- | --- | --- |
| PostgreSQL | `postgres:18.6` | Current stable major, exact-tag pinned |
| Redis (server) | `redis:8` | Current stable |
| Python | 3.13 | **Celery 5.6.3 does not declare 3.14 support.** Celery is the binding constraint, not FastAPI or SQLAlchemy |
| Node | 24 LTS | Node 26 is *Current*, not LTS |

**PostgreSQL 18 is a version choice, not a feature dependency.** Everything the data model uses — JSONB, partial and expression indexes, native ENUM types, CITEXT, `ON CONFLICT`, row-level security, `TIMESTAMPTZ` — is present in PostgreSQL 16. No 18-only feature is used, and none should be introduced without a recorded decision, because doing so converts a reversible version pin into a migration. If a deployment target only offers 16, the schema runs there unchanged.

**PostgreSQL 18 changed its data directory layout.** The container volume mounts at `/var/lib/postgresql`, not `/var/lib/postgresql/data` — 18 stores data in a major-version-specific subdirectory so `pg_upgrade --link` need not cross a mount boundary. Mounting the pre-18 path makes the image refuse to start. This is a packaging detail, not a schema dependency; the "no 18-only feature" constraint above is unaffected.

**The Redis version split is deliberate and easy to get wrong.** The Redis *server* is 8.x; the Python *client* is `redis==6.4.0`, not 8.1.0. redis-py 6.4.0 speaks to a Redis 8 server without issue.

The constraint comes from `celery[redis]` — the **extra**, not the base package — which pulls `kombu[redis]` and its `redis!=4.5.5,!=5.0.2,<6.5,>=4.5.2` pin. This distinction is load-bearing and was verified empirically on 2026-08-23:

| Declaration | Result |
| --- | --- |
| `celery==5.6.3` + `redis==8.1.0` | **Resolves cleanly** — base Celery declares no redis dependency whatsoever |
| `celery[redis]==5.6.3` + `redis==8.1.0` | **Unsatisfiable** — the resolver rejects it |
| `celery[redis]==5.6.3` + `redis==6.4.0` | ✅ Correct |

We depend on `celery[redis]`, and the extra is **required rather than cosmetic**. Declaring plain `celery` would let `redis==8.1.0` resolve happily and then leave kombu's redis transport importing an untested client at runtime — trading a loud resolve-time failure for a quiet production one. Depending on the extra is what converts this document's prose into a constraint the resolver enforces on every `uv lock`.

---

## 4. Monorepo layout

```
chase/
├── Makefile                      # bootstrap, dev, test, lint, typecheck, migrate
├── docker-compose.yml            # postgres, redis, api, worker, beat
├── .env.example
├── docs/                         # this directory
├── apps/
│   ├── api/                      # FastAPI backend  (the only backend)
│   │   ├── pyproject.toml
│   │   ├── alembic/
│   │   │   └── versions/
│   │   └── src/chase/
│   │       ├── main.py           # app factory, middleware, lifespan
│   │       ├── config.py         # pydantic-settings; ALL env access lives here
│   │       ├── db/               # engine, session factories, base model, RLS helpers
│   │       ├── models/           # SQLAlchemy models (one module per aggregate)
│   │       ├── schemas/          # Pydantic request/response DTOs
│   │       ├── api/v1/
│   │       │   ├── deps.py       # auth, org resolution, permission, pagination
│   │       │   ├── routers/      # thin HTTP adapters ONLY
│   │       │   └── webhooks/     # quickbooks, stripe, gmail
│   │       ├── services/         # ALL business logic (see §5)
│   │       ├── providers/        # external-system adapters (see §6)
│   │       │   ├── accounting/   # base.py, quickbooks/
│   │       │   ├── email/        # base.py, gmail/
│   │       │   ├── billing/      # stripe/
│   │       │   └── llm/          # base.py, openai/
│   │       ├── policy/           # deterministic collection rules (see AI.md)
│   │       ├── workers/          # celery app, tasks, schedules
│   │       ├── core/             # errors, logging, crypto, ids, pagination, clock
│   │       └── testing/          # factories, fakes for every provider
│   ├── web/                      # Next.js
│   │   └── src/
│   │       ├── app/(marketing)/  # /, /pricing, /security
│   │       ├── app/(auth)/       # /login, /signup
│   │       ├── app/(app)/        # /dashboard, /invoices, /customers, /actions, /settings/*
│   │       ├── components/ui/    # shadcn
│   │       ├── components/       # domain components (ActionCard, InvoiceTimeline, …)
│   │       └── lib/api/          # generated client + fetch wrapper
│   └── mobile/                   # Expo — NOT CREATED until Phase 9 (plan C4)
├── packages/
│   ├── api-client/               # TS types generated from OpenAPI + a hand-written
│   │                             #   fetch wrapper (committed; CI fails on a diff)
│   └── tsconfig/                 # shared TS config
├── docker/postgres/init/         # creates the least-privileged `chase_app` role
└── tools/                        # lint_org_scope.py, scan_secrets.py, gen_secrets.py
    └── fixtures/                 # a deliberately-unscoped repository, so the lint
                                  #   rule can be watched to fail
```

**Rule:** `packages/api-client` is generated from the FastAPI OpenAPI schema by `make gen-client`. Web and mobile both consume it. Hand-editing it is a lint failure. This is how "one backend, two clients" stays honest.

---

## 5. Backend layering

```
HTTP router  →  service  →  repository  →  SQLAlchemy
     ↑            ↓
   DTOs      provider adapters (QBO / Gmail / Stripe / LLM)
```

Hard rules:

- **Routers contain no business logic.** A router validates input, resolves the caller's org + permission via dependencies, calls exactly one service method, and maps the result to a DTO. If a router has an `if` about domain state, it is in the wrong place.
- **Services never see `Request`, cookies, or headers.** They take an `ActorContext` (`user_id`, `organization_id`, `role`, `request_id`) plus typed arguments. This makes every service callable identically from a Celery task.
- **Repositories are the only place raw queries live**, and every repository method for an org-owned entity takes `organization_id` as a *mandatory first positional argument*. Not a keyword with a default. Not derived inside. See [SECURITY §3](./SECURITY.md).
- **Providers are the only code that performs outbound network I/O.** Services depend on the provider *protocol*, never a concrete class. Tests inject fakes from `chase/testing/`.

### 5.1 Services

| Service | Owns |
| --- | --- |
| `IdentityService` | Clerk JWT verification, user projection upsert, Clerk webhook handling. Replaces the first-party `AuthService` |
| `OrganizationService` | Org creation, membership, roles, settings, invitations |
| `SyncService` | Orchestrates provider sync; owns `sync_jobs` lifecycle and cursors |
| `InvoiceService` | Invoice reads, filters, derived overdue state |
| `CustomerService` | Customer reads + behavioural metric recomputation |
| `RecommendationService` | Facts → policy → LLM → validated recommendation |
| `CollectionService` | Approval workflow, message generation, send execution |
| `ConversationService` | Thread/message persistence, inbound reply classification routing |
| `SubscriptionService` | Stripe state sync, entitlement evaluation, quota checks |
| `NotificationService` | In-app + system email notifications |
| `AuditService` | Append-only audit writes (called by every mutating service) |

`QuickBooksService` and `GmailService` from the spec's list are deliberately **not** services — they are provider adapters (§6). Naming them as services invites provider-specific logic to leak into the domain, which §11 forbids.

---

## 6. Provider abstractions

Three seams, each a `typing.Protocol` with a registry keyed by a provider enum stored on the row.

### 6.1 `AccountingProvider`

```python
class AccountingProvider(Protocol):
    name: ClassVar[AccountingProviderName]

    def authorization_url(self, state: str, code_challenge: str) -> str: ...
    async def exchange_code(self, code: str, realm_id: str) -> ProviderTokens: ...
    async def refresh_tokens(self, refresh_token: str) -> ProviderTokens: ...
    async def revoke(self, tokens: ProviderTokens) -> None: ...

    async def fetch_customers(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawCustomer]: ...
    async def fetch_invoices(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawInvoice]: ...
    async def fetch_payments(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[RawPayment]: ...

    def verify_webhook(self, body: bytes, headers: Mapping[str, str]) -> bool: ...
    def parse_webhook(self, body: bytes) -> list[ChangeNotification]: ...
```

`RawCustomer` / `RawInvoice` / `RawPayment` are **provider-neutral canonical models**. QuickBooks-shaped JSON is normalized inside `providers/accounting/quickbooks/mapper.py` and never escapes it. A Xero adapter later implements the same protocol and its own mapper; nothing in `services/` changes. That is the entire test of whether §11 was satisfied — and it's enforceable: a lint rule forbids importing `providers.accounting.quickbooks` from anywhere outside `providers/accounting/` and the provider registry. **Not yet built** — `tools/lint_provider_imports.py` lands in Phase 2 alongside the adapter, with a deliberately-violating fixture and a test asserting the rule rejects it, mirroring `tools/lint_org_scope.py` ([PHASE_2_PLAN §7](./PHASE_2_PLAN.md)).

Note the asymmetry the protocol must tolerate: QuickBooks webhooks notify *that* an entity changed, not *what* it changed to. So `parse_webhook` returns change notifications, and the sync path re-fetches. A provider that sends full payloads still fits (it can return notifications and let the fetch be a cache hit).

### 6.2 `EmailProvider`

```python
class EmailProvider(Protocol):
    name: ClassVar[EmailProviderName]

    def authorization_url(self, state: str, code_challenge: str) -> str: ...
    async def exchange_code(self, code: str) -> ProviderTokens: ...
    async def refresh_tokens(self, refresh_token: str) -> ProviderTokens: ...
    async def revoke(self, tokens: ProviderTokens) -> None: ...

    async def send_message(self, ctx: ConnCtx, msg: OutboundMessage) -> SentMessageRef: ...
    async def create_draft(self, ctx: ConnCtx, msg: OutboundMessage) -> DraftRef: ...
    async def get_thread(self, ctx: ConnCtx, thread_id: str) -> Thread: ...
    async def get_message(self, ctx: ConnCtx, message_id: str) -> InboundMessage: ...
    async def sync_messages(self, ctx: ConnCtx, cursor: SyncCursor) -> Page[InboundMessage]: ...

    @property
    def capabilities(self) -> EmailCapabilities: ...   # can_send, can_read, can_push
```

`capabilities` is load-bearing, not decorative. Gmail's granted scope set determines whether reply ingestion (and therefore promise/dispute detection) is possible at all — see [INTEGRATIONS §3](./INTEGRATIONS.md). The UI reads capabilities and degrades honestly rather than showing features that silently do nothing.

### 6.3 `LLMProvider`

```python
class LLMProvider(Protocol):
    async def complete_structured(
        self, *, prompt: RenderedPrompt, schema: type[BaseModel], model: str,
    ) -> StructuredResult: ...
```

Selected by `LLM_PROVIDER` env var. `.env.example` ships `OPENAI_API_KEY` per spec §34; an Anthropic adapter is a drop-in for the same protocol. No prompt text lives outside `services/ai/prompts/`, versioned as files.

---

## 7. Data flow: sync

```
QBO webhook  ──┐
Scheduled poll ┼─→ enqueue SyncJob(org, provider, scope, cursor)
Manual "Sync" ─┘            │
                            ▼
              worker: acquire per-connection Redis lock
                            │
              fetch page → normalize → upsert by (org_id, provider, external_id)
                            │
                  ┌─────────┴─────────┐
                  ▼                   ▼
        recompute customer      enqueue recommendation
        behaviour metrics       refresh for changed invoices
```

Design points:

- **Sync is always a job, never a request.** Endpoints enqueue and return a `sync_job` id; the UI polls or subscribes.
- **A per-connection advisory lock** (Redis, with a TTL longer than the job timeout) prevents concurrent syncs on one connection from interleaving upserts.
- **Upsert is by natural key** `(organization_id, provider, external_id)` with `ON CONFLICT DO UPDATE`, guarded by `last_synced_at`/provider `updated_at` so an out-of-order page can't overwrite newer data with older.
- **Webhooks are enqueue-only.** The HTTP handler verifies the signature, writes a `webhook_events` row (unique on `(provider, external_event_id)`), enqueues, and returns 2xx in single-digit milliseconds. All actual work is in the worker. Duplicate deliveries collide on the unique index and become no-ops.
- **Deletes are soft.** Provider-side deletion sets `deleted_at`; we never hard-delete synced financial records, because audit trails reference them.

## 8. Data flow: recommendation → send

```
invoice changes / daily evaluation
        │
        ▼
FactBuilder ── deterministic facts (days_overdue, balance, history, prior reminders,
        │       active promise, active dispute, reliability, relative value)
        ▼
CollectionPolicy.allowed_actions(facts) ──→ hard gates:
        │        dispute active → {PAUSE_COLLECTION}
        │        promise active & not due → {PAUSE_COLLECTION}
        │        not overdue → {NO_ACTION}
        ▼
   |allowed| == 1 ?  ──yes──→ record recommendation, NO LLM CALL (cost + determinism)
        │ no
        ▼
LLMProvider.complete_structured(schema=RecommendationOutput)
        │
        ▼
validate: schema → action ∈ allowed → confidence range → no fabricated facts
        │  (on any failure: fall back to policy's safe default, log, flag)
        ▼
ai_recommendations row (status = PENDING_REVIEW)
        │
        ▼
Action Center → user APPROVE / EDIT / SKIP / DISMISS
        │
        ▼ (approve only)
collection_actions row → send job → EmailProvider.send_message
        │
        ▼
messages row (direction=OUTBOUND) + audit_log + conversation thread link
```

The `|allowed| == 1` short-circuit matters: for the large majority of invoices the deterministic layer already fully determines the answer, and we neither pay for nor risk an LLM call. The model is used where it adds value — tone, urgency, timing, and the human-readable reason.

---

## 9. Observability

- **Structured JSON logs** (`structlog`), every line carrying `request_id`, `organization_id`, `user_id`, and, in workers, `job_id` + `task_name` + `attempt`.
- **Request ID** generated in middleware or taken from `X-Request-ID`, propagated into Celery task headers so a webhook can be traced end to end.
- **Never logged:** provider access/refresh tokens, Clerk session tokens, full email bodies, full LLM prompts. AI calls log `model`, `prompt_version`, token counts, latency, `fact_hash`, and the validated output — not the raw customer text.
- **Health:** `GET /health` (liveness, no dependency checks, always fast) and `GET /ready` (DB + Redis reachable; used by the orchestrator to gate traffic). These must not be confused — a DB blip should not trigger a pod restart loop.
- **Error tracking:** Sentry-compatible seam behind `core/errors.py`, initialized only when a DSN is configured.

---

## 10. Deferred by design (extension points, not implementations)

| Future | Seam that already exists in V1 | What is *not* built |
| --- | --- | --- |
| Xero | `AccountingProvider` + provider enum + per-connection cursors | Any Xero code |
| Outlook | `EmailProvider` + capabilities | Any Microsoft Graph code |
| Auto-send | `collection_actions.status` machine + `organizations.approval_mode` setting, hard-coded to `MANUAL` in V1 | The scheduler that would execute unapproved actions |
| SMS / WhatsApp | `messages.channel` column (`EMAIL` only in V1) | Any channel adapter |
| Analytics | `audit_logs` as event source | Any warehouse/ETL |
| Multi-org membership | `memberships` is already a join table; only a unique constraint and a resolver dependency enforce one-org-per-user | Any org switcher UI, active-org header, or cross-org query support |

Each is a column or a protocol, costing near-zero today, and removes a migration later. Nothing beyond that is built.
