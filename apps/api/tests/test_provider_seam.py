"""The provider seam: canonical models, the registry, and the import rule.

ARCHITECTURE §11 says QuickBooks-shaped data must not reach the domain layer.
That claim is only worth anything if something checks it, and only worth
anything *continuously* if the check has been watched to fail.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from chase.config import get_settings
from chase.models.enums import AccountingProviderName
from chase.providers.accounting.base import (
    AccountingProvider,
    ConnCtx,
    ProviderTokens,
    SyncCursor,
)
from chase.providers.accounting.registry import get_accounting_provider

API_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = API_ROOT.parents[1]
LINTER = REPO_ROOT / "tools" / "lint_provider_imports.py"
FIXTURES = REPO_ROOT / "tools" / "fixtures"


def run_linter(*targets: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LINTER), *(str(t) for t in targets)],
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# The import rule
# ---------------------------------------------------------------------------


def test_no_domain_code_imports_the_quickbooks_adapter() -> None:
    """**Exit criterion.** The seam is real, not aspirational."""
    result = run_linter(API_ROOT / "src" / "chase")
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_rule_fails_on_the_deliberate_fixture() -> None:
    """**Exit criterion.** A rule nobody has watched fail is a rule nobody trusts.

    Its failure mode is silent in the direction that matters: it passes.
    """
    fixture = FIXTURES / "services" / "leaky_provider_import.py"
    assert fixture.exists(), "the deliberately-violating fixture must exist"

    result = run_linter(FIXTURES)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "domain code imports provider package" in result.stdout + result.stderr


def test_the_registry_itself_is_exempt_and_the_exemption_carries_a_reason() -> None:
    """Something has to know a concrete adapter's name; confine it to one file.

    The exemption list is asserted to be *small* and *reasoned*: an allowlist
    nobody has to justify entries on stops being a control and becomes a
    formality.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("lint_provider_imports", LINTER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["lint_provider_imports"] = module
    spec.loader.exec_module(module)

    allowed = module.ALLOWED_PATHS
    assert "providers/accounting/registry.py" in allowed
    assert allowed["providers/accounting/registry.py"].strip(), "an exemption needs a reason"
    assert len(allowed) == 1, "every new exemption is a hole; add one only deliberately"


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_registry_resolves_quickbooks_and_it_satisfies_the_protocol() -> None:
    provider = get_accounting_provider(AccountingProviderName.QUICKBOOKS)
    assert isinstance(provider, AccountingProvider)
    assert provider.name is AccountingProviderName.QUICKBOOKS


def test_xero_is_a_seam_not_an_implementation() -> None:
    """The enum value exists so a second adapter needs no ALTER TYPE migration.

    Raising rather than silently degrading: a row claiming XERO is a data bug.
    """
    with pytest.raises(NotImplementedError, match="seam"):
        get_accounting_provider(AccountingProviderName.XERO)


# ---------------------------------------------------------------------------
# Canonical models
# ---------------------------------------------------------------------------


def test_provider_tokens_never_render_their_secrets() -> None:
    """An accidental log call or an f-string in an exception must not leak."""
    tokens = ProviderTokens(
        access_token="access-abcdefghijklmnop",
        refresh_token="refresh-abcdefghijklmnop",  # scan-secrets: allow -- fixture, not a token
        access_token_expires_at=datetime.now(UTC),
    )
    for rendered in (repr(tokens), str(tokens), f"{tokens}"):
        assert "abcdefghijklmnop" not in rendered
        assert "access-" not in rendered
        assert "refresh-" not in rendered


def test_conn_ctx_never_renders_its_access_token() -> None:
    ctx = ConnCtx(
        organization_id="org-1",
        connection_id="conn-1",
        external_company_id="9130347",
        access_token="token-abcdefghijklmnop",
    )
    assert "abcdefghijklmnop" not in repr(ctx)


def test_sync_cursor_round_trips_through_jsonb() -> None:
    """It is persisted to `sync_jobs.cursor` and read back after a crash.

    A lossy round trip means a resumed sync restarts from the wrong offset --
    silently skipping or duplicating a page.
    """
    cursor = SyncCursor(
        position=1001,
        changed_since=datetime(2026, 7, 1, 12, 30, tzinfo=UTC),
        extra={"entity": "Invoice"},
    )
    assert SyncCursor.from_json(cursor.to_json()) == cursor


def test_an_absent_cursor_starts_at_the_beginning() -> None:
    assert SyncCursor.from_json(None) == SyncCursor()
    assert SyncCursor.from_json({}).position == 1


def test_authorization_url_sends_pkce_but_does_not_depend_on_it() -> None:
    """QB1: Intuit does not advertise PKCE. We send it; we do not rely on it.

    The controls that actually matter are the Redis-bound single-use `state`
    (tested in the OAuth suite) and client authentication.
    """
    provider = get_accounting_provider(AccountingProviderName.QUICKBOOKS)
    url = provider.authorization_url("state-value", "challenge-value")

    assert url.startswith("https://appcenter.intuit.com/connect/oauth2?")
    assert "state=state-value" in url
    assert "code_challenge=challenge-value" in url
    assert "code_challenge_method=S256" in url
    assert "com.intuit.quickbooks.accounting" in url


def test_authorization_url_omits_pkce_when_no_challenge_is_supplied() -> None:
    provider = get_accounting_provider(AccountingProviderName.QUICKBOOKS)
    url = provider.authorization_url("state-value", "")
    assert "code_challenge" not in url


def test_the_pinned_minor_version_is_sent_and_is_at_least_75() -> None:
    """Below 75 is ignored by Intuit; omitting it falls back to the 2014 schema."""
    assert get_settings().quickbooks_minor_version >= 75


# ---------------------------------------------------------------------------
# The AI half of the same rule (Phase 4)
# ---------------------------------------------------------------------------


def test_no_domain_code_imports_the_gemini_adapter() -> None:
    """**Exit criterion.** Migrating to OpenAI must stay a configuration change.

    Covered by the same linter run as the QuickBooks rule; asserted separately
    because it is a separate promise, made to a different future change.
    """
    result = run_linter(API_ROOT / "src" / "chase")
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_ai_rule_fails_on_its_own_deliberate_fixture() -> None:
    """A worker naming ``GeminiProvider`` directly must fail the build.

    ``workers/`` is the likeliest place for the leak, because it is the one
    package that actually wants a model.
    """
    fixture = FIXTURES / "workers" / "leaky_ai_import.py"
    assert fixture.exists(), "the deliberately-violating AI fixture must exist"

    result = run_linter(fixture)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "chase.providers.ai.gemini" in result.stdout + result.stderr


def test_the_fake_provider_satisfies_the_protocol() -> None:
    """CI's provider is a real implementation, not a mock (plan D5)."""
    from chase.providers.ai.base import AIProvider
    from chase.providers.ai.fake import FakeAIProvider

    assert isinstance(FakeAIProvider(), AIProvider)


def test_the_registry_returns_nothing_when_ai_is_disabled() -> None:
    """AI off is a configuration, not an incident -- so no exception."""
    from chase.config import Settings
    from chase.providers.ai.registry import get_ai_provider

    settings = Settings(ai_enabled=False)
    assert get_ai_provider(settings) is None
    assert settings.ai_disabled_reason == "ai_disabled_by_configuration"


def test_the_registry_declines_a_free_tier_key_outside_development() -> None:
    """Google may use free-tier content to improve its products.

    Acceptable for the synthetic data local and test use; not acceptable for a
    customer's real ledger. The feature switches off; the application does not.
    """
    from chase.config import Settings
    from chase.providers.ai.registry import get_ai_provider

    settings = Settings(
        app_env="staging",
        ai_enabled=True,
        ai_provider="gemini",
        gemini_api_tier="free",
        gemini_api_key="not-a-real-key",
        clerk_issuer="https://example.clerk.accounts.dev",
        clerk_authorized_parties="https://app.example.com",
        clerk_webhook_secret="whsec_test",
        clerk_secret_key="sk_test",
        app_secret="x" * 32,
        encryption_key="A" * 44,
        cors_origins="https://app.example.com",
    )
    assert settings.ai_disabled_reason == "free_tier_refused_outside_development"
    assert get_ai_provider(settings) is None
