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
from zoneinfo import ZoneInfo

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
    return utc_now().astimezone(ZoneInfo(timezone)).date()


def in_seconds(seconds: float) -> datetime:
    return utc_now() + timedelta(seconds=seconds)


def in_hours(hours: float) -> datetime:
    return utc_now() + timedelta(hours=hours)
