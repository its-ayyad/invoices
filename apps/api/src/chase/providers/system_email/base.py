"""The **system email** seam -- and the one it must never be confused with.

Chase has two email systems that share no code path beyond a template renderer
(ARCHITECTURE 3.1). Getting them mixed up is expensive to unwind, so the
distinction is restated where the code lives:

|              | System email (this package)  | Customer email (Phase 5)        |
| ------------ | ---------------------------- | ------------------------------- |
| Examples     | Invitations, "4 to approve"  | Invoice reminders               |
| Sender       | ``noreply@`` on our domain   | The **user's own Gmail account**|
| Transport    | Resend / Postmark            | ``GmailEmailProvider`` (OAuth)  |
| Approval     | Not required                 | **Required, always, in V1**     |
| On failure   | Retry, log                   | Surface it; never silently retry|

Phase 1 uses only the left column, and only for invitations. Nothing in this
package may ever be reached by a collection reminder: an email to a customer's
customer that skipped the approval workflow would break invariant I3.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class SystemEmail:
    to: str
    subject: str
    text_body: str
    html_body: str | None = None


@runtime_checkable
class SystemEmailProvider(Protocol):
    """Services depend on this protocol, never on a concrete transport."""

    name: str

    async def send(self, message: SystemEmail) -> None:
        """Deliver, or raise.

        Raising matters: the caller is a Celery task with retry/backoff, and a
        provider that swallowed a failure would turn "the invitation never
        arrived" into an unobservable event.
        """
        ...
