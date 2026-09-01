"""``MessageGenerator`` -- a draft the user can read, and a guarantee about it.

The generation itself is the least interesting part of this module. What matters
is the contract around it:

**No AI-generated text is ever displayed without its ``guard_outcome``.** A user
approving a deterministic template while believing it was tailored to their
customer is a small deception, and the outcome enum is what prevents it.

**One regeneration, then a template.** When ``ContentGuard`` fails a draft, the
model gets exactly one more attempt, told what it broke. If the second attempt
also fails, the user gets a deterministic per-tone template built from the
authoritative facts -- so there is always a sendable draft, and it is never a
fabrication. Retrying indefinitely would burn budget chasing a model that has
already demonstrated it will not comply.

**The template is not a degraded experience by accident.** It is what the
product should have said anyway: the invoice number, the balance, and a polite
request, with no claim that is not in the facts.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pydantic

from chase.core.logging import get_logger
from chase.models.enums import GuardOutcome
from chase.policy.facts import CollectionFacts
from chase.providers.ai.base import (
    AIProvider,
    AIProviderError,
    AIRequest,
    AIResponse,
    GeneratedEmail,
)
from chase.services.ai.guard import ContentGuard

log = get_logger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"


@dataclass(slots=True)
class DraftResult:
    """The draft, where it came from, and what it cost."""

    subject: str
    body: str
    outcome: GuardOutcome
    violations: list[str]
    responses: list[AIResponse]

    @property
    def is_template(self) -> bool:
        return self.outcome is GuardOutcome.TEMPLATE_FALLBACK


class MessageGenerator:
    """Generates, checks, retries once, then falls back deterministically."""

    def __init__(
        self,
        provider: AIProvider | None,
        *,
        guard: ContentGuard,
        prompt_version: str,
        max_tokens: int,
    ) -> None:
        self._provider = provider
        self._guard = guard
        #: The MESSAGE prompt's version, which moves independently of the
        #: recommendation prompt's. Sharing one setting silently redirected this
        #: to a `message.v2.md` that never existed.
        self._prompt_version = prompt_version
        self._max_tokens = max_tokens

    async def draft(self, facts: CollectionFacts, *, action: str, tone: str) -> DraftResult:
        responses: list[AIResponse] = []

        if self._provider is None:
            # No model available. The template is the whole answer, and the
            # outcome says so rather than presenting it as generated.
            subject, body = render_template(facts, tone)
            return DraftResult(subject, body, GuardOutcome.TEMPLATE_FALLBACK, [], responses)

        system_prompt = load_prompt("message", self._prompt_version)
        slots = facts.for_message(action, tone)
        organization_id = facts.organization_id
        first_violations: list[str] = []

        for attempt in (1, 2):
            request = AIRequest(
                organization_id=organization_id,
                prompt_version=self._prompt_version,
                system_prompt=_with_feedback(system_prompt, first_violations),
                facts=slots,
                allowed_actions=[action],
                max_tokens=self._max_tokens,
            )
            try:
                response = await self._provider.draft_message(request)
            except AIProviderError as exc:
                log.warning("ai.draft_failed", error_type=type(exc).__name__, attempt=attempt)
                break
            responses.append(response)

            email = _parse(response.raw_text)
            if email is None:
                first_violations = ["malformed_draft_json"]
                continue

            result = self._guard.check(email.subject, email.body, facts)
            if result.passed:
                return DraftResult(
                    email.subject,
                    email.body,
                    GuardOutcome.PASSED if attempt == 1 else GuardOutcome.REGENERATED,
                    [],
                    responses,
                )

            log.warning(
                "ai.draft_guard_failed",
                attempt=attempt,
                violations=result.violations,
                invoice_id=str(facts.invoice_id),
            )
            if attempt == 1:
                first_violations = result.violations

        subject, body = render_template(facts, tone)
        return DraftResult(
            subject, body, GuardOutcome.TEMPLATE_FALLBACK, first_violations, responses
        )


# ---------------------------------------------------------------------------
# The deterministic template -- what the product says when the model does not
# ---------------------------------------------------------------------------


def render_template(facts: CollectionFacts, tone: str) -> tuple[str, str]:
    """A correct, sendable message built only from authoritative facts.

    Every figure comes from ``CollectionFacts``, so this passes ``ContentGuard``
    by construction. Lateness is mentioned only when a due date exists -- the
    same rule P5a enforces on the action, applied to the words.
    """
    slots = facts.for_message("", tone)
    number = slots.get("invoice_number")
    reference = f"invoice {number}" if number else "your recent invoice"
    subject = f"Invoice {number}" if number else "Outstanding invoice"

    opening = {
        "FRIENDLY": f"Hello {facts.customer_name},\n\nJust a quick note about {reference}.",
        "PROFESSIONAL": f"Hello {facts.customer_name},\n\nThis is a note regarding {reference}.",
        "FIRM": f"Hello {facts.customer_name},\n\nThis is a follow-up regarding {reference}.",
    }.get(tone, f"Hello {facts.customer_name},\n\nThis is a note regarding {reference}.")

    balance = slots["balance"]
    if "days_overdue" in slots:
        standing = f"{balance} remains outstanding, {slots['days_overdue']} days past the due date."
    elif "due_date" in slots:
        standing = f"{balance} remains outstanding, due on {slots['due_date']}."
    else:
        # No due date on record: say what is owed and nothing about lateness.
        standing = f"{balance} remains outstanding."

    closing = {
        "FRIENDLY": "If it has already been sent, please disregard this note.",
        "PROFESSIONAL": "If payment has already been sent, please disregard this note.",
        "FIRM": "Please arrange payment at your earliest convenience.",
    }.get(tone, "If payment has already been sent, please disregard this note.")

    link = f"\n\nYou can pay here: {facts.payment_link}" if facts.payment_link else ""
    body = f"{opening}\n\n{standing}\n\n{closing}{link}\n\n{facts.business_name}"
    return subject, body


# ---------------------------------------------------------------------------
# Prompt loading
# ---------------------------------------------------------------------------


def load_prompt(name: str, version: str) -> str:
    """Versioned on disk, so a stored ``prompt_version`` is reproducible.

    A recommendation records the version that produced it; without the file
    still existing under that name, the record would name a prompt nobody can
    read back.
    """
    path = PROMPTS_DIR / f"{name}.{version}.md"
    if not path.exists():
        raise FileNotFoundError(f"prompt {name}.{version}.md not found in {PROMPTS_DIR}")
    return path.read_text(encoding="utf-8")


def _with_feedback(system_prompt: str, violations: list[str]) -> str:
    """Tell the model precisely what it broke, on the one retry it gets.

    Naming the violated check is what makes the retry worth a token: an
    unqualified "try again" is a coin flip, while "you asserted an amount that
    was not supplied" is a correctable instruction.
    """
    if not violations:
        return system_prompt
    listed = "\n".join(f"- {violation}" for violation in violations[:10])
    return (
        f"{system_prompt}\n\n"
        "# Your previous attempt was rejected\n\n"
        "An automatic check rejected your last draft for these violations:\n\n"
        f"{listed}\n\n"
        "Write a new draft that does not repeat them. Use only the supplied facts."
    )


def _parse(raw_text: str) -> GeneratedEmail | None:
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        return GeneratedEmail.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValueError, pydantic.ValidationError):
        return None
