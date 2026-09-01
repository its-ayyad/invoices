"""``MeteredAIProvider`` -- the only place a provider call is counted.

An ``AIProvider`` that wraps another and records every call through it. It is a
provider itself, so domain code cannot tell the difference and cannot opt out:
the registry hands out a metered provider, and the unmetered adapter underneath
is never returned to a caller.

That is the point. Explicit ``budget.record(...)`` calls scattered at each call
site are a convention, and a convention is one forgotten line away from a
provider call nobody paid for. Here, making the call *is* recording it.

**Failures are recorded too.** A timeout or a 429 still reached the provider and
still consumed quota there, so a ledger that counted only successes would
under-report exactly during the incident a ceiling exists to bound. Token counts
are zero when the provider returned no usage metadata, which is honest -- the
call is on the record with the usage it actually reported.

**Recorded once.** One row per call, written here and nowhere else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from chase.core.logging import get_logger
from chase.providers.ai.base import AIProvider, AIProviderError, AIRequest, AIResponse

if TYPE_CHECKING:
    from chase.services.ai.usage import UsageMeter

log = get_logger(__name__)

RECOMMENDATION = "recommendation"
MESSAGE = "message"


class MeteredAIProvider:
    """Delegates to ``inner``; records what the call cost, durably."""

    #: Reports the wrapped adapter's name, so a usage row and a persisted
    #: recommendation both say "gemini" rather than "metered".
    name: ClassVar[str] = "metered"

    def __init__(self, inner: AIProvider, meter: UsageMeter) -> None:
        self._inner = inner
        self._meter = meter

    @property
    def inner_name(self) -> str:
        return self._inner.name

    async def recommend(self, request: AIRequest) -> AIResponse:
        return await self._call(RECOMMENDATION, request)

    async def draft_message(self, request: AIRequest) -> AIResponse:
        return await self._call(MESSAGE, request)

    # -- internals ----------------------------------------------------------

    async def _call(self, operation: str, request: AIRequest) -> AIResponse:
        method = self._inner.recommend if operation == RECOMMENDATION else self._inner.draft_message
        try:
            response = await method(request)
        except AIProviderError as exc:
            # The call reached the provider and consumed quota there. Record it
            # before re-raising, so the ledger reflects the attempt even though
            # the caller is about to fall back.
            self._meter.record(
                request.organization_id,
                operation=operation,
                provider=self._inner.name,
                model="",
                prompt_version=request.prompt_version,
                response=None,
                succeeded=False,
                error_type=type(exc).__name__,
            )
            raise

        self._meter.record(
            request.organization_id,
            operation=operation,
            provider=self._inner.name,
            model=response.model,
            prompt_version=request.prompt_version,
            response=response,
            succeeded=True,
        )
        return response
