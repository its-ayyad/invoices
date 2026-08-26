"""Resend transport for system email.

Raises on any non-2xx so the calling Celery task's retry/backoff can do its job.
The response body is logged only on failure, and only truncated -- a provider
error payload can echo the message it was given, and echoing that into a log at
full length is how a body ends up somewhere it was not meant to be.
"""

from __future__ import annotations

import httpx

from chase.core.errors import ProviderUnavailableError
from chase.core.logging import get_logger
from chase.providers.system_email.base import SystemEmail

log = get_logger(__name__)

API_URL = "https://api.resend.com/emails"
TIMEOUT_SECONDS = 10.0


class ResendEmailProvider:
    name = "resend"

    def __init__(self, *, api_key: str, sender: str, reply_to: str | None = None) -> None:
        self._api_key = api_key
        self._sender = sender
        self._reply_to = reply_to

    async def send(self, message: SystemEmail) -> None:
        payload: dict[str, object] = {
            "from": self._sender,
            "to": [message.to],
            "subject": message.subject,
            "text": message.text_body,
        }
        if message.html_body is not None:
            payload["html"] = message.html_body
        if self._reply_to is not None:
            payload["reply_to"] = self._reply_to

        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            try:
                response = await client.post(
                    API_URL,
                    json=payload,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                )
            except httpx.HTTPError as exc:
                log.error("system_email.resend_transport_error", to=message.to, error=str(exc))
                raise ProviderUnavailableError("Could not send that email.") from exc

        if response.status_code >= 400:
            log.error(
                "system_email.resend_rejected",
                to=message.to,
                status=response.status_code,
                detail=response.text[:500],
            )
            raise ProviderUnavailableError("Could not send that email.")
