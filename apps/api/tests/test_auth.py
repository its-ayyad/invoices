"""Clerk JWT verification -- the negative cases (Phase 1 exit criteria).

Each of the five mandatory checks in API 1.2 gets a test that would pass if the
check were deleted, which is the only kind of test that proves a check exists.

The most important one is ``test_token_from_another_application_is_rejected``:
without the ``azp`` check, that token verifies perfectly. Its signature is valid,
its issuer is right, it is unexpired, and it was minted by the same Clerk
instance -- for a different application. Every other check passes it.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.conftest import TEST_AUTHORIZED_PARTY, TEST_ISSUER, auth


async def test_valid_token_is_accepted(client: Any, make_token: Any, planted_jwks: None) -> None:
    response = await client.get("/api/v1/me", headers=auth(make_token()))
    assert response.status_code == 200, response.text
    assert response.json()["organization"] is None


async def test_missing_authorization_header_is_401(client: Any) -> None:
    response = await client.get("/api/v1/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


@pytest.mark.parametrize(
    "header",
    ["", "Bearer", "Bearer   ", "Basic abc123", "token abc123"],
)
async def test_malformed_authorization_header_is_401(client: Any, header: str) -> None:
    response = await client.get("/api/v1/me", headers={"Authorization": header})
    assert response.status_code == 401


async def test_wrong_issuer_is_rejected(client: Any, make_token: Any, planted_jwks: None) -> None:
    """A token from a different Clerk instance entirely."""
    token = make_token(issuer="https://someone-elses-instance.clerk.accounts.dev")
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


async def test_token_from_another_application_is_rejected(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """THE check that is most often omitted (API 1.2).

    Correct issuer, valid signature from the real key, unexpired -- and minted
    for a different application on the same Clerk instance. Only ``azp``
    distinguishes it from a legitimate token.
    """
    token = make_token(azp="https://other-app.example.com")
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


async def test_missing_azp_is_rejected_when_allowlist_is_configured(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    token = make_token(azp=None)
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401


async def test_expired_token_is_rejected(client: Any, make_token: Any, planted_jwks: None) -> None:
    token = make_token(expires_in=-60)
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401


async def test_not_yet_valid_token_is_rejected(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """``nbf`` well beyond the configured clock skew."""
    token = make_token(not_before_offset=3600)
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401


async def test_bad_signature_is_rejected(client: Any, make_token: Any, planted_jwks: None) -> None:
    """Signed by an attacker's key, presented with the real ``kid``."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = make_token(key=attacker_key)
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


async def test_unknown_kid_is_rejected(
    client: Any, make_token: Any, planted_jwks: None, app: Any
) -> None:
    """An unknown ``kid`` triggers at most one refetch, then fails closed."""
    fetches = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fetches
        fetches += 1
        return httpx.Response(200, json={"keys": []})

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    token = make_token(kid="kid-that-does-not-exist")
    response = await client.get("/api/v1/me", headers=auth(token))

    assert response.status_code == 401
    assert fetches == 1, "an unknown kid must trigger exactly one refetch"


async def test_forged_kid_flood_does_not_amplify_against_clerk(
    client: Any, make_token: Any, planted_jwks: None, app: Any
) -> None:
    """The refetch is rate-limited, so we do not DDoS Clerk on an attacker's behalf.

    Twenty tokens with twenty different unknown ``kid`` values must not become
    twenty outbound requests. All twenty still fail closed.
    """
    fetches = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fetches
        fetches += 1
        return httpx.Response(200, json={"keys": []})

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    for index in range(20):
        response = await client.get("/api/v1/me", headers=auth(make_token(kid=f"forged-{index}")))
        assert response.status_code == 401

    assert fetches == 1, f"expected the refetch lock to hold; made {fetches} fetches"


async def test_jwks_unavailable_fails_closed(client: Any, make_token: Any, app: Any) -> None:
    """**Must be 401, never a fall-through to unverified decoding.**

    No key set is planted, and the fetch fails. The single most dangerous
    "helpful" fallback available in a JWT implementation is to decode anyway.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("clerk is unreachable")

    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    response = await client.get("/api/v1/me", headers=auth(make_token()))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_TOKEN"


async def test_algorithm_none_is_rejected(client: Any, planted_jwks: None) -> None:
    """``alg: none`` -- the oldest JWT attack there is."""
    import jwt

    token = jwt.encode(
        {"sub": "user_attacker", "iss": TEST_ISSUER, "azp": TEST_AUTHORIZED_PARTY},
        key="",
        algorithm="none",
        headers={"kid": "test-key-1"},
    )
    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401


async def test_hs256_signed_with_public_key_is_rejected(
    client: Any, planted_jwks: None, jwks_document: dict[str, Any]
) -> None:
    """Algorithm confusion: HMAC a token using the RSA public key as the secret.

    Rejected because the accepted algorithm list is pinned to RS256, not because
    the signature happens not to match.

    The token is assembled by hand rather than with ``jwt.encode``: PyJWT refuses
    to use an asymmetric key as an HMAC secret, so the library will not build
    this token for us. An attacker has no such scruples, which is exactly why the
    server side must not rely on the client library's good manners.
    """
    import base64
    import hashlib
    import hmac
    import json
    from datetime import UTC, datetime, timedelta

    from cryptography.hazmat.primitives import serialization
    from jwt.algorithms import RSAAlgorithm

    public_key = RSAAlgorithm.from_jwk(json.dumps(jwks_document["keys"][0]))
    public_pem = public_key.public_bytes(  # type: ignore[union-attr]
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    def b64(raw: bytes) -> bytes:
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    now = datetime.now(UTC)
    header = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "test-key-1"}).encode())
    payload = b64(
        json.dumps(
            {
                "sub": "user_attacker",
                "iss": TEST_ISSUER,
                "azp": TEST_AUTHORIZED_PARTY,
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(hours=1)).timestamp()),
            }
        ).encode()
    )
    signing_input = header + b"." + payload
    signature = b64(hmac.new(public_pem, signing_input, hashlib.sha256).digest())
    token = (signing_input + b"." + signature).decode()

    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 401


async def test_deactivated_user_is_refused(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """A user Clerk deleted keeps their row -- audit logs reference it -- but
    must not be able to act."""
    from sqlalchemy import create_engine, text

    token = make_token(subject="user_to_deactivate", email="gone@example.com")
    assert (await client.get("/api/v1/me", headers=auth(token))).status_code == 200

    engine = create_engine(
        "postgresql+psycopg://chase:chase@localhost:5432/chase_test",
        isolation_level="AUTOCOMMIT",
    )
    with engine.connect() as connection:
        connection.execute(
            text("UPDATE users SET deactivated_at = now() WHERE clerk_user_id = :cid"),
            {"cid": "user_to_deactivate"},
        )
    engine.dispose()

    response = await client.get("/api/v1/me", headers=auth(token))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "USER_DEACTIVATED"


async def test_just_in_time_upsert_creates_the_projection(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    """First authenticated request from a user whose webhook has not arrived.

    Must succeed, not 500 -- the webhook can lag a first login by seconds
    (DATA_MODEL 4.1).
    """
    token = make_token(subject="user_brand_new", email="brand.new@example.com")
    response = await client.get("/api/v1/me", headers=auth(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["email"] == "brand.new@example.com"
    assert body["organization"] is None
    assert body["onboarding"]["organization_created"] is False


async def test_repeated_requests_converge_on_one_row(
    client: Any, make_token: Any, planted_jwks: None
) -> None:
    from sqlalchemy import create_engine, text

    token = make_token(subject="user_repeat", email="repeat@example.com")
    for _ in range(3):
        assert (await client.get("/api/v1/me", headers=auth(token))).status_code == 200

    engine = create_engine("postgresql+psycopg://chase:chase@localhost:5432/chase_test")
    with engine.connect() as connection:
        count = connection.execute(
            text("SELECT count(*) FROM users WHERE clerk_user_id = :cid"),
            {"cid": "user_repeat"},
        ).scalar_one()
    engine.dispose()

    assert count == 1
