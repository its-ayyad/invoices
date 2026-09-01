"""A DELIBERATELY BROKEN worker, used to prove the AI half of the rule fails.

Not imported by the application. ``tests/test_provider_seam.py`` points the
linter at it and asserts a non-zero exit.

Two things are being proven here that the QuickBooks fixture cannot prove:

* ``chase.providers.ai.gemini`` is genuinely in the forbidden set, and
* ``workers/`` is genuinely a guarded package -- the background generation task
  is the most likely place for a concrete adapter to leak in, because it is the
  one that actually wants a model.

If this file ever passes the linter, the claim that migrating to OpenAI is a
configuration change has quietly stopped being true.
"""

from __future__ import annotations

# VIOLATION: a worker naming the concrete adapter instead of resolving one
# through `providers.ai.registry`.
from chase.providers.ai.gemini.client import GeminiProvider


def build_provider(api_key: str) -> GeminiProvider:
    # ...and now Gemini is welded to the worker, which ARCHITECTURE 11 forbids.
    return GeminiProvider(api_key=api_key, model="gemini-3.5-flash-lite", timeout_seconds=20)
