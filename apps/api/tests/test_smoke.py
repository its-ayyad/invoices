"""Proves the fixture stack works before the real suites depend on it."""

from __future__ import annotations

from typing import Any


async def test_health_is_liveness_only(client: Any) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_checks_dependencies(client: Any) -> None:
    response = await client.get("/ready")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["database"]["ok"] is True
    assert body["redis"]["ok"] is True
