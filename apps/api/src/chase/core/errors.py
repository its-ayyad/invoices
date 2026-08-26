"""One error envelope, everywhere (API 2).

Two rules this module exists to enforce:

1. ``message`` is always safe to display. No stack traces, no SQL, no provider
   tokens, no prompt text, no internal identifiers. The client renders it
   directly, so anything unsafe here is unsafe on someone's screen.
2. A resource belonging to another organization is **404, never 403**. A 403
   confirms existence and turns UUIDs into an enumeration oracle (SECURITY 3).
   ``NotFoundError`` is therefore the only correct response for both "no such
   row" and "not yours", and nothing in the codebase should distinguish them.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """Stable, machine-readable codes the clients switch on.

    Renaming a member is a breaking API change. Add, don't rewrite.
    """

    # 400 / 422
    BAD_REQUEST = "BAD_REQUEST"
    VALIDATION_ERROR = "VALIDATION_ERROR"

    # 401
    UNAUTHENTICATED = "UNAUTHENTICATED"
    INVALID_TOKEN = "INVALID_TOKEN"
    INVALID_SIGNATURE = "INVALID_SIGNATURE"

    # 403
    PERMISSION_DENIED = "PERMISSION_DENIED"
    USER_DEACTIVATED = "USER_DEACTIVATED"

    # 404
    NOT_FOUND = "NOT_FOUND"
    ORGANIZATION_NOT_FOUND = "ORGANIZATION_NOT_FOUND"
    MEMBERSHIP_NOT_FOUND = "MEMBERSHIP_NOT_FOUND"
    INVITATION_NOT_FOUND = "INVITATION_NOT_FOUND"

    # 409
    CONFLICT = "CONFLICT"
    ONBOARDING_REQUIRED = "ONBOARDING_REQUIRED"
    ALREADY_A_MEMBER = "ALREADY_A_MEMBER"
    INVITATION_ALREADY_EXISTS = "INVITATION_ALREADY_EXISTS"
    INVITATION_EXPIRED = "INVITATION_EXPIRED"
    INVITATION_EMAIL_MISMATCH = "INVITATION_EMAIL_MISMATCH"
    LAST_OWNER = "LAST_OWNER"

    # 429
    RATE_LIMITED = "RATE_LIMITED"

    # 402 / 503 / 500
    SUBSCRIPTION_REQUIRED = "SUBSCRIPTION_REQUIRED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class AppError(Exception):
    """Base for every error the API deliberately returns.

    Anything that is *not* an ``AppError`` reaching the handler is a bug, and is
    converted to a generic 500 with the real exception logged against the same
    request id.
    """

    status_code: int = 500
    code: ErrorCode = ErrorCode.INTERNAL_ERROR
    message: str = "Something went wrong."

    def __init__(
        self,
        message: str | None = None,
        *,
        code: ErrorCode | None = None,
        status_code: int | None = None,
        details: list[dict[str, str]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.message = message or self.message
        self.code = code or self.code
        self.status_code = status_code or self.status_code
        self.details = details or []
        self.headers = headers or {}
        super().__init__(self.message)

    def envelope(self, request_id: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
            "request_id": request_id,
        }
        if self.details:
            body["details"] = self.details
        return {"error": body}


class BadRequestError(AppError):
    status_code = 400
    code = ErrorCode.BAD_REQUEST
    message = "The request could not be understood."


class ValidationFailedError(AppError):
    status_code = 422
    code = ErrorCode.VALIDATION_ERROR
    message = "Some fields are invalid."


class UnauthenticatedError(AppError):
    status_code = 401
    code = ErrorCode.UNAUTHENTICATED
    message = "Authentication is required."


class InvalidTokenError(UnauthenticatedError):
    code = ErrorCode.INVALID_TOKEN
    message = "Your session is not valid. Please sign in again."


class PermissionDeniedError(AppError):
    status_code = 403
    code = ErrorCode.PERMISSION_DENIED
    message = "You do not have permission to do that."


class UserDeactivatedError(AppError):
    status_code = 403
    code = ErrorCode.USER_DEACTIVATED
    message = "This account is no longer active."


class NotFoundError(AppError):
    """Also the correct answer for "exists, but belongs to another org"."""

    status_code = 404
    code = ErrorCode.NOT_FOUND
    message = "That could not be found."


class ConflictError(AppError):
    status_code = 409
    code = ErrorCode.CONFLICT
    message = "That conflicts with the current state."


class OnboardingRequiredError(AppError):
    """The caller authenticated but has no membership yet.

    409 rather than 403 because it is a state the client can resolve by routing
    to ``/onboarding`` -- it is not a permission failure (API 1.3).
    """

    status_code = 409
    code = ErrorCode.ONBOARDING_REQUIRED
    message = "Create or join an organization to continue."


class RateLimitedError(AppError):
    status_code = 429
    code = ErrorCode.RATE_LIMITED
    message = "Too many requests. Please try again shortly."

    def __init__(self, retry_after_seconds: int, message: str | None = None) -> None:
        super().__init__(message, headers={"Retry-After": str(max(1, retry_after_seconds))})
        self.retry_after_seconds = retry_after_seconds


class SubscriptionRequiredError(AppError):
    status_code = 402
    code = ErrorCode.SUBSCRIPTION_REQUIRED
    message = "An active subscription is required for that."


class ProviderUnavailableError(AppError):
    status_code = 503
    code = ErrorCode.PROVIDER_UNAVAILABLE
    message = "A connected service is temporarily unavailable."


class InternalError(AppError):
    status_code = 500
    code = ErrorCode.INTERNAL_ERROR
    message = "Something went wrong."
