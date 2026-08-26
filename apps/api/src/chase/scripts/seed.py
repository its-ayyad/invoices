"""``make seed`` -- a demo organization with one of each role, plus a live invitation.

    python -m chase.scripts.seed

Phase 1 seeds identity fixtures only. Ledger fixtures (customers, invoices,
payments) arrive in Phase 2 with the tables that hold them (plan C13) -- seeding
rows into tables that do not exist yet is not an option, and faking them
elsewhere would create a second source of truth about money.

Idempotent: re-running updates the demo rows rather than creating a second
organization or failing on a unique constraint. ``make seed`` is a command people
run repeatedly without thinking, and a seed script that only works on an empty
database is a seed script people stop using.

The Clerk ids below are obvious fakes. These users cannot sign in -- Clerk knows
nothing about them -- which is the point: they exist so the members list, the role
matrix, and the invitation list have something to render before a real Clerk
instance is wired up.
"""

from __future__ import annotations

import sys
from datetime import timedelta

from sqlalchemy import select

from chase.config import get_settings
from chase.core.clock import utc_now
from chase.core.crypto import new_invitation_token
from chase.core.logging import configure_logging, get_logger
from chase.db.session import set_organization_scope, sync_session_scope
from chase.models.enums import MemberRole, OrgTone
from chase.models.invitation import Invitation
from chase.models.membership import Membership
from chase.models.organization import Organization
from chase.models.user import User

log = get_logger(__name__)

DEMO_ORG_NAME = "Northwind Studio"

DEMO_USERS = [
    ("user_demo_owner", "owner@northwind.example.com", "Ada Owner", MemberRole.OWNER),
    ("user_demo_admin", "admin@northwind.example.com", "Blake Admin", MemberRole.ADMIN),
    ("user_demo_member", "member@northwind.example.com", "Casey Member", MemberRole.MEMBER),
]

PENDING_INVITE_EMAIL = "invitee@northwind.example.com"


def seed() -> None:
    configure_logging(get_settings())

    with sync_session_scope() as session:
        organization = session.execute(
            select(Organization).where(Organization.name == DEMO_ORG_NAME)
        ).scalar_one_or_none()

        if organization is None:
            organization = Organization(
                name=DEMO_ORG_NAME,
                industry="Design services",
                timezone="Europe/London",
                currency="GBP",
                default_tone=OrgTone.PROFESSIONAL,
                min_days_between_reminders=5,
            )
            session.add(organization)
            session.flush()
            print(f"created organization {organization.name} ({organization.id})")
        else:
            print(f"organization {organization.name} already exists ({organization.id})")

        # Everything below writes org-owned rows, so the GUC has to be set or RLS
        # rejects the inserts. The seed connects as the application role on
        # purpose: seeding as the owner would bypass the very policies this
        # script is a useful smoke test of.
        set_organization_scope(session, organization.id)

        owner_user: User | None = None
        for clerk_id, email, name, role in DEMO_USERS:
            user = session.execute(
                select(User).where(User.clerk_user_id == clerk_id)
            ).scalar_one_or_none()

            if user is None:
                user = User(
                    clerk_user_id=clerk_id,
                    email=email,
                    name=name,
                    email_verified=True,
                )
                session.add(user)
                session.flush()
                print(f"created user {email}")

            if role is MemberRole.OWNER:
                owner_user = user

            membership = session.execute(
                select(Membership).where(
                    Membership.organization_id == organization.id,
                    Membership.user_id == user.id,
                )
            ).scalar_one_or_none()

            if membership is None:
                session.add(
                    Membership(
                        organization_id=organization.id,
                        user_id=user.id,
                        role=role,
                    )
                )
                session.flush()
                print(f"created membership {email} -> {role.value}")

        assert owner_user is not None, "demo owner must exist"

        pending = session.execute(
            select(Invitation).where(
                Invitation.organization_id == organization.id,
                Invitation.email == PENDING_INVITE_EMAIL,
                Invitation.accepted_at.is_(None),
            )
        ).scalar_one_or_none()

        if pending is None:
            token = new_invitation_token()
            session.add(
                Invitation(
                    organization_id=organization.id,
                    email=PENDING_INVITE_EMAIL,
                    role=MemberRole.MEMBER,
                    token_hash=token.hash,
                    invited_by=owner_user.id,
                    expires_at=utc_now() + timedelta(hours=get_settings().invitation_ttl_hours),
                )
            )
            # Printed once, to a developer's terminal, so the accept flow is
            # exercisable locally. It is not logged and not stored -- the row
            # holds only the hash.
            print(f"created pending invitation for {PENDING_INVITE_EMAIL}")
            print(f"  accept token (dev only): {token.plaintext}")
        else:
            print(f"pending invitation for {PENDING_INVITE_EMAIL} already exists")

        session.commit()

    print("seed complete")


if __name__ == "__main__":
    try:
        seed()
    except Exception as exc:
        print(f"seed failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
