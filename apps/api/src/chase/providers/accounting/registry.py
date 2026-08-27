"""Provider registry, keyed by the enum stored on the row.

Services resolve an adapter through this function and never import a concrete
one. That indirection is what `tools/lint_provider_imports.py` enforces, and it
is the reason a Xero adapter would be additive rather than invasive.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from chase.models.enums import AccountingProviderName

if TYPE_CHECKING:
    from chase.config import Settings
    from chase.providers.accounting.base import AccountingProvider


def get_accounting_provider(
    provider: AccountingProviderName, settings: Settings | None = None
) -> AccountingProvider:
    """Resolve the adapter for a stored provider value.

    The QuickBooks import is deliberately *inside* the function. At module level
    it would make `registry` a transitive path from `services/` into
    `providers.accounting.quickbooks`, which is exactly the coupling the lint
    rule exists to prevent -- the registry is the one sanctioned place that may
    know a concrete adapter's name.
    """
    from chase.config import get_settings

    settings = settings or get_settings()

    match provider:
        case AccountingProviderName.QUICKBOOKS:
            from chase.providers.accounting.quickbooks.client import QuickBooksProvider

            return QuickBooksProvider(settings)
        case AccountingProviderName.XERO:
            # The enum value exists so a second adapter needs no ALTER TYPE
            # migration. Raising here rather than silently degrading: a
            # connection row claiming XERO is a data bug, not a feature request.
            raise NotImplementedError(
                "Xero is an architectural seam only; no adapter exists in V1."
            )
