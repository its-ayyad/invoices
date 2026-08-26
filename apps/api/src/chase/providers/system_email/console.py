"""The local-development sink: log it, don't send it.

Default for ``EMAIL_PROVIDER`` so a clean clone works with no third-party
account, and so the invitation flow is exercisable end to end offline.

The body is logged in full, deliberately: a system email contains no customer
data, and an invitation link that could not be read here would make the flow
untestable locally. Customer email -- whose bodies are *never* logged -- goes
through a different provider entirely (ARCHITECTURE 9).
"""

from __future__ import annotations

from chase.core.logging import get_logger
from chase.providers.system_email.base import SystemEmail

log = get_logger(__name__)


class ConsoleEmailProvider:
    name = "console"

    async def send(self, message: SystemEmail) -> None:
        log.info(
            "system_email.console",
            to=message.to,
            subject=message.subject,
            body=message.text_body,
        )
