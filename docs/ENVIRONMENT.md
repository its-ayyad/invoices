# Chase — Configuration & Environment

> Status: **Phase 0 proposal.** All configuration is read in exactly one place: `apps/api/src/chase/config.py` (pydantic-settings). Direct `os.environ` access anywhere else is a lint failure — this is what makes the list below exhaustive and auditable.

---

## 1. Principles

1. **Secrets never in source, never in git.** `.env` is git-ignored; `.env.example` ships placeholders only. Production secrets come from the platform's secret manager.
2. **Typed and validated at boot.** The settings model validates on startup; a missing required secret is a crash at boot, not a 500 at 3am. Non-production defaults exist only for non-secret values.
3. **Fail closed.** Every safety-relevant flag defaults to the safe value. `FEATURE_AUTO_SEND` defaults to `false` and is additionally blocked by a DB CHECK constraint in V1.
4. **Behaviour that a business owner might reasonably want different is config, not a constant** — reminder cadence, confidence thresholds, quiet hours, retention windows.

---

## 2. Required in every environment

```dotenv
APP_ENV=local                      # local | test | staging | production
APP_URL=http://localhost:3000      # public web origin; OAuth redirects derive from this
API_URL=http://localhost:8000
LOG_LEVEL=INFO
LOG_FORMAT=json                    # json | console

DATABASE_URL=postgresql+asyncpg://chase_app:chase_app@localhost:5432/chase
DATABASE_URL_SYNC=postgresql+psycopg://chase_app:chase_app@localhost:5432/chase   # Celery workers
DATABASE_URL_MIGRATE=postgresql+psycopg://chase:chase@localhost:5432/chase        # Alembic only
REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/1
CELERY_RESULT_BACKEND=redis://localhost:6379/2

APP_SECRET=                        # 32+ random bytes, base64; signs invitation tokens and OAuth state
ENCRYPTION_KEY=                    # 32 random bytes, base64; wraps provider tokens (local/dev)
# ENCRYPTION_KEY_ARN=              # production: KMS key that wraps the data key instead
CORS_ORIGINS=http://localhost:3000
```

**Three database URLs, two roles — added in Phase 1.** [DATA_MODEL §2](./DATA_MODEL.md) requires that "the migration role bypasses" row-level security. In PostgreSQL that is only true of a role that *owns* the tables, so one URL cannot be both the migration role and the application role:

| Variable | Role | Why |
| --- | --- | --- |
| `DATABASE_URL`, `DATABASE_URL_SYNC` | `chase_app` | The API and the workers. **Subject to** every RLS policy, and granted only `INSERT`/`SELECT` on `audit_logs` so append-only is enforced by the database rather than by review |
| `DATABASE_URL_MIGRATE` | `chase` | Alembic only. Owns the tables and therefore bypasses RLS, which is what lets a migration backfill across tenants |

If the API ever connects with `DATABASE_URL_MIGRATE`, every RLS policy in the schema becomes silently inert and the isolation suite passes for the wrong reason. The application role is created by `docker/postgres/init/00-app-role.sql`; its table grants are issued by the migration that creates each table, so they travel with the schema instead of drifting from it.

## 2.1 Authentication (Clerk)

```dotenv
CLERK_PUBLISHABLE_KEY=             # web + mobile clients
CLERK_SECRET_KEY=                  # backend API calls to Clerk
CLERK_ISSUER=https://<slug>.clerk.accounts.dev   # exact `iss` claim to require
CLERK_JWKS_URL=${CLERK_ISSUER}/.well-known/jwks.json
CLERK_AUTHORIZED_PARTIES=http://localhost:3000   # comma-separated; the `azp` allowlist
CLERK_WEBHOOK_SECRET=              # Svix signing secret for /webhooks/clerk
CLERK_JWKS_CACHE_SECONDS=3600
```

`CLERK_AUTHORIZED_PARTIES` is the one that silently breaks security if left empty: without it, a session token minted for any other application on the same Clerk instance verifies successfully. The settings model **rejects an empty value in non-local environments at boot** rather than defaulting to permissive.

No `PASSWORD_*`, `LOGIN_*`, or token-TTL variables exist — Clerk owns that configuration, and it is recorded in `docs/runbooks/clerk.md` rather than in env.

## 3. AI

```dotenv
LLM_PROVIDER=openai
OPENAI_API_KEY=
AI_MODEL=                          # pinned model id — set explicitly, never "latest"
AI_MODEL_CLASSIFIER=               # cheaper model for reply classification
AI_PROMPT_VERSION=v1
AI_MAX_TOKENS=1024
AI_TIMEOUT_SECONDS=20
AI_MAX_RETRIES=1
AI_MIN_CONFIDENCE=0.60             # below → downgrade to REQUEST_OWNER_REVIEW
AI_PROMISE_CONFIDENCE=0.75         # below → promise flagged for user confirmation
AI_MONTHLY_TOKEN_BUDGET_PER_ORG=2000000
AI_ENABLED=true                    # false → policy-only recommendations (a real, supported mode)
```

## 4. QuickBooks

> Values verified 2026-08-27; see [INTEGRATIONS §1](./INTEGRATIONS.md) and
> [PHASE_2_PLAN §2](./PHASE_2_PLAN.md) for the source behind each. These variables are
> **declared here but not yet read** — `config.py` gains them with the Phase 2 code, so the
> catalogue and the settings model land together rather than drifting.

```dotenv
QUICKBOOKS_CLIENT_ID=
QUICKBOOKS_CLIENT_SECRET=
QUICKBOOKS_REDIRECT_URI=http://localhost:8000/api/v1/integrations/accounting/quickbooks/callback
# sandbox | production. Selects the API base URL and the credential pair.
# The OAuth authorize/token/revoke endpoints are IDENTICAL for both.
QUICKBOOKS_ENVIRONMENT=sandbox
QUICKBOOKS_WEBHOOK_VERIFIER_TOKEN=
# API schema version. >= 75 required; 1-74 were retired 2025-08-01, and omitting
# it silently falls back to the 2014 schema. Pinned, never "latest" (QB9).
QUICKBOOKS_MINOR_VERSION=75
# Steady state is webhook + CDC driven; this is the safety poll, not the primary path.
QUICKBOOKS_SYNC_INTERVAL_MINUTES=30
# Delta-window overlap for clock skew. Safe because upserts are idempotent.
QUICKBOOKS_SYNC_OVERLAP_MINUTES=5
# Below the documented 500/min per-realm ceiling.
QUICKBOOKS_MAX_RPS=8
# Sources disagree (10 vs 40). We take the conservative reading (QB4).
QUICKBOOKS_MAX_CONCURRENCY=10
# CDC cannot look back further than 30 days, so a connection idle beyond this
# threshold CANNOT be caught up incrementally and is forced to a full resync.
# Set safely below the provider ceiling.
QUICKBOOKS_FULL_RESYNC_AFTER_IDLE_DAYS=25
# Refresh tokens rotate every ~24-26h (Nov 2025 policy change), so an idle
# connection can die on its own. Keep-alive runs inside this window.
QUICKBOOKS_TOKEN_KEEPALIVE_HOURS=12
```

`QUICKBOOKS_FULL_RESYNC_AFTER_IDLE_DAYS` and `QUICKBOOKS_TOKEN_KEEPALIVE_HOURS` are
configuration rather than constants for the same reason as the `COLLECTION_*` settings:
both encode a provider limit that Intuit can change without notice, and discovering that
by way of a silently stale ledger is unacceptable.

**Sandbox observation, 2026-08-27 (INTEGRATIONS Correction 2a, PHASE_2_PLAN V17):** the
refresh token our live sandbox connection received is valid for **~101 days**, not the
announced 5 years — that policy has not reached this realm yet. `QUICKBOOKS_TOKEN_KEEPALIVE_HOURS`
is therefore doing real work today: a connection left idle past ~100 days dies and the user
must reconnect. Do not raise it toward the token lifetime on the assumption that tokens are
long-lived.

## 5. Gmail

```dotenv
GMAIL_CLIENT_ID=
GMAIL_CLIENT_SECRET=
GMAIL_REDIRECT_URI=http://localhost:8000/api/v1/integrations/email/gmail/callback
GMAIL_MODE=draft                   # draft | send  — draft until Google verification lands
GMAIL_SCOPE_TIER=1                 # 0=compose/draft, 1=send, 2=send+read (see INTEGRATIONS §3.2)
GMAIL_PUBSUB_TOPIC=                # tier 2 only
GMAIL_PUBSUB_AUDIENCE=             # OIDC audience for verifying push requests
GMAIL_WATCH_RENEW_HOURS=144
```

`GMAIL_MODE=draft` is the safe default and the documented fallback for un-verified environments. Flipping it to `send` in production is a deliberate, reviewed change.

## 6. Stripe

```dotenv
STRIPE_SECRET_KEY=
STRIPE_PUBLISHABLE_KEY=
STRIPE_WEBHOOK_SECRET=
STRIPE_PRICE_STARTER=
STRIPE_PRICE_PRO=
STRIPE_PRICE_BUSINESS=
STRIPE_TRIAL_DAYS=7
STRIPE_PORTAL_RETURN_URL=${APP_URL}/settings/billing
BILLING_ENABLED=true               # false in local dev → entitlement checks pass
```

Plan → invoice-cap mapping is a **server-side constant keyed by the plan enum**, not an env var and not Stripe metadata. A typo in a dashboard field must not be able to change what a customer is entitled to.

## 7. Transactional email (system mail, not customer mail)

```dotenv
EMAIL_PROVIDER=console             # console | resend | postmark
EMAIL_FROM="Chase <noreply@example.com>"
EMAIL_REPLY_TO=support@example.com
RESEND_API_KEY=
```

## 8. Collection policy defaults

Org-level settings override these; they are the defaults for a new organization.

```dotenv
COLLECTION_MIN_DAYS_BETWEEN_REMINDERS=5
COLLECTION_DUE_SOON_DAYS=3
COLLECTION_PROMISE_GRACE_DAYS=2       # wait after a promised date before resuming
COLLECTION_PROMISE_DEFAULT_DAYS=7     # when a reply promises payment with no date
COLLECTION_MAX_REMINDERS_PER_INVOICE=5
COLLECTION_QUIET_HOURS_START=18:00
COLLECTION_QUIET_HOURS_END=08:00
COLLECTION_DEFAULT_TONE=PROFESSIONAL

# Missing-fact policy — see AI.md §2.1 and rules P5a / P8b
COLLECTION_NO_DUE_DATE_AGE_DAYS=30       # invoice with no due date: age before a FRIENDLY reminder is permitted at all
COLLECTION_UNKNOWN_HISTORY_GRACE_DAYS=3  # grace for a customer with <3 completed invoices (an ORG default, never a claim about the customer)
COLLECTION_MIN_CUSTOMERS_FOR_DECILE=10   # below this, relationship-value deciles are undefined and P13 is skipped
```

The three missing-fact settings exist because the alternative is a hard-coded number that reads, in the UI, as a fact about someone's customer. `COLLECTION_UNKNOWN_HISTORY_GRACE_DAYS` in particular is the organization's own default applied in the absence of evidence — [AI.md §2.1](./AI.md) specifies the language the UI must use so it is never mistaken for observed behaviour. `COLLECTION_MIN_CUSTOMERS_FOR_DECILE` guards a statistic that is meaningless on a small ledger: a "top decile" of four customers is not a top decile.

## 9. Security & limits

```dotenv
RATE_LIMIT_API_PER_MIN=300
RATE_LIMIT_AI_PER_HOUR=60
RATE_LIMIT_SYNC_PER_HOUR=6
RATE_LIMIT_ORG_CREATE_PER_HOUR=3
RATE_LIMIT_INVITE_PER_HOUR=20
INVITATION_TTL_HOURS=168
JWT_CLOCK_SKEW_SECONDS=5
```

Credential policy, lockout thresholds, MFA, and session lifetimes are configured in the Clerk dashboard, not here.

## 10. Feature flags

```dotenv
FEATURE_AUTO_SEND=false            # MUST remain false in V1; also DB-CHECK-constrained
FEATURE_REPLY_INGESTION=false      # requires Gmail tier 2
FEATURE_MOBILE_API=true
FEATURE_XERO=false                 # no implementation exists; flag reserves the seam
FEATURE_MULTI_ORG=false            # V1: one org per user, enforced by U(user_id) on memberships
```

## 11. Retention & observability

```dotenv
RETENTION_AUDIT_LOG_MONTHS=24
RETENTION_MESSAGE_BODY_MONTHS=24
RETENTION_WEBHOOK_EVENT_DAYS=30
RETENTION_SYNC_JOB_DAYS=90
DELETION_GRACE_PERIOD_DAYS=30
SENTRY_DSN=
OTEL_EXPORTER_OTLP_ENDPOINT=
```

---

## 12. Decisions that are configuration *because* they will change

Worth stating explicitly, since spec §40.14 asks for it — these are not arbitrary knobs:

| Setting | Why it must be configurable |
| --- | --- |
| `GMAIL_MODE`, `GMAIL_SCOPE_TIER` | Google verification status differs per environment and changes over time; the product must run correctly in all three states |
| `AI_MODEL`, `AI_PROMPT_VERSION` | Model deprecation and prompt iteration must not require a code deploy; both are recorded on every recommendation for traceability |
| `AI_MIN_CONFIDENCE`, `AI_PROMISE_CONFIDENCE` | Thresholds need tuning against real outcomes once live data exists |
| `AI_ENABLED` | A kill switch for a misbehaving model that degrades to deterministic mode rather than an outage |
| `COLLECTION_*` | The right cadence differs by industry; also the levers a support conversation will reach for |
| `COLLECTION_NO_DUE_DATE_AGE_DAYS`, `COLLECTION_UNKNOWN_HISTORY_GRACE_DAYS`, `COLLECTION_MIN_CUSTOMERS_FOR_DECILE` | These are the numbers the system uses *in place of* facts it does not have. They must be visible, tunable, and attributable to the organization's own policy rather than buried as constants that later read as claims about a customer |
| `QUICKBOOKS_ENVIRONMENT`, `QUICKBOOKS_MAX_RPS` | Sandbox/production split and provider limits that change without notice |
| `STRIPE_PRICE_*` | Price objects differ per Stripe environment; prices change without a schema change |
| `FEATURE_AUTO_SEND` | The V1 safety boundary — and the flag that must be defended by more than one mechanism |
| `RETENTION_*` | Contractual and jurisdictional obligations vary per customer |
| `RATE_LIMIT_*` | Must be tunable under incident conditions without a deploy |
| `CLERK_AUTHORIZED_PARTIES`, `CLERK_ISSUER` | Differ per environment (dev/staging/production Clerk instances); a wrong value is a security failure, not a config annoyance, so both are validated at boot |

---

## 13. Local development

```bash
make bootstrap     # install deps (uv + pnpm), copy .env.example, generate dev secrets
make up            # docker compose: postgres, redis, api, worker, beat
make migrate       # alembic upgrade head
make seed          # demo org + fixture invoices, so the UI is usable without QuickBooks
make dev           # api (reload) + web (next dev) + worker
make test          # pytest + vitest
make lint          # ruff + mypy + eslint + tsc
make gen-client    # OpenAPI → packages/api-client
```

`docker-compose.yml` provides **`postgres:18.6`**, **`redis:8`**, `api`, `worker`, and `beat`. The web app runs on the host by default (faster HMR) with a compose profile available for production-like runs.

Both images are pinned to an exact tag, not a floating major. A `postgres:18` tag that silently advances a minor version between a developer's machine and CI is a class of "works locally" bug that costs more to diagnose than the pin costs to maintain. Minor bumps are a deliberate, reviewed commit.

**`make seed` matters more than it looks:** it lets Phases 3–4 be built and demoed without a live QuickBooks sandbox connection, which decouples UI and AI work from integration availability.
