"""One source of "now".

Every timestamp in this system is ``TIMESTAMPTZ`` in UTC (DATA_MODEL 1). Calling
``datetime.now()`` without a timezone anywhere in this codebase is a bug -- ruff's
DTZ ruleset rejects it -- because a naive datetime compared against an aware one
raises at runtime, usually in the one code path nobody exercised.

Indirecting through this module also makes time injectable: invitation-expiry and
token-freshness tests need to move the clock, and monkeypatching
``datetime.datetime`` globally is far worse than swapping one function.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_now: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731


def utc_now() -> datetime:
    """Timezone-aware current time in UTC."""
    return _now()


def set_clock(fn: Callable[[], datetime]) -> None:
    """Test hook. Production code never calls this."""
    global _now
    _now = fn


def reset_clock() -> None:
    global _now
    _now = lambda: datetime.now(UTC)  # noqa: E731


def today_in(timezone: str) -> date:
    """The current calendar date in an organization's own timezone.

    Overdue-ness is a calendar fact, not an instant: an invoice due 2026-08-24 is
    overdue for a Sydney business hours before it is for one in Los Angeles.
    Phase 4's policy engine reads this; it lives here so there is exactly one
    implementation when it does.
    """
    return date_in(utc_now(), timezone)


def date_in(moment: datetime, timezone: str) -> date:
    """The calendar date a given instant falls on, in a given timezone.

    Split out from ``today_in`` because a decision must be evaluated against the
    instant it was made at, not against whenever the code happens to run.
    ``CollectionFacts`` carries one ``as_of`` instant and derives its ``today``
    through here, so the two can never disagree -- which is what makes a
    recommendation reproducible instead of dependent on the wall clock.

    An unresolvable timezone degrades to UTC rather than raising: a bad IANA
    name should cost a few hours of accuracy on a date, not take down the
    decision path entirely.
    """
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return moment.astimezone(UTC).date()
    return moment.astimezone(zone).date()


def in_seconds(seconds: float) -> datetime:
    return utc_now() + timedelta(seconds=seconds)


def in_hours(hours: float) -> datetime:
    return utc_now() + timedelta(hours=hours)
