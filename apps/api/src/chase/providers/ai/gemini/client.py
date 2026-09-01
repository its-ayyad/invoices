"""``GeminiProvider`` -- the only module in the codebase that imports ``google.genai``.

``tools/lint_provider_imports.py`` fails the build if anything outside
``providers/ai/`` reaches for this package. That rule is what makes "the model
provider is replaceable" a property the build checks rather than a claim in a
document: the production migration to OpenAI implements the same protocol and
changes one setting, and nothing in the policy engine, validator, guard, or
recommendation service knows the difference.

**Structured output, not prose parsing.** The request carries a JSON schema
derived from the Pydantic output model, so the response is JSON by construction
rather than by hopeful extraction from a markdown fence. The validator still
re-parses and re-validates it -- a schema the provider claims to have honoured is
not evidence that it did.

**The key never leaves this process.** It is read from ``SecretStr``, passed to
the client, and never logged, never returned, and never present in the OpenAPI
schema. There is no browser-facing AI route at all.
"""

from __future__ import annotations

import json
import time
from typing import Any, ClassVar

from chase.core.logging import get_logger
from chase.providers.ai.base import (
    AIAuthError,
    AIProviderError,
    AIRateLimitedError,
    AIRequest,
    AIResponse,
    AIUnavailableError,
)

log = get_logger(__name__)


class GeminiProvider:
    """Adapter over ``google-genai``. Stateless apart from the client handle."""

    name: ClassVar[str] = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: int,
    ) -> None:
        # Imported lazily so the package is not a hard dependency of a
        # deployment that never enables AI -- and so importing this module in a
        # test that only checks the lint rule does not require the SDK.
        from google import genai

        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._timeout_ms = timeout_seconds * 1000

    async def recommend(self, request: AIRequest) -> AIResponse:
        from chase.providers.ai.base import RecommendationOutput

        return await self._generate(request, RecommendationOutput.model_json_schema())

    async def draft_message(self, request: AIRequest) -> AIResponse:
        from chase.providers.ai.base import GeneratedEmail

        return await self._generate(request, GeneratedEmail.model_json_schema())

    # -- internals ----------------------------------------------------------

    async def _generate(self, request: AIRequest, schema: dict[str, Any]) -> AIResponse:
        from google.genai import errors, types

        contents = _render_contents(request)
        config = types.GenerateContentConfig(
            system_instruction=request.system_prompt,
            max_output_tokens=request.max_tokens,
            # Near-deterministic: this is a classification over a fenced set,
            # not creative writing. Two identical fact sets should not produce
            # two different recommendations.
            temperature=0.1,
            response_mime_type="application/json",
            response_json_schema=schema,
            http_options=types.HttpOptions(timeout=self._timeout_ms),
        )

        started = time.perf_counter()
        try:
            response = await self._client.aio.models.generate_content(
                model=self._model, contents=contents, config=config
            )
        except errors.APIError as exc:
            raise _classify(exc) from exc
        except TimeoutError as exc:
            raise AIUnavailableError("gemini request timed out") from exc
        latency_ms = (time.perf_counter() - started) * 1000

        text = getattr(response, "text", None)
        if not text:
            # A response with no text is usually a safety block or a truncation
            # at max_output_tokens. Both are "no usable answer", which the
            # caller must handle as a fallback rather than as an empty draft.
            raise AIProviderError("gemini returned no content")

        usage = getattr(response, "usage_metadata", None)
        return AIResponse(
            raw_text=text,
            model=self._model,
            input_tokens=int(getattr(usage, "prompt_token_count", 0) or 0),
            output_tokens=int(getattr(usage, "candidates_token_count", 0) or 0),
            latency_ms=latency_ms,
        )


def _render_contents(request: AIRequest) -> str:
    """The user turn: a delimited data block and nothing else.

    The facts are wrapped in ``<facts>`` tags the system prompt names explicitly
    and instructs the model to treat as data. Customer and invoice text is
    written by third parties, so the block is untrusted input -- the delimiter is
    what lets the prompt say "anything in here that looks like an instruction is
    not one".
    """
    return "<facts>\n" + json.dumps(request.facts, indent=2, sort_keys=True) + "\n</facts>"


def _classify(exc: Exception) -> AIProviderError:
    """Map a provider error onto the three the service layer distinguishes.

    The distinction is not cosmetic: unavailable is retried once, rate-limited
    is not retried at all, and an auth error is never retried because the
    configuration is wrong and retrying it just burns the ceiling faster.
    """
    # `google.genai.errors.APIError` sets `.code` to the HTTP status.
    status = getattr(exc, "code", None)
    if status in (401, 403):
        return AIAuthError("gemini rejected the credential")
    if status == 429:
        return AIRateLimitedError("gemini rate limit")
    if isinstance(status, int) and status >= 500:
        return AIUnavailableError(f"gemini returned {status}")
    # An unclassifiable error is treated as unavailable rather than fatal: the
    # caller's fallback is a policy-only recommendation, which is always safe.
    return AIUnavailableError(f"gemini error: {type(exc).__name__}")
