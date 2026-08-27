"""A DELIBERATELY BROKEN service, used to prove the provider-import rule fails.

Not imported by the application. `tests/test_provider_seam.py` points the linter
at it and asserts a non-zero exit.

The path deliberately contains `services/` so the guard matches: the rule is
about WHERE an import appears, not merely that it exists.

A lint rule nobody has watched fail is a lint rule nobody knows still works --
and this one's failure mode is silent in the direction that matters. It passes.
"""

from __future__ import annotations

# VIOLATION: domain code reaching into a concrete adapter. This is exactly the
# coupling that makes "swap in Xero" a rewrite instead of a new file.
from chase.providers.accounting.quickbooks.mapper import map_invoice


def summarise(payload: dict[str, object]) -> str:
    # ...and now QuickBooks' field vocabulary is a load-bearing part of a
    # service, which ARCHITECTURE 11 forbids.
    invoice = map_invoice(payload)  # type: ignore[arg-type]
    return f"{invoice.invoice_number}: {invoice.balance}"
