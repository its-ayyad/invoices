"""The only place in the codebase that reads the environment.

Enforced by the ruff ``banned-api`` rule on ``os.environ`` / ``os.getenv`` (see
pyproject). That rule is what makes ``docs/ENVIRONMENT.md`` an exhaustive,
auditable catalogue rather than an aspiration: a variable that is not declared
here cannot be read anywhere.

Validation happens on the first ``get_settings()`` call -- i.e. at boot -- so a
missing required secret is a crash on startup, not a 500 at 3am
(ENVIRONMENT.md 1.2).
"""

from __future__ import annotations

import base64
import binascii
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["local", "test", "staging", "production"]


def _env_file_candidates() -> tuple[Path, ...]:
    """Every plausible ``.env`` location, nearest-last.

    A fixed ``parents[N]`` index was wrong: it assumes this file always sits at
    ``<repo>/apps/api/src/chase/config.py``. Inside the container the source is
    copied to ``/app/src/chase/``, where ``parents[4]`` is past the filesystem
    root and raises ``IndexError`` at import -- so every container crashed on
    startup before reading a single setting.

    Walking the ancestry instead works in both layouts. Missing files are
    ignored by pydantic-settings, and real environment variables outrank all of
    them, which is how the containers are actually configured (compose passes
    ``env_file`` as real env vars, so no ``.env`` exists in the image at all).
    """
    here = Path(__file__).resolve()
    # Nearest-last: pydantic-settings gives later entries priority, and the
    # working directory is the most specific answer available.
    return (*(parent / ".env" for parent in reversed(here.parents)), Path(".env"))


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings(BaseSettings):
    """The full configuration catalogue (docs/ENVIRONMENT.md).

    Fields for later phases are declared now, with safe defaults, so that
    ``.env.example`` and this model never drift. Declaring them costs nothing;
    discovering a typo in a production secret name at Phase 5 costs a lot.
    """

    model_config = SettingsConfigDict(
        env_file=_env_file_candidates(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- 2 Required in every environment -------------------------------------
    app_env: AppEnv = "local"
    app_url: str = "http://localhost:3000"
    api_url: str = "http://localhost:8000"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"

    database_url: str = "postgresql+asyncpg://chase_app:chase_app@localhost:5432/chase"
    database_url_sync: str = "postgresql+psycopg://chase_app:chase_app@localhost:5432/chase"
    # Phase 1 addition to the ENVIRONMENT.md catalogue. DATA_MODEL 2 requires the
    # migration role to bypass RLS; in PostgreSQL that is only true if it is a
    # *different*, table-owning role. One URL cannot be both.
    database_url_migrate: str = "postgresql+psycopg://chase:chase@localhost:5432/chase"

    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    app_secret: SecretStr = SecretStr("")
    encryption_key: SecretStr = SecretStr("")
    encryption_key_arn: str | None = None
    cors_origins: str = "http://localhost:3000"

    # --- 2.1 Authentication (Clerk) ------------------------------------------
    clerk_publishable_key: str = ""
    clerk_secret_key: SecretStr = SecretStr("")
    clerk_issuer: str = ""
    clerk_jwks_url: str = ""
    clerk_authorized_parties: str = ""
    clerk_webhook_secret: SecretStr = SecretStr("")
    clerk_jwks_cache_seconds: int = 3600

    # --- 3 AI (Phase 4) -------------------------------------------------------
    #
    # `ai_enabled` defaults to FALSE. The receivables product is deterministic
    # and complete without a model; AI is an addition to it, and a deployment
    # that has not deliberately turned it on should not be calling a third party
    # with a customer's ledger.
    #
    # Nothing in this block can prevent the application from starting. A missing
    # or unpaid key disables a feature, never the product -- refusing to boot
    # would take down invoicing to protect an optional capability.
    ai_enabled: bool = False
    ai_provider: Literal["gemini", "fake"] = "fake"
    gemini_api_key: SecretStr = SecretStr("")
    #: Informational, and it drives one guard: free-tier content may be used by
    #: Google to improve its products, which is acceptable for synthetic sandbox
    #: data and not for a customer's real ledger.
    gemini_api_tier: Literal["free", "paid"] = "free"
    ai_model: str = "gemini-3.5-flash-lite"
    ai_model_classifier: str = "gemini-3.1-flash-lite"
    # The two prompts version INDEPENDENTLY. A single shared setting silently
    # coupled them: bumping the recommendation prompt to v2 redirected the
    # message generator to a `message.v2.md` that does not exist, and drafting
    # failed at run time. They change for unrelated reasons and now say so.
    #
    # Prompts are versioned rather than edited -- the version is stored on every
    # recommendation and every usage row, so editing a shipped prompt in place
    # would make already-recorded decisions unreproducible.
    #: v2 added the rule telling the model that `needs_human_approval` is advisory.
    ai_recommendation_prompt_version: str = "v2"
    #: v1 is current: the message prompt has not needed a change.
    ai_message_prompt_version: str = "v1"
    ai_max_tokens: int = 1024
    ai_timeout_seconds: int = 20
    ai_max_retries: int = 1
    ai_min_confidence: float = 0.60
    ai_promise_confidence: float = 0.75
    ai_monthly_token_budget_per_org: int = 2_000_000

    # --- 4 QuickBooks (Phase 2) ----------------------------------------------
    quickbooks_client_id: str = ""
    quickbooks_client_secret: SecretStr = SecretStr("")
    quickbooks_redirect_uri: str = ""
    quickbooks_environment: Literal["sandbox", "production"] = "sandbox"
    quickbooks_webhook_verifier_token: SecretStr = SecretStr("")
    quickbooks_sync_interval_minutes: int = 30
    quickbooks_sync_overlap_minutes: int = 5
    quickbooks_max_rps: int = 8
    # API schema version. >= 75 is required: 1-74 were deprecated 2025-08-01 and
    # any request below 75 is now treated as 75. Omitting it entirely falls back
    # to the 2014 schema, which silently drops fields (QB9 -- re-verified
    # 2026-08-27, no v76 exists).
    quickbooks_minor_version: int = 75
    # Sources disagree (10 vs 40); the conservative reading is correct under
    # either, and being slower beats being throttled (QB4).
    quickbooks_max_concurrency: int = 10
    # CDC cannot look back further than 30 days, so a connection idle beyond
    # this threshold CANNOT be caught up incrementally and is forced to a full
    # resync. Set safely below the provider ceiling.
    quickbooks_full_resync_after_idle_days: int = 25
    # Refresh tokens rotate on a ~24-26h cadence (Nov 2025 policy change), so an
    # idle connection can die on its own. Keep-alive runs inside this window.
    quickbooks_token_keepalive_hours: int = 12

    # --- 5 Gmail (Phase 5) ----------------------------------------------------
    gmail_client_id: str = ""
    gmail_client_secret: SecretStr = SecretStr("")
    gmail_redirect_uri: str = ""
    gmail_mode: Literal["draft", "send"] = "draft"
    gmail_scope_tier: int = 1
    gmail_pubsub_topic: str = ""
    gmail_pubsub_audience: str = ""
    gmail_watch_renew_hours: int = 144

    # --- 6 Stripe (Phase 7) ---------------------------------------------------
    stripe_secret_key: SecretStr = SecretStr("")
    stripe_publishable_key: str = ""
    stripe_webhook_secret: SecretStr = SecretStr("")
    stripe_price_starter: str = ""
    stripe_price_pro: str = ""
    stripe_price_business: str = ""
    stripe_trial_days: int = 7
    stripe_portal_return_url: str = ""
    billing_enabled: bool = False

    # --- 7 Transactional (system) email ---------------------------------------
    email_provider: Literal["console", "resend", "postmark"] = "console"
    email_from: str = "Chase <noreply@example.com>"
    email_reply_to: str = "support@example.com"
    resend_api_key: SecretStr = SecretStr("")

    # --- 8 Collection policy defaults (Phase 4) -------------------------------
    collection_min_days_between_reminders: int = 5
    collection_due_soon_days: int = 3
    collection_promise_grace_days: int = 2
    collection_promise_default_days: int = 7
    collection_max_reminders_per_invoice: int = 5
    collection_quiet_hours_start: str = "18:00"
    collection_quiet_hours_end: str = "08:00"
    collection_default_tone: Literal["FRIENDLY", "PROFESSIONAL", "FIRM"] = "PROFESSIONAL"
    collection_no_due_date_age_days: int = 30
    collection_unknown_history_grace_days: int = 3
    collection_min_customers_for_decile: int = 10

    # --- 9 Security and limits ------------------------------------------------
    rate_limit_api_per_min: int = 300
    rate_limit_ai_per_hour: int = 60
    rate_limit_sync_per_hour: int = 6
    rate_limit_org_create_per_hour: int = 3
    rate_limit_invite_per_hour: int = 20
    invitation_ttl_hours: int = 168
    jwt_clock_skew_seconds: int = 5

    # --- 10 Feature flags -----------------------------------------------------
    feature_auto_send: bool = False
    feature_reply_ingestion: bool = False
    feature_mobile_api: bool = True
    feature_xero: bool = False
    feature_multi_org: bool = False

    # --- 11 Retention and observability ---------------------------------------
    retention_audit_log_months: int = 24
    retention_message_body_months: int = 24
    retention_webhook_event_days: int = 30
    retention_sync_job_days: int = 90
    deletion_grace_period_days: int = 30
    sentry_dsn: str = ""
    otel_exporter_otlp_endpoint: str = ""

    # -------------------------------------------------------------------------
    # Derived views
    # -------------------------------------------------------------------------

    @property
    def is_local(self) -> bool:
        return self.app_env in ("local", "test")

    @property
    def ai_free_tier_outside_development(self) -> bool:
        """A free-tier key pointed at a real deployment.

        Google states free-tier content may be used to improve its products.
        That is fine for the synthetic data local and test environments use, and
        unacceptable for a customer's real ledger -- so this combination
        disables AI for the process rather than sending the data.
        """
        return self.ai_provider == "gemini" and self.gemini_api_tier == "free" and not self.is_local

    @property
    def ai_active(self) -> bool:
        """Whether this process may call a model at all.

        Three independent reasons to say no, and each disables the *feature*.
        The application starts either way.
        """
        if not self.ai_enabled:
            return False
        if self.ai_provider == "gemini" and not self.gemini_api_key.get_secret_value():
            return False
        return not self.ai_free_tier_outside_development

    @property
    def ai_disabled_reason(self) -> str | None:
        """Why AI is off, for a startup log line and the Action Center banner."""
        if not self.ai_enabled:
            return "ai_disabled_by_configuration"
        if self.ai_provider == "gemini" and not self.gemini_api_key.get_secret_value():
            return "gemini_api_key_absent"
        if self.ai_free_tier_outside_development:
            return "free_tier_refused_outside_development"
        return None

    @property
    def cors_origin_list(self) -> list[str]:
        return _split_csv(self.cors_origins)

    @property
    def authorized_parties(self) -> list[str]:
        """The ``azp`` allowlist (API 1.2)."""
        return _split_csv(self.clerk_authorized_parties)

    @property
    def jwks_url(self) -> str:
        """Falls back to the issuer's well-known path, where Clerk always serves it."""
        if self.clerk_jwks_url:
            return self.clerk_jwks_url
        return self.clerk_issuer.rstrip("/") + "/.well-known/jwks.json"

    def encryption_key_bytes(self) -> bytes:
        """The 32-byte AES-256-GCM data key (SECURITY 4).

        Local/dev only; production wraps a data key with KMS via
        ``ENCRYPTION_KEY_ARN``. Raises rather than returning a short key, because
        a silently truncated key produces ciphertext nobody can decrypt later.
        """
        raw = self.encryption_key.get_secret_value()
        if not raw:
            raise RuntimeError("ENCRYPTION_KEY is not set")
        try:
            key = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise RuntimeError("ENCRYPTION_KEY must be valid base64") from exc
        if len(key) != 32:
            raise RuntimeError(f"ENCRYPTION_KEY must decode to 32 bytes, got {len(key)}")
        return key

    # -------------------------------------------------------------------------
    # Boot-time validation
    # -------------------------------------------------------------------------

    @field_validator("feature_auto_send")
    @classmethod
    def _auto_send_is_off_in_v1(cls, value: bool) -> bool:
        """Invariant I3, defended in a second place.

        The database also carries ``CHECK (approval_mode = 'MANUAL')``. Two
        independent mechanisms, because "nothing reaches a customer without a
        human" is the promise the product is sold on (ENVIRONMENT.md 12).
        """
        if value:
            raise ValueError(
                "FEATURE_AUTO_SEND must be false in V1; auto-send is additionally "
                "blocked by a CHECK constraint on organizations.approval_mode"
            )
        return value

    @model_validator(mode="after")
    def _validate_for_environment(self) -> Settings:
        if self.is_local:
            return self

        missing: list[str] = []

        # The check most often omitted. Without azp, a session token minted for
        # ANY other application on the same Clerk instance verifies successfully
        # (API 1.2). Defaulting to permissive is not an option.
        if not self.authorized_parties:
            missing.append("CLERK_AUTHORIZED_PARTIES (empty means: accept tokens from any app)")
        if not self.clerk_issuer:
            missing.append("CLERK_ISSUER")
        elif not self.clerk_issuer.startswith("https://"):
            missing.append(f"CLERK_ISSUER must be https, got {self.clerk_issuer!r}")
        if not self.clerk_webhook_secret.get_secret_value():
            missing.append("CLERK_WEBHOOK_SECRET")
        if not self.clerk_secret_key.get_secret_value():
            missing.append("CLERK_SECRET_KEY")
        if not self.app_secret.get_secret_value():
            missing.append("APP_SECRET")
        if not (self.encryption_key.get_secret_value() or self.encryption_key_arn):
            missing.append("ENCRYPTION_KEY or ENCRYPTION_KEY_ARN")
        if not self.cors_origin_list:
            missing.append("CORS_ORIGINS")

        if missing:
            raise ValueError(f"APP_ENV={self.app_env} requires: " + "; ".join(missing))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton.

    Cached because the model validates on construction and that work should
    happen once, at boot. Tests clear it via ``get_settings.cache_clear()``.
    """
    return Settings()
