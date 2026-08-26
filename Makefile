# Chase — one entry point across two ecosystems (ARCHITECTURE §3).
# Requires: docker, uv, pnpm.  Nothing else is installed natively.

SHELL := /bin/sh
API   := apps/api
UV    := uv --directory $(API)
COMPOSE := docker compose

.DEFAULT_GOAL := help
.PHONY: help bootstrap gen-secrets up down down-v logs ps psql redis-cli \
        migrate migrate-down revision seed dev dev-api dev-web dev-worker \
        test test-api test-web lint lint-api lint-web fmt typecheck \
        gen-client openapi check lint-org-scope-fixture secret-scan clerk-check

help: ## List targets
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

# --- Setup -------------------------------------------------------------------

bootstrap: ## Install deps (uv + pnpm), create .env, generate dev secrets
	@test -f .env || (cp .env.example .env && echo "created .env from .env.example")
	$(UV) sync --frozen
	pnpm install --frozen-lockfile
	@$(MAKE) gen-secrets

gen-secrets: ## Fill APP_SECRET / ENCRYPTION_KEY in .env if empty
	@$(UV) run python ../../tools/gen_secrets.py ../../.env

# --- Infrastructure ----------------------------------------------------------

up: ## Start postgres, redis, api, worker, beat
	$(COMPOSE) up -d --wait postgres redis
	$(COMPOSE) up -d api worker beat

down: ## Stop containers (keeps volumes)
	$(COMPOSE) down

down-v: ## Stop containers AND drop volumes (destroys local data)
	$(COMPOSE) down -v

logs: ## Tail all container logs
	$(COMPOSE) logs -f

ps: ## Container status
	$(COMPOSE) ps

psql: ## psql as the OWNER role (bypasses RLS)
	$(COMPOSE) exec postgres psql -U chase -d chase

redis-cli: ## Redis shell
	$(COMPOSE) exec redis redis-cli

# --- Database ----------------------------------------------------------------

migrate: ## alembic upgrade head (connects as the migration role)
	$(UV) run alembic upgrade head

migrate-down: ## alembic downgrade base
	$(UV) run alembic downgrade base

revision: ## Autogenerate a revision:  make revision m="add widgets"
	$(UV) run alembic revision --autogenerate -m "$(m)"

seed: ## Demo org + owner/admin/member + one pending invitation
	$(UV) run python -m chase.scripts.seed

# --- Development -------------------------------------------------------------

dev: ## api (reload) + worker + web, together
	@trap 'kill 0' EXIT INT TERM; \
	$(MAKE) dev-api & \
	$(MAKE) dev-worker & \
	$(MAKE) dev-web & \
	wait

dev-api: ## FastAPI with reload on :8000
	$(UV) run uvicorn chase.main:app --reload --host 127.0.0.1 --port 8000

dev-worker: ## Celery worker (sync engine)
	$(UV) run celery -A chase.workers.celery_app:celery_app worker --loglevel=INFO --concurrency=2

dev-web: ## Next.js dev server on :3000
	pnpm --filter @chase/web dev

# --- Quality -----------------------------------------------------------------

test: test-api test-web ## pytest + vitest

test-api: ## pytest (spins up a disposable schema against the running postgres)
	$(UV) run pytest

test-web: ## vitest
	pnpm --filter @chase/web test

lint: lint-api lint-web ## ruff + mypy + eslint + tsc

lint-api: ## ruff + mypy + the org-scope rule + secret scan
	$(UV) run ruff check src tests ../../tools
	$(UV) run ruff format --check src tests ../../tools
	$(UV) run mypy
	# Tool paths are relative to apps/api: `uv --directory` runs from there.
	$(UV) run python ../../tools/lint_org_scope.py src/chase/repositories
	@$(MAKE) lint-org-scope-fixture
	@$(MAKE) secret-scan

clerk-check: ## Preflight the Clerk configuration before signing in
	uv run --project $(API) python tools/check_clerk_config.py

secret-scan: ## Refuse to commit a credential (scans TRACKED files)
	# Run from the repo root, not apps/api: `git ls-files` is scoped to the
	# working directory, so running it from apps/api would silently skip the
	# web app, the workflows, and .env.example -- the files most likely to
	# carry a pasted secret.
	uv run --project $(API) python tools/scan_secrets.py

lint-org-scope-fixture: ## The org-scope rule must still FAIL on the fixture
	@if $(UV) run python ../../tools/lint_org_scope.py --models src/chase/models ../../tools/fixtures/unscoped_query.py >/dev/null 2>&1; then \
		echo 'FAIL: the org-scope rule passed a file that violates it'; exit 1; \
	else \
		echo 'org-scope rule correctly rejects the fixture'; \
	fi

lint-web: ## eslint + tsc
	pnpm -r lint
	pnpm -r typecheck

fmt: ## ruff format + prettier-via-eslint --fix
	$(UV) run ruff format src tests
	$(UV) run ruff check --fix src tests
	pnpm -r lint --fix

typecheck: ## mypy + tsc only
	$(UV) run mypy
	pnpm -r typecheck

check: ## Everything CI runs
	@$(MAKE) lint
	$(UV) run alembic check
	@$(MAKE) test
	@$(MAKE) gen-client
	@git diff --exit-code -- packages/api-client || \
	  (echo "gen-client is not deterministic or the client is stale — commit the regenerated output"; exit 1)

# --- Client generation -------------------------------------------------------

openapi: ## Dump the OpenAPI 3.1 schema to packages/api-client/openapi.json
	$(UV) run python -m chase.scripts.dump_openapi ../../packages/api-client/openapi.json

gen-client: openapi ## OpenAPI -> packages/api-client (deterministic; committed)
	pnpm --filter @chase/api-client generate
