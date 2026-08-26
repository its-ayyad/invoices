"""Structured JSON logging with request-scoped context (ARCHITECTURE 9).

Every line carries ``request_id``, and — once the auth dependencies have run —
``organization_id`` and ``user_id``. In workers the same context carries
``job_id``, ``task_name``, and ``attempt``, which is what lets a webhook be
traced end to end across the HTTP hop and the Celery hop.

**Never logged**, anywhere: provider access/refresh tokens, Clerk session
tokens, full email bodies, full LLM prompts, and invitation plaintext tokens.
``redact_processor`` below is a backstop for the last of those, not a licence to
pass secrets into log calls.
"""

from __future__ import annotations

import logging
import sys
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from chase.config import Settings

# Request-scoped. ContextVar rather than a middleware attribute so that a log
# call deep in a service picks it up without threading a logger through every
# signature.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
organization_id_var: ContextVar[str | None] = ContextVar("organization_id", default=None)
user_id_var: ContextVar[str | None] = ContextVar("user_id", default=None)

_SENSITIVE_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "password",
        "secret",
        "api_key",
        "client_secret",
        "encryption_key",
        "app_secret",
        "invitation_token",
        "plaintext_token",
        "jwt",
        "body_text",
        "body_html",
        "prompt",
    }
)

REDACTED = "[redacted]"


def bind_request_context(
    *,
    request_id: str | None = None,
    organization_id: str | None = None,
    user_id: str | None = None,
) -> None:
    """Attach identifiers to every subsequent log line on this task/request."""
    if request_id is not None:
        request_id_var.set(request_id)
    if organization_id is not None:
        organization_id_var.set(organization_id)
    if user_id is not None:
        user_id_var.set(user_id)


def clear_request_context() -> None:
    request_id_var.set(None)
    organization_id_var.set(None)
    user_id_var.set(None)


def _context_processor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    for key, var in (
        ("request_id", request_id_var),
        ("organization_id", organization_id_var),
        ("user_id", user_id_var),
    ):
        value = var.get()
        if value is not None and key not in event_dict:
            event_dict[key] = value
    return event_dict


def _redact_processor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Last line of defence against a secret reaching a log sink.

    Matches on the key name, not the value, so it cannot be defeated by an
    unusual token format. It only catches top-level keys — the correct fix for a
    nested secret is to not pass it, and the log-capture test in
    ``tests/test_invitations.py`` asserts that for the invitation token
    specifically (a Phase 1 exit criterion).
    """
    for key in list(event_dict):
        if key.lower() in _SENSITIVE_KEYS:
            event_dict[key] = REDACTED
    return event_dict


def configure_logging(settings: Settings) -> None:
    """Idempotent; safe to call from both the app factory and worker startup."""
    level = getattr(logging, settings.log_level.upper(), logging.INFO)

    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        _context_processor,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_processor,
    ]

    renderer: Any = (
        structlog.processors.JSONRenderer()
        if settings.log_format == "json"
        else structlog.dev.ConsoleRenderer(colors=False)
    )

    structlog.configure(
        processors=[*shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        # A stdlib LoggerFactory, not PrintLoggerFactory. `add_logger_name` reads
        # `logger.name`, which only a stdlib logger has -- pairing it with a
        # PrintLogger raises AttributeError from inside the logging call itself,
        # which is a spectacularly unhelpful failure mode. Routing through stdlib
        # also means uvicorn's and SQLAlchemy's records share this pipeline
        # instead of producing a second, differently formatted stream.
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Route uvicorn/sqlalchemy stdlib logs through the same handler so the
    # output is one stream of JSON rather than two interleaved formats.
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level, force=True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "celery", "sqlalchemy.engine"):
        logging.getLogger(name).handlers = logging.getLogger().handlers


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
