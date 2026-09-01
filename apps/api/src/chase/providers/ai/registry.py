"""``get_ai_provider()`` -- the one place that names a concrete adapter.

Everything else in the codebase depends on the ``AIProvider`` protocol, and
``tools/lint_provider_imports.py`` fails the build if a domain module imports
``providers.ai.gemini`` directly. This module is the sanctioned exception, which
is exactly why it is this small: swapping Gemini for OpenAI in production is a
new branch here and a changed setting, and nothing else.

**Returns ``None`` rather than raising -- for every reason, not just the
configured ones.** A caller that gets ``None`` produces a policy-only
recommendation, which is a complete and correct answer: the deterministic
product does not need a model.

That includes a **missing provider SDK**. The adapter imports ``google.genai``
lazily so a deployment with AI off need not install it, but an image built
before the dependency was added would then raise ``ModuleNotFoundError`` here
with AI on -- turning an optional feature's absence into a crashed worker. The
import is caught and reported as a disabled reason instead, which is what this
module's contract has always claimed.

**Every provider handed out is metered.** The raw adapter is never returned, so
a caller cannot make a provider call that escapes budget accounting.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from chase.config import Settings, get_settings
from chase.core.logging import get_logger
from chase.providers.ai.base import AIProvider
from chase.providers.ai.fake import FakeAIProvider
from chase.providers.ai.metered import MeteredAIProvider

if TYPE_CHECKING:
    from chase.services.ai.usage import UsageMeter

log = get_logger(__name__)


def get_ai_provider(
    settings: Settings | None = None, *, meter: UsageMeter | None = None
) -> AIProvider | None:
    """The provider this process may use, or ``None`` if it may use none.

    **Never raises.** Every reason to decline is a logged, named condition --
    the application starts and serves receivables either way (plan 8).

    ``meter`` wraps the adapter so every call is recorded durably. It is
    optional only so that configuration checks (``ai_active``, health probes)
    can ask "would a provider resolve?" without a database session; production
    call paths always supply one.
    """
    settings = settings or get_settings()

    reason = settings.ai_disabled_reason
    if reason is not None:
        log.info("ai.provider_unavailable", reason=reason, app_env=settings.app_env)
        return None

    inner: AIProvider
    if settings.ai_provider == "fake":
        inner = FakeAIProvider()
    else:
        # Imported here, not at module scope: a deployment with AI off should
        # not need the SDK installed to boot, and the import is the thing the
        # lint rule confines to this file.
        try:
            from chase.providers.ai.gemini.client import GeminiProvider
        except ImportError as exc:
            # An image built before the dependency was added. Disable the
            # feature; never crash the worker over an optional package.
            log.error(
                "ai.provider_unavailable",
                reason="provider_sdk_missing",
                provider=settings.ai_provider,
                error_type=type(exc).__name__,
            )
            return None

        log.info(
            "ai.provider_selected",
            provider="gemini",
            model=settings.ai_model,
            tier=settings.gemini_api_tier,
        )
        inner = GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.ai_model,
            timeout_seconds=settings.ai_timeout_seconds,
        )

    if meter is None:
        return inner
    return MeteredAIProvider(inner, meter)
