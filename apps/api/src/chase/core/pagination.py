"""Cursor pagination (API 2).

Offset pagination is not available on any list endpoint, and that is a
correctness decision rather than a performance one: from Phase 2 the ledger is
rewritten by background sync, and ``LIMIT 50 OFFSET 50`` against a table that
gained rows between page 1 and page 2 silently repeats and silently skips
records. A keyset cursor cannot.

**The cursor is anchored to the columns the query actually sorts by.** Phase 1
only ever listed in insertion order, so a fixed ``(created_at, id)`` anchor was
enough. Phase 3 sorts invoices by due date and balance, and a keyset anchored to
a column the query does *not* order by does not describe a position in the result
set at all -- pages repeat rows and skip others, and every page looks plausible
on its own. ``Cursor`` therefore carries the sort key alongside the tiebreaker,
plus the **identity of the ordering it was minted under** so a cursor replayed
against a different sort is rejected rather than silently answered wrongly.

Cursors are **opaque and signed**. Opaque so clients cannot construct one and
depend on its shape -- which would freeze the sort key forever. Signed with
``APP_SECRET`` so a tampered cursor is rejected rather than executed: without a
signature, an attacker edits the embedded id and the query is still perfectly
valid SQL, just anchored somewhere we never intended.

The signature is *not* the tenancy control. Org scoping is enforced by the
repository's mandatory ``organization_id`` argument and by RLS; the cursor
carries no organization and grants no access on its own.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy import and_, or_

from chase.core.errors import BadRequestError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import ColumnElement
    from sqlalchemy.orm import InstrumentedAttribute

DEFAULT_LIMIT = 50
MAX_LIMIT = 100

#: The audit log has exactly one ordering (newest first) and always has.
#: Named so the router and the repository cannot drift apart on the string.
AUDIT_SORT = "created_at"

Direction = Literal["asc", "desc"]


@dataclass(frozen=True, slots=True)
class Cursor:
    """Keyset anchor: the last row of the previous page.

    ``key`` is the row's value in the sort column, rendered as a string so the
    cursor stays JSON-safe across dates, timestamps, and decimals. It is
    ``None`` when that row sorted into the trailing NULL block -- which is a
    real position, not a missing value, and the comparison below handles it.
    """

    sort: str
    key: str | None
    id: UUID


@dataclass(frozen=True, slots=True)
class Page[T]:
    data: Sequence[T]
    next_cursor: str | None


def cursor_key(value: Any) -> str | None:
    """Render a sort value for embedding in a cursor.

    ``None`` survives as ``None`` rather than becoming ``"None"``: a row in the
    NULL block and a row whose key is the literal string "None" are different
    positions, and collapsing them would corrupt the traversal.
    """
    if value is None:
        return None
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(payload: bytes, secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), payload, sha256).digest()[:16]


def encode_cursor(cursor: Cursor, secret: str) -> str:
    payload = json.dumps(
        {"s": cursor.sort, "k": cursor.key, "i": str(cursor.id)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"{_b64url_encode(payload)}.{_b64url_encode(_sign(payload, secret))}"


def decode_cursor(value: str, secret: str, *, expected_sort: str) -> Cursor:
    """Reject anything we did not mint, or minted for a different ordering.

    Never trust the embedded values first: the signature is checked before the
    payload is interpreted, so a tampered anchor never reaches the query.
    """
    try:
        encoded_payload, encoded_signature = value.split(".", 1)
        payload = _b64url_decode(encoded_payload)
        signature = _b64url_decode(encoded_signature)
    except (ValueError, binascii.Error) as exc:
        raise BadRequestError("That pagination cursor is not valid.") from exc

    if not hmac.compare_digest(signature, _sign(payload, secret)):
        raise BadRequestError("That pagination cursor is not valid.")

    try:
        decoded = json.loads(payload)
        cursor = Cursor(
            sort=str(decoded["s"]),
            key=None if decoded["k"] is None else str(decoded["k"]),
            id=UUID(decoded["i"]),
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise BadRequestError("That pagination cursor is not valid.") from exc

    if cursor.sort != expected_sort:
        # Answering this would return a page from a position in a *different*
        # ordering -- plausible-looking rows, silently wrong. The client changed
        # the sort and must restart from the first page.
        raise BadRequestError(
            "That pagination cursor belongs to a different sort order. "
            "Start again from the first page."
        )
    return cursor


def clamp_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    return max(1, min(limit, MAX_LIMIT))


def order_by(
    column: InstrumentedAttribute[Any],
    direction: Direction,
    tiebreaker: InstrumentedAttribute[Any],
) -> list[ColumnElement[Any]]:
    """Ordering for a keyset page: sort column, then a stable tiebreaker.

    ``NULLS LAST`` is explicit in both directions. PostgreSQL defaults nulls
    first on ``DESC``, which would put every invoice with no due date at the top
    of "most overdue first" -- the opposite of the truth, since those invoices
    are not overdue at all.

    The tiebreaker is always ascending regardless of the sort direction, because
    it exists to make the order total rather than to express a preference. The
    keyset comparison below assumes it.
    """
    primary = column.asc() if direction == "asc" else column.desc()
    return [primary.nulls_last(), tiebreaker.asc()]


def keyset_after(
    column: InstrumentedAttribute[Any],
    direction: Direction,
    tiebreaker: InstrumentedAttribute[Any],
    cursor: Cursor,
    key: Any,
) -> ColumnElement[bool]:
    """Rows strictly after the cursor, under ``order_by``'s ordering.

    ``key`` is the decoded cursor key already coerced to the column's Python
    type by the caller -- the repository knows whether the column is a date, a
    numeric, or a timestamp, and this module deliberately does not.

    Three cases, and the third is the one that is usually got wrong:

    1. The anchor has a value: take rows past it, then ties broken by id.
    2. The anchor has a value and NULLs sort last: the entire NULL block is
       still ahead of us, so it must be included.
    3. **The anchor is itself in the NULL block**: everything non-NULL is
       already behind us, and only NULL rows with a greater id remain. Getting
       this wrong replays the whole table at the null boundary.
    """
    if cursor.key is None:
        return and_(column.is_(None), tiebreaker > cursor.id)

    past = column > key if direction == "asc" else column < key
    return or_(
        past,
        and_(column == key, tiebreaker > cursor.id),
        column.is_(None),
    )
