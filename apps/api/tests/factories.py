"""Deterministic ``CollectionFacts`` for the policy, guard, and AI suites.

The dataclass is frozen and has forty-odd fields, most of which are irrelevant
to any one test. This factory supplies a plausible, collectable baseline so a
test can state only the fact it is actually about -- which is also what makes
the assertions readable a year from now.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from chase.models.enums import InvoiceStatus
from chase.policy.facts import CollectionFacts

#: The fixture's logical clock. Every time-dependent assertion in the suite
#: measures from this instant, so no test depends on when it happens to run --
#: which is the whole point of `CollectionFacts.as_of`.
AS_OF = datetime(2026, 3, 1, 15, 0, tzinfo=UTC)

#: What `AS_OF` is in the fixture's organization timezone (America/New_York):
#: 15:00 UTC is 10:00 EST, so the date matches on both sides of the conversion.
TODAY = date(2026, 3, 1)


def make_facts(**overrides: Any) -> CollectionFacts:
    """A collectable, overdue invoice with a known payment history."""
    base: dict[str, Any] = {
        "organization_id": uuid.UUID("00000000-0000-0000-0000-0000000000a1"),
        "invoice_id": uuid.UUID("00000000-0000-0000-0000-0000000000b1"),
        "customer_id": uuid.UUID("00000000-0000-0000-0000-0000000000c1"),
        "invoice_number": "1042",
        "amount": Decimal("4500.00"),
        "balance": Decimal("1500.00"),
        "currency": "USD",
        "issue_date": date(2025, 12, 15),
        "due_date": date(2026, 1, 2),
        "status": InvoiceStatus.PARTIALLY_PAID,
        "days_overdue": 58,
        "days_since_issue": 76,
        "days_until_due": None,
        "is_partially_paid": True,
        "payment_link": None,
        "collection_paused_until": None,
        "customer_name": "Acme Ltd",
        "customer_invoice_count": 9,
        "customer_paid_count": 7,
        "average_payment_delay_days": Decimal("6.4"),
        "payment_delay_stddev_days": Decimal("3.1"),
        "payment_reliability_score": 72,
        "relationship_value": Decimal("38000.00"),
        "is_high_value_relationship": False,
        "invoice_value_vs_customer_average": 1.06,
        "last_payment_at": datetime(2026, 1, 20, 12, 0, tzinfo=UTC),
        "days_since_last_payment": 40,
        "previous_reminder_count": 0,
        "days_since_last_reminder": None,
        "active_dispute": False,
        "active_promise_date": None,
        "broken_promise_count": 0,
        "org_timezone": "America/New_York",
        "org_default_tone": "PROFESSIONAL",
        "org_currency": "USD",
        "min_days_between_reminders": 7,
        "quiet_hours": ("20:00", "08:00"),
        "as_of": AS_OF,
        "business_name": "Northwind Studio",
    }
    base.update(overrides)
    return CollectionFacts(**base)
