"""Primary keys, generated in the application (DATA_MODEL 1).

Application-side generation is what lets a service build a whole object graph --
organization, membership, audit log -- and set the foreign keys between them
*before* anything is flushed. A database default would force a flush per level.

UUIDv7 is used because it is time-ordered: rows inserted in sequence land in
adjacent B-tree pages, which matters for ``audit_logs`` and, from Phase 2, for
``invoices``, where the hot queries are ordered by creation or due date. UUIDv4
would scatter them.

``uuid.uuid7`` arrives in the standard library in Python 3.14. We are pinned to
3.13 because Celery 5.6.3 does not declare 3.14 support (ARCHITECTURE 3.4), so
this is a straight RFC 9562 implementation that ``uuid7()`` will delegate to
once the runtime moves.
"""

from __future__ import annotations

import os
import time
import uuid
from threading import Lock

_lock = Lock()
_last_timestamp_ms = 0
_last_counter = 0

# 12 bits of rand_a are used as a within-millisecond counter (RFC 9562 6.2,
# "Monotonic Random"), leaving 62 bits of rand_b for entropy.
_COUNTER_MAX = 0x0FFF


def uuid7() -> uuid.UUID:
    """A time-ordered UUID, monotonic within a millisecond and across threads.

    Monotonicity matters more than it looks: two audit rows written in the same
    millisecond must still sort in the order they happened, or a timeline reads
    wrong. The counter guarantees that; raw randomness in ``rand_a`` would not.
    """
    global _last_timestamp_ms, _last_counter

    with _lock:
        timestamp_ms = time.time_ns() // 1_000_000

        if timestamp_ms == _last_timestamp_ms:
            if _last_counter >= _COUNTER_MAX:
                # >4096 ids in one millisecond. Spin to the next rather than
                # wrapping the counter, which would break ordering.
                while timestamp_ms <= _last_timestamp_ms:
                    timestamp_ms = time.time_ns() // 1_000_000
                _last_counter = int.from_bytes(os.urandom(2), "big") & 0x00FF
            else:
                _last_counter += 1
        else:
            if timestamp_ms < _last_timestamp_ms:
                # Wall clock stepped backwards (NTP). Keep issuing ordered ids
                # from the last observed millisecond instead of emitting an id
                # that sorts before rows already written.
                timestamp_ms = _last_timestamp_ms
                _last_counter += 1
            else:
                _last_counter = int.from_bytes(os.urandom(2), "big") & 0x00FF

        _last_timestamp_ms = timestamp_ms
        counter = _last_counter

    rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)

    value = (timestamp_ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76  # version
    value |= (counter & _COUNTER_MAX) << 64
    value |= 0b10 << 62  # variant
    value |= rand_b

    return uuid.UUID(int=value)


def new_id() -> uuid.UUID:
    """The identifier factory every model default points at."""
    return uuid7()


def timestamp_ms_of(value: uuid.UUID) -> int:
    """Extract the embedded millisecond timestamp. Only meaningful for v7."""
    if value.version != 7:
        raise ValueError(f"not a UUIDv7: version={value.version}")
    return value.int >> 80
