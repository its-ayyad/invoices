"""System-email provider registry, selected by ``EMAIL_PROVIDER``."""

from __future__ import annotations

from chase.config import Settings, get_settings
from chase.providers.system_email.base import SystemEmail, SystemEmailProvider
from chase.providers.system_email.console import ConsoleEmailProvider
from chase.providers.system_email.resend import ResendEmailProvider


def get_system_email_provider(settings: Settings | None = None) -> SystemEmailProvider:
    """Resolve the configured transport.

    ``postmark`` is a declared option in ENVIRONMENT.md 7 but has no
    implementation yet. It raises here rather than silently degrading to the
    console sink -- a production deployment that thought it was sending mail and
    was in fact only logging it is a failure that stays invisible for weeks.
    """
    settings = settings or get_settings()

    match settings.email_provider:
        case "console":
            return ConsoleEmailProvider()
        case "resend":
            return ResendEmailProvider(
                api_key=settings.resend_api_key.get_secret_value(),
                sender=settings.email_from,
                reply_to=settings.email_reply_to or None,
            )
        case "postmark":
            raise NotImplementedError(
                "EMAIL_PROVIDER=postmark is declared in the configuration catalogue "
                "but has no implementation; use 'console' or 'resend'."
            )


__all__ = [
    "ConsoleEmailProvider",
    "ResendEmailProvider",
    "SystemEmail",
    "SystemEmailProvider",
    "get_system_email_provider",
]
