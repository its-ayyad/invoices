"""Organization, membership, and invitation DTOs."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, EmailStr, Field, field_validator

from chase.models.enums import ApprovalMode, MemberRole, OrgTone
from chase.schemas.base import RequestModel, ResponseModel

# ISO 4217, uppercased at the boundary so that "usd" and "USD" cannot become two
# different spellings of one currency in the database. Normalising here rather
# than in each service is what keeps the create and update paths in agreement --
# they had drifted before this annotation existed.
CurrencyCode = Annotated[
    str,
    Field(min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$"),
    AfterValidator(str.upper),
]
OrgName = Annotated[str, Field(min_length=1, max_length=255)]


def _require_known_timezone(value: str | None) -> str | None:
    """Reject an unknown IANA name at the boundary.

    Overdue-ness is evaluated in an organization's own timezone from Phase 4
    onward. An unvalidated string would surface as a ``ZoneInfoNotFoundError``
    deep inside the policy engine, months later, on someone else's ledger --
    at which point it is a production incident rather than a 422.
    """
    if value is None:
        return None
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {value!r}") from exc
    return value


class CreateOrganizationRequest(RequestModel):
    name: OrgName
    industry: str | None = Field(default=None, max_length=120)
    timezone: str = Field(default="UTC", max_length=64)
    currency: CurrencyCode = "USD"

    _validate_timezone = field_validator("timezone")(_require_known_timezone)


class UpdateOrganizationRequest(RequestModel):
    name: OrgName | None = None
    industry: str | None = Field(default=None, max_length=120)
    timezone: str | None = Field(default=None, max_length=64)
    currency: CurrencyCode | None = None
    default_tone: OrgTone | None = None
    min_days_between_reminders: int | None = Field(default=None, ge=1, le=90)

    _validate_timezone = field_validator("timezone")(_require_known_timezone)


class OrganizationResponse(ResponseModel):
    id: uuid.UUID
    name: str
    industry: str | None
    timezone: str
    currency: str
    default_tone: OrgTone
    #: Always MANUAL in V1, and CHECK-constrained to it. Exposed so clients can
    #: render the state honestly rather than assuming it.
    approval_mode: ApprovalMode
    min_days_between_reminders: int
    created_at: datetime


class MemberUserResponse(ResponseModel):
    id: uuid.UUID
    email: str
    name: str
    image_url: str | None


class MembershipResponse(ResponseModel):
    id: uuid.UUID
    role: MemberRole
    created_at: datetime
    user: MemberUserResponse


class MembershipListResponse(ResponseModel):
    data: list[MembershipResponse]


class UpdateMembershipRequest(RequestModel):
    #: OWNER is absent by construction: ownership transfer is not a V1
    #: capability, and `U (organization_id) WHERE role = 'OWNER'` would reject it.
    #: Excluding it here makes that a 422 at the boundary rather than a 409 from
    #: the service.
    role: Literal[MemberRole.ADMIN, MemberRole.MEMBER]


class CreateInvitationRequest(RequestModel):
    email: EmailStr
    role: Literal[MemberRole.ADMIN, MemberRole.MEMBER] = MemberRole.MEMBER


class InvitationResponse(ResponseModel):
    """Deliberately carries no token, not even a prefix.

    The plaintext exists once, on its way into an email. A read endpoint that
    returned it would let anyone who can list invitations join as anyone.
    """

    id: uuid.UUID
    email: str
    role: MemberRole
    expires_at: datetime
    created_at: datetime
    accepted_at: datetime | None


class InvitationListResponse(ResponseModel):
    data: list[InvitationResponse]


class AcceptInvitationRequest(RequestModel):
    token: str = Field(min_length=16, max_length=256)


class OnboardingStateResponse(ResponseModel):
    """What the client needs to decide where to send the user next."""

    organization_created: bool
    #: Phase 2 fills these in; declared now so the client contract does not
    #: change shape when they do.
    accounting_connected: bool = False
    email_connected: bool = False
    complete: bool = False
