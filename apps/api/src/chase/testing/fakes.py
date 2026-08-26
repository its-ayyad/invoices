"""Provider fakes.

Services depend on a provider *protocol*, never a concrete class, and tests
inject from here (ARCHITECTURE 6). Fakes live in the shipped package rather than
in ``tests/`` on purpose: they are part of the seam's contract, and a fake that
drifts from its protocol should fail type-checking in the same run as the
implementation it stands in for.

Phase 1 has exactly one provider seam -- system email. The accounting, email, and
LLM fakes arrive with the phases that introduce those protocols.
"""

from __future__ import annotations

from chase.providers.system_email.base import SystemEmail


class FakeSystemEmailProvider:
    """Records what it was asked to send. Optionally fails.

    ``sent`` is the assertion surface: tests check *what* would have gone out
    rather than that a method was called, which is the difference between
    catching a wrong recipient and catching nothing.
    """

    name = "fake"

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.sent: list[SystemEmail] = []
        self._fail_with = fail_with

    async def send(self, message: SystemEmail) -> None:
        if self._fail_with is not None:
            # Raise BEFORE recording: a provider that failed did not send, and a
            # fake that recorded it anyway would let a broken retry path pass.
            raise self._fail_with
        self.sent.append(message)

    @property
    def last(self) -> SystemEmail:
        if not self.sent:
            raise AssertionError("no email was sent")
        return self.sent[-1]

    def recipients(self) -> list[str]:
        return [message.to for message in self.sent]
