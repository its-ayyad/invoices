"""The invitation-email task.

Two properties matter here and neither is visible from the HTTP layer: the task
must be organization-scoped or row-level security hides the invitation and it
reports success having sent nothing, and the plaintext token must reach the
email without reaching the database or a log line.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from sqlalchemy import text

from chase.testing.fakes import FakeSystemEmailProvider
from tests.conftest import invite, owner_engine, plaintext_for


@pytest.fixture
def fake_email(monkeypatch: pytest.MonkeyPatch) -> FakeSystemEmailProvider:
    """Inject the fake in place of the configured transport."""
    provider = FakeSystemEmailProvider()
    from chase.workers import tasks

    monkeypatch.setattr(tasks, "get_system_email_provider", lambda _settings=None: provider)
    return provider


async def run_task(organization_id: str, invitation_id: str, token: str) -> str:
    """Run the task body off-thread.

    The task is synchronous and bridges to async once, for the provider's
    network call -- which is correct in a Celery prefork worker, where no event
    loop is running. These tests DO have one, and `asyncio.run` refuses to nest.
    Running it in a worker thread reproduces the worker's conditions instead of
    changing the task to suit the test.
    """
    import asyncio

    from chase.workers.tasks import send_invitation_email

    def _call() -> str:
        result: str = send_invitation_email(
            organization_id=organization_id, invitation_id=invitation_id, token=token
        )
        return result

    return await asyncio.to_thread(_call)


async def test_the_task_sends_the_invitation(
    client: Any, owner_context: dict[str, Any], fake_email: FakeSystemEmailProvider
) -> None:
    # The organization id comes from the owner's own context, not from the
    # invitation response: no API response carries an organization identifier,
    # because no request may supply one (API 2).
    organization_id = owner_context["organization"]["id"]
    created = await invite(client, owner_context["token"], email="worker@example.com")
    token = plaintext_for(created["id"])

    result = await run_task(organization_id, created["id"], token)
    assert result == "sent"

    message = fake_email.last
    assert message.to == "worker@example.com"
    assert "Owner Org" in message.subject
    # The link is the entire point of the email; if the token is missing from it
    # the invitation is undeliverable and the task still reports success.
    assert token in message.text_body
    assert "/invitations/accept?token=" in message.text_body


async def test_the_task_is_organization_scoped(
    client: Any, owner_context: dict[str, Any], fake_email: FakeSystemEmailProvider
) -> None:
    """Called with the wrong organization, RLS hides the row and nothing is sent.

    This is the failure mode that makes an unscoped worker dangerous: it does
    not raise, it quietly does nothing. The task reports `missing` so that
    silence is at least visible in the result.
    """
    import uuid

    created = await invite(client, owner_context["token"], email="scoped@example.com")

    result = await run_task(str(uuid.uuid4()), created["id"], plaintext_for(created["id"]))

    assert result == "missing"
    assert fake_email.sent == []


async def test_an_accepted_invitation_is_not_re_sent(
    client: Any, owner_context: dict[str, Any], make_token: Any, fake_email: FakeSystemEmailProvider
) -> None:
    """`task_acks_late` means a killed worker will see this task again."""
    organization_id = owner_context["organization"]["id"]
    created = await invite(client, owner_context["token"], email="accepted@example.com")
    token = plaintext_for(created["id"])

    joiner = make_token(subject="user_accepted", email="accepted@example.com")
    accepted = await client.post(
        "/api/v1/memberships/invitations/accept",
        json={"token": token},
        headers={"Authorization": f"Bearer {joiner}"},
    )
    assert accepted.status_code == 201, accepted.text

    assert await run_task(organization_id, created["id"], token) == "already_accepted"
    assert fake_email.sent == []


async def test_the_token_never_reaches_the_database_or_the_logs(
    client: Any,
    owner_context: dict[str, Any],
    fake_email: FakeSystemEmailProvider,
    caplog: Any,
) -> None:
    organization_id = owner_context["organization"]["id"]
    created = await invite(client, owner_context["token"], email="quiet-worker@example.com")
    token = plaintext_for(created["id"])

    with caplog.at_level(logging.DEBUG):
        await run_task(organization_id, created["id"], token)

    # The token must reach exactly one place: the email body. Asserting that it
    # DID get there matters as much as asserting where it did not -- a task that
    # leaked nothing because it sent nothing would otherwise pass this test.
    assert token in fake_email.last.text_body

    captured = "\n".join(record.getMessage() for record in caplog.records)
    assert token not in captured

    engine = owner_engine()
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT * FROM invitations WHERE id = :iid"), {"iid": created["id"]}
            )
            .mappings()
            .one()
        )
    engine.dispose()

    assert token not in str(dict(row))
