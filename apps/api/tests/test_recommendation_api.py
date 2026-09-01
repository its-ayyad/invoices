"""The Action Center API: what it returns, and what it refuses to do.

The load-bearing assertions here are negative ones. No route generates a
recommendation, so no client can spend an organization's budget by refreshing.
Approval writes a ``collection_actions`` row and stops -- nothing is sent, in
this phase or by this code. And a draft never reaches a client without the
``guard_outcome`` that says where its words came from.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from chase.models.enums import (
    Action,
    GuardOutcome,
    RecommendationSource,
    RecommendationStatus,
)
from tests.conftest import TEST_DB_NAME, auth

OWNER_DSN = f"postgresql+psycopg://chase:chase@localhost:5432/{TEST_DB_NAME}"


class Seed:
    """Writes a decided invoice straight in, as the owner role."""

    def __init__(self, organization_id: str) -> None:
        self.organization_id = organization_id
        self._engine = create_engine(OWNER_DSN, isolation_level="AUTOCOMMIT")
        self.customer_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO customers (id, organization_id, provider, external_id,"
                    " name, company_name, currency, invoice_count, paid_invoice_count)"
                    " VALUES (:cid, :oid, 'QUICKBOOKS', 'c-api', 'acme', 'Acme Ltd', 'USD',"
                    " 4, 3)"
                ),
                {"cid": self.customer_id, "oid": organization_id},
            )

    def invoice(self, number: str = "1042") -> str:
        invoice_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO invoices (id, organization_id, customer_id, provider,"
                    " external_id, invoice_number, amount, balance, currency, issue_date,"
                    " due_date, status) VALUES (:iid, :oid, :cid, 'QUICKBOOKS', :ext, :num,"
                    " '4500.00', '1500.00', 'USD', CURRENT_DATE - 90, CURRENT_DATE - 58,"
                    " 'PARTIALLY_PAID')"
                ),
                {
                    "iid": invoice_id,
                    "oid": self.organization_id,
                    "cid": self.customer_id,
                    "ext": f"ext-{invoice_id}",
                    "num": number,
                },
            )
        return invoice_id

    def recommendation(
        self,
        invoice_id: str,
        *,
        action: str = "SEND_PROFESSIONAL_REMINDER",
        source: str = "LLM",
        with_draft: bool = True,
        guard_outcome: str = "PASSED",
        reason_codes: str = "{INVOICE_OVERDUE,FIRST_REMINDER}",
    ) -> str:
        recommendation_id = str(uuid.uuid4())
        with self._engine.connect() as connection:
            connection.execute(
                text(
                    "INSERT INTO ai_recommendations (id, organization_id, invoice_id,"
                    " customer_id, action, urgency, tone, confidence, reason_codes,"
                    " reason_summary, recommended_send_at, source, model, prompt_version,"
                    " facts, fact_hash, allowed_actions, applied_rules, skipped_rules,"
                    " draft_subject, draft_body, guard_outcome, guard_violations, status)"
                    " VALUES (:rid, :oid, :iid, :cid, CAST(:action AS collection_action),"
                    " 'MEDIUM', 'PROFESSIONAL', 0.820, CAST(:codes AS text[]),"
                    " 'Overdue and no reminder has been sent.', now(),"
                    " CAST(:source AS recommendation_source), :model, 'v1',"
                    " CAST(:facts AS jsonb), 'hash-1',"
                    " '{NO_ACTION,SEND_PROFESSIONAL_REMINDER}', '{P8,P9}',"
                    " '{\"P7: no reminder has ever been sent\"}', :subject, :body,"
                    " CAST(:guard AS guard_outcome), '{}', 'PENDING_REVIEW')"
                ),
                {
                    "rid": recommendation_id,
                    "oid": self.organization_id,
                    "iid": invoice_id,
                    "cid": self.customer_id,
                    "action": action,
                    "codes": reason_codes,
                    "source": source,
                    "model": None if source == "POLICY_ONLY" else "gemini-3.5-flash-lite",
                    "facts": (
                        '{"invoice": {"days_overdue": 58, "balance": "1500.00",'
                        ' "currency": "USD", "is_partially_paid": true},'
                        ' "customer": {"average_payment_delay_days": 6.4},'
                        ' "history": {"previous_reminder_count": 0}}'
                    ),
                    "subject": "Invoice 1042" if with_draft else None,
                    "body": (
                        "Hello Acme Ltd,\n\nInvoice 1042 has $1,500.00 outstanding."
                        if with_draft
                        else None
                    ),
                    "guard": guard_outcome,
                },
            )
        return recommendation_id

    def collection_actions(self) -> list[dict[str, Any]]:
        with self._engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    text("SELECT * FROM collection_actions WHERE organization_id = :oid"),
                    {"oid": self.organization_id},
                ).mappings()
            ]

    def recommendation_row(self, recommendation_id: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            return dict(
                connection.execute(
                    text("SELECT * FROM ai_recommendations WHERE id = :rid"),
                    {"rid": recommendation_id},
                )
                .mappings()
                .one()
            )

    def audit_actions(self) -> list[str]:
        with self._engine.connect() as connection:
            return [
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT action FROM audit_logs WHERE organization_id = :oid"
                        " ORDER BY created_at"
                    ),
                    {"oid": self.organization_id},
                )
            ]

    def dispose(self) -> None:
        self._engine.dispose()


@pytest.fixture
async def seed(client: Any, owner_context: dict[str, Any]) -> Any:
    fixture = Seed(owner_context["organization"]["id"])
    try:
        yield fixture
    finally:
        fixture.dispose()


@pytest.fixture
def token(owner_context: dict[str, Any]) -> dict[str, str]:
    return auth(owner_context["token"])


# ---------------------------------------------------------------------------
# Reading the feed
# ---------------------------------------------------------------------------


async def test_the_feed_returns_pending_recommendations_with_their_evidence(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    response = await client.get("/api/v1/recommendations", headers=token)
    assert response.status_code == 200

    body = response.json()
    assert len(body["data"]) == 1
    item = body["data"][0]
    assert item["id"] == recommendation_id
    assert item["customer_name"] == "Acme Ltd"
    assert item["action"] == Action.SEND_PROFESSIONAL_REMINDER.value
    assert item["reason_codes"] == ["INVOICE_OVERDUE", "FIRST_REMINDER"]

    evidence = item["evidence"]
    assert evidence["days_overdue"] == 58
    assert evidence["balance"] == "1500.00", "money is a string, never a JSON number"
    assert evidence["allowed_actions"] == ["NO_ACTION", "SEND_PROFESSIONAL_REMINDER"]
    assert evidence["applied_rules"] == ["P8", "P9"]
    assert evidence["skipped_rules"] == ["P7: no reminder has ever been sent"]


async def test_a_draft_never_arrives_without_its_guard_outcome(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """Approving a template while believing it was tailored is a deception."""
    invoice_id = seed.invoice()
    seed.recommendation(invoice_id, guard_outcome="TEMPLATE_FALLBACK")

    item = (await client.get("/api/v1/recommendations", headers=token)).json()["data"][0]
    assert item["draft"]["guard_outcome"] == GuardOutcome.TEMPLATE_FALLBACK.value


async def test_a_policy_only_recommendation_names_no_model(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """The user is told when nothing reasoned about their invoice."""
    invoice_id = seed.invoice()
    seed.recommendation(invoice_id, source="POLICY_ONLY")

    item = (await client.get("/api/v1/recommendations", headers=token)).json()["data"][0]
    assert item["source"] == RecommendationSource.POLICY_ONLY.value
    assert item["model"] is None


async def test_the_feed_reports_a_budget_exhaustion_rather_than_hiding_it(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    invoice_id = seed.invoice()
    seed.recommendation(invoice_id, source="POLICY_ONLY", reason_codes="{BUDGET_EXHAUSTED}")

    body = (await client.get("/api/v1/recommendations", headers=token)).json()
    assert body["budget_exhausted"] is True


async def test_the_feed_reports_that_ai_is_disabled(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """`AI_ENABLED=false` is the default, and the UI must be able to say so."""
    body = (await client.get("/api/v1/recommendations", headers=token)).json()
    assert body["ai_enabled"] is False
    assert body["ai_disabled_reason"] == "ai_disabled_by_configuration"


async def test_one_recommendation_can_be_fetched_by_id(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    response = await client.get(f"/api/v1/recommendations/{recommendation_id}", headers=token)
    assert response.status_code == 200
    assert response.json()["id"] == recommendation_id


async def test_a_recommendation_from_another_organization_is_not_found(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """Tenant isolation, asserted at the route rather than assumed from RLS."""
    response = await client.get(f"/api/v1/recommendations/{uuid.uuid4()}", headers=token)
    assert response.status_code == 404


async def test_the_feed_requires_authentication(client: Any) -> None:
    assert (await client.get("/api/v1/recommendations")).status_code == 401


# ---------------------------------------------------------------------------
# Approval -- where a proposal becomes a decision
# ---------------------------------------------------------------------------


async def test_approval_records_what_the_human_signed_off_on(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    response = await client.post(
        f"/api/v1/recommendations/{recommendation_id}/approve",
        headers=token,
        json={"edited_body": "Hello Acme Ltd,\n\nInvoice 1042: $1,500.00 outstanding."},
    )
    assert response.status_code == 201

    actions = seed.collection_actions()
    assert len(actions) == 1
    action = actions[0]
    assert action["status"] == "APPROVED"
    assert action["approved_by_id"] is not None, "an approval needs an approver"
    assert action["approved_at"] is not None
    # The edit is the record, kept separately from what the model proposed.
    assert "$1,500.00 outstanding." in action["edited_body"]
    assert action["executed_at"] is None, "Phase 4 approves; it does not send"
    assert action["message_id"] is None

    assert (
        seed.recommendation_row(recommendation_id)["status"] == RecommendationStatus.APPROVED.value
    )


async def test_approval_without_an_edit_carries_the_drafted_text(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    await client.post(
        f"/api/v1/recommendations/{recommendation_id}/approve", headers=token, json={}
    )

    action = seed.collection_actions()[0]
    assert action["edited_subject"] == "Invoice 1042"
    assert "$1,500.00 outstanding" in action["edited_body"]


async def test_approval_is_audited(client: Any, seed: Seed, token: dict[str, str]) -> None:
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    await client.post(
        f"/api/v1/recommendations/{recommendation_id}/approve", headers=token, json={}
    )
    assert "collection_action.approved" in seed.audit_actions()


async def test_a_recommendation_cannot_be_approved_twice(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """Approval is the moment a message becomes real. It happens once."""
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    first = await client.post(
        f"/api/v1/recommendations/{recommendation_id}/approve", headers=token, json={}
    )
    second = await client.post(
        f"/api/v1/recommendations/{recommendation_id}/approve", headers=token, json={}
    )

    assert first.status_code == 201
    assert second.status_code == 409
    assert len(seed.collection_actions()) == 1


# ---------------------------------------------------------------------------
# Skip and dismiss
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("route", "expected"),
    [("skip", RecommendationStatus.SKIPPED), ("dismiss", RecommendationStatus.DISMISSED)],
)
async def test_a_recommendation_can_be_resolved_without_approving_it(
    client: Any, seed: Seed, token: dict[str, str], route: str, expected: Any
) -> None:
    invoice_id = seed.invoice()
    recommendation_id = seed.recommendation(invoice_id)

    response = await client.post(
        f"/api/v1/recommendations/{recommendation_id}/{route}", headers=token
    )
    assert response.status_code == 200
    assert response.json()["status"] == expected.value

    row = seed.recommendation_row(recommendation_id)
    assert row["status"] == expected.value
    assert row["resolved_by_id"] is not None
    assert seed.collection_actions() == [], "skipping decides nothing to send"


# ---------------------------------------------------------------------------
# What the API refuses to do
# ---------------------------------------------------------------------------


async def test_no_read_route_generates_a_recommendation(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """Refreshing the feed must never cost a token.

    Asserted by observation rather than assertion about the code: an invoice
    with no recommendation still has none after the feed is read.
    """
    seed.invoice()

    body = (await client.get("/api/v1/recommendations", headers=token)).json()
    assert body["data"] == []

    body_again = (await client.get("/api/v1/recommendations", headers=token)).json()
    assert body_again["data"] == []


async def test_regeneration_is_refused_while_ai_is_disabled(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    """Honest, rather than silently enqueuing work the user did not ask for."""
    invoice_id = seed.invoice()

    response = await client.post(
        f"/api/v1/recommendations/invoices/{invoice_id}/regenerate", headers=token
    )
    assert response.status_code == 409


async def test_regeneration_of_an_unknown_invoice_is_not_found(
    client: Any, seed: Seed, token: dict[str, str]
) -> None:
    response = await client.post(
        f"/api/v1/recommendations/invoices/{uuid.uuid4()}/regenerate", headers=token
    )
    assert response.status_code == 404


async def test_the_openapi_schema_never_mentions_a_provider_key() -> None:
    """The key is server-side only, and the schema is public."""
    import json

    from chase.main import create_app

    schema = json.dumps(create_app().openapi()).lower()
    for secret in ("gemini_api_key", "api_key", "apikey"):
        assert secret not in schema, f"{secret} must not appear in the OpenAPI schema"
