"""DTO base classes (SECURITY 5).

Two rules, both enforced by these base classes rather than by review:

**Requests forbid unknown fields.** ``extra="forbid"`` turns a typo'd or injected
field into a 422 instead of a silent no-op. A client that thinks it disabled
something and did not is worse than one that got an error.

**Responses are explicit.** Every response model lists its fields, so a column
added to a model in a later phase cannot leak into an API response by accident.
This is why responses are built from named fields rather than
``model_config = ConfigDict(from_attributes=True)`` over the whole ORM object
with no field list.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class RequestModel(BaseModel):
    """Base for every request body, query, and path parameter model."""

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )


class ResponseModel(BaseModel):
    """Base for every response body."""

    model_config = ConfigDict(
        from_attributes=True,
        extra="forbid",
    )


class ErrorDetail(ResponseModel):
    field: str
    issue: str


class ErrorBody(ResponseModel):
    code: str
    message: str
    request_id: str
    details: list[ErrorDetail] | None = None


class ErrorResponse(ResponseModel):
    """The one error envelope (API 2). Registered on every route's responses."""

    error: ErrorBody
