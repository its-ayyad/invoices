"""``ContentGuard`` -- the deterministic checks on a generated draft.

The money cross-check gets the most attention here because it is the check most
easily made useless in either direction. "Every number is money" flags "23 days"
and drowns the real signal; "ignore anything under a threshold" silently passes
a fabricated 450. These tests pin both edges.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from chase.services.ai.guard import ContentGuard, GuardResult, _monetary_figures
from tests.factories import make_facts

GUARD = ContentGuard()


def check(body: str, *, subject: str = "Invoice 1042", **fact_overrides: Any) -> GuardResult:
    """`subject` is keyword-only so a fact override can never bind to it."""
    return GUARD.check(subject, body, make_facts(**fact_overrides))


def money_violations(body: str, **fact_overrides: Any) -> list[str]:
    result = check(body, **fact_overrides)
    return [v for v in result.violations if v.startswith("unverified_amount")]


# --- money: figures Chase actually supplied ---------------------------------


@pytest.mark.parametrize(
    "written",
    [
        "$1,500.00",  # balance, canonical
        "$1500.00",  # no thousands separator
        "$1,500",  # no decimals
        "1,500.00 USD",  # trailing currency code
        "USD 1500.00",  # leading currency code
        "$4,500.00",  # the invoice amount, also authoritative
        "$4500",
    ],
)
def test_authoritative_amounts_pass(written: str) -> None:
    """Every formatting variant of amount or balance is the same value."""
    assert money_violations(f"Invoice 1042 has {written} outstanding. Thank you.") == []


@pytest.mark.parametrize("symbol", ["$", "£", "€", "¥"])
def test_currency_symbol_variants_of_the_same_value_pass(symbol: str) -> None:
    assert money_violations(f"Invoice 1042: {symbol}1,500.00 remains outstanding.") == []


# --- money: figures Chase did not supply ------------------------------------


@pytest.mark.parametrize(
    "written",
    [
        "$1,450.00",  # transposed digits -- the classic hallucination
        "$1,500.50",  # plausible drift
        "$15,000.00",  # order-of-magnitude slip
        "1,600.00 USD",
        "$3,000.00",  # amount minus balance: computed, not supplied
    ],
)
def test_wrong_amounts_are_flagged(written: str) -> None:
    assert money_violations(f"Invoice 1042 has {written} outstanding.")


def test_decimal_formatting_alone_makes_a_figure_monetary() -> None:
    """Two decimal places is money shape, with or without a currency mark."""
    assert money_violations("Invoice 1042: 1450.00 is outstanding.")
    assert money_violations("Invoice 1042: 1500.00 is outstanding.") == []


def test_thousands_separator_alone_makes_a_figure_monetary() -> None:
    assert money_violations("Invoice 1042 balance: 2,750")


# --- money: the bare-integer case the threshold rule used to miss -----------


def test_bare_integer_monetary_claim_is_flagged() -> None:
    """450 in monetary language is a monetary claim, threshold or not.

    The previous rule ignored bare integers under 1000 and let this through.
    """
    assert money_violations("Invoice 1042: you still owe 450.")


@pytest.mark.parametrize(
    "sentence",
    [
        "Invoice 1042 -- the outstanding balance is 450.",
        "Invoice 1042: please pay 450 at your convenience.",
        "Invoice 1042 has a remaining total of 450.",
        "Invoice 1042: the amount is 450.",
    ],
)
def test_bare_integers_in_money_context_are_checked(sentence: str) -> None:
    assert money_violations(sentence)


def test_a_correct_bare_integer_in_money_context_passes() -> None:
    assert money_violations("Invoice 1042: you still owe 1500.") == []


# --- money: ordinary numbers that are not money -----------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "Invoice 1042 is 23 days past its date.",
        "Invoice 1042 -- please respond within 2 business days.",
        "Invoice 1042 is 1 of 3 invoices on your account.",
        "Invoice 1042 was issued on 15 December 2025.",
        "Invoice 1042: we sent 2 reminders in the last 4 weeks.",
        "Invoice 1042 -- our terms are net 30 days.",
        "Invoice 1042 relates to work completed in 2025.",
    ],
)
def test_ordinary_numbers_are_not_treated_as_money(sentence: str) -> None:
    assert money_violations(sentence) == []


def test_days_overdue_beside_a_correct_amount_is_still_not_money() -> None:
    """A unit immediately after the number settles it, whatever the sentence."""
    body = "Invoice 1042: payment is 58 days late, and $1,500.00 is outstanding."
    assert money_violations(body) == []


def test_the_invoice_number_is_not_read_as_an_amount() -> None:
    """Invoice identity is validated separately, by _check_invoice_number."""
    assert money_violations("Invoice 1042 is with you for review.") == []


@pytest.mark.parametrize(
    "sentence",
    [
        "Invoice 1042: you still owe $1,500.00.",  # identity beside money language
        "Regarding invoice 1042, the balance is $1,500.00.",
        "Invoice #1042 -- please pay $1,500.00.",
        "Invoice no. 1042: $1,500.00 outstanding.",
        "Invoice 1042 (ref 1042) has $1,500.00 outstanding.",
    ],
)
def test_identity_context_beats_money_context(sentence: str) -> None:
    """A reference number in a payment sentence is still a reference number."""
    assert money_violations(sentence) == []


def test_an_identity_marker_does_not_excuse_a_money_shaped_figure() -> None:
    """ "Invoice $1,450.00" is still a fabricated amount -- the symbol settles it."""
    assert money_violations("Invoice 1042 for $1,450.00 is with you.")


# --- money: extraction, directly ---------------------------------------------


def test_one_figure_yields_one_finding() -> None:
    """Overlapping patterns must not report $1,450.00 three times."""
    assert _monetary_figures("Invoice 1042: $1,450.00 outstanding.") == [("$1,450.00", "1450.00")]


@pytest.mark.parametrize("written", ["$1,500.00", "1500", "1,500.00 USD", "£1500.00"])
def test_extraction_normalises_variants_to_one_value(written: str) -> None:
    assert [n for _, n in _monetary_figures(f"pay {written}")] == ["1500.00"]


# --- the remaining checks ----------------------------------------------------


def test_legal_threats_are_flagged() -> None:
    result = check("Invoice 1042 -- we will begin legal action next week.")
    assert any(v.startswith("legal_threat") for v in result.violations)


def test_fabricated_commitments_are_flagged() -> None:
    result = check("Invoice 1042: we have waived the balance this once.")
    assert any(v.startswith("fabricated_commitment") for v in result.violations)


def test_ai_self_reference_is_flagged() -> None:
    result = check("Invoice 1042. As an AI, I am contacting you about payment.")
    assert any(v.startswith("ai_self_reference") for v in result.violations)


def test_lateness_language_without_a_due_date_is_flagged() -> None:
    result = check("Invoice 1042 is overdue.", due_date=None, days_overdue=None)
    assert any(v.startswith("lateness_without_due_date") for v in result.violations)


def test_history_claims_without_history_are_flagged() -> None:
    result = check(
        "Invoice 1042 -- you usually pay promptly.",
        average_payment_delay_days=None,
        payment_delay_stddev_days=None,
        payment_reliability_score=None,
    )
    assert any(v.startswith("history_claim_without_history") for v in result.violations)


def test_invented_history_with_no_prior_reminders_is_flagged() -> None:
    result = check("Invoice 1042 -- as we mentioned last week, payment is pending.")
    assert any(v.startswith("invented_history") for v in result.violations)


def test_missing_invoice_number_is_flagged() -> None:
    result = GUARD.check("Payment reminder", "Please settle this.", make_facts())
    assert "invoice_number_missing" in result.violations


def test_unfilled_placeholders_are_flagged() -> None:
    result = check("Hi [Name], invoice 1042 is with you.")
    assert any(v.startswith("unfilled_placeholder") for v in result.violations)


def test_unexpected_links_are_flagged() -> None:
    result = check("Invoice 1042 -- pay at https://not-our-domain.example/pay.")
    assert any(v.startswith("unexpected_link") for v in result.violations)


def test_the_supplied_payment_link_passes() -> None:
    link = "https://connect.intuit.com/pay/abc123"
    result = check(f"Invoice 1042 -- pay at {link}", payment_link=link)
    assert not any(v.startswith("unexpected_link") for v in result.violations)


def test_a_clean_draft_passes_every_check() -> None:
    body = (
        "Hello Acme Ltd,\n\n"
        "This is a note about invoice 1042, which has $1,500.00 outstanding.\n\n"
        "If payment has already been sent, please disregard this note.\n\n"
        "Northwind Studio"
    )
    result = check(body)
    assert result.passed, result.violations


def test_zero_balance_facts_do_not_permit_arbitrary_figures() -> None:
    result = check(
        "Invoice 1042: $1,500.00 is outstanding.",
        amount=Decimal("0.00"),
        balance=Decimal("0.00"),
    )
    assert any(v.startswith("unverified_amount") for v in result.violations)
