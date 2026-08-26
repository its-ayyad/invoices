"""Cursor pagination (API 2).

Offset pagination is not available on any list endpoint, and that is a
correctness decision rather than a performance one: from Phase 2 the ledger is
rewritten by background sync, and ``LIMIT 50 OFFSET 50`` against a table that
gained rows between page 1 and page 2 silently repeats and silently skips
records. A keyset cursor anchored to ``(created_at, id)`` cannot.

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
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import UUID

from chase.core.errors import BadRequestError

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_LIMIT = 50
MAX_LIMIT = 100


@dataclass(frozen=True, slots=True)
class Cursor:
    """Keyset anchor: the last row of the previous page."""

    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class Page[T]:
    data: Sequence[T]
    next_cursor: str | None


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _sign(payload: bytes, secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), payload, sha256).digest()[:16]


def encode_cursor(cursor: Cursor, secret: str) -> str:
    payload = json.dumps(
        {"t": cursor.created_at.isoformat(), "i": str(cursor.id)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"{_b64url_encode(payload)}.{_b64url_encode(_sign(payload, secret))}"


def decode_cursor(value: str, secret: str) -> Cursor:
    """Reject anything we did not mint. Never trust the embedded values first."""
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
        return Cursor(created_at=datetime.fromisoformat(decoded["t"]), id=UUID(decoded["i"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise BadRequestError("That pagination cursor is not valid.") from exc


def clamp_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    return max(1, min(limit, MAX_LIMIT))
