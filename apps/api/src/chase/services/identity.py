"""``IdentityService`` -- Clerk JWT verification and the user projection.

This is the most security-critical function we own. Adopting Clerk deleted the
password, session, reset, and lockout surface from this codebase; what it added
is *this*, and the Phase 1 exit criteria require negative-case tests over it,
which is why we verify against JWKS ourselves rather than calling a vendor SDK
(plan, "Python -- later phases").

**All five checks below are mandatory** (API 1.2). None is optional, and the
third is the one most often left out:

1. Signature, against the JWKS key matching the token's ``kid``.
2. ``iss`` equals ``CLERK_ISSUER`` -- rejects tokens from another Clerk instance.
3. ``azp`` is in ``CLERK_AUTHORIZED_PARTIES`` -- **without this, a session token
   minted for any other application on the same Clerk instance verifies
   successfully here.**
4. ``exp`` / ``nbf``, with minimal clock skew.
5. ``sub`` is present -- it maps to ``users.clerk_user_id``.

A JWKS fetch failure fails closed with 401. There is deliberately no code path
in this file that decodes a token without verifying it.

The token carries **no organization and no role**. Both are resolved from our
database on every request: a JWT-embedded role goes stale the instant an owner
demotes someone, and a stale-authorization window on financial data is not
acceptable.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import jwt

from chase.core.clock import utc_now
from chase.core.errors import InvalidTokenError, UserDeactivatedError
from chase.core.logging import get_logger

if TYPE_CHECKING:
    from chase.config import Settings
    from chase.core.jwks import JwksCache
    from chase.models.user import User
    from chase.repositories.users import UserRepository

log = get_logger(__name__)

# Clerk signs session tokens with RS256. Pinning the accepted algorithm list is
# what makes algorithm-confusion attacks structurally impossible: an attacker
# cannot present an HS256 token signed with the public key as its HMAC secret,
# and cannot present `alg: none` at all.
ALLOWED_ALGORITHMS = ("RS256",)


@dataclass(frozen=True, slots=True)
class ClerkClaims:
    """The verified claims. Nothing here is client-controlled once constructed."""

    subject: str
    issuer: str
    authorized_party: str | None
    session_id: str | None
    email: str | None
    email_verified: bool
    name: str
    image_url: str | None
    raw: dict[str, Any]


class IdentityService:
    def __init__(
        self,
        *,
        settings: Settings,
        jwks: JwksCache,
        users: UserRepository | None = None,
    ) -> None:
        self._settings = settings
        self._jwks = jwks
        self._users = users

    # -- Verification ------------------------------------------------------

    async def verify_token(self, token: str) -> ClerkClaims:
        """Verify a Clerk session JWT, or raise ``InvalidTokenError``."""
        header = self._read_header(token)

        algorithm = header.get("alg")
        if algorithm not in ALLOWED_ALGORITHMS:
            log.warning("auth.rejected", reason="algorithm", alg=algorithm)
            raise InvalidTokenError

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            log.warning("auth.rejected", reason="missing_kid")
            raise InvalidTokenError

        # Raises (and therefore 401s) if the key set cannot be fetched. Never
        # falls through to an unverified decode.
        signing_key = await self._jwks.get_signing_key(kid)

        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                key=signing_key.key,
                algorithms=list(ALLOWED_ALGORITHMS),
                issuer=self._settings.clerk_issuer,
                leeway=self._settings.jwt_clock_skew_seconds,
                options={
                    "require": ["exp", "iat", "sub", "iss"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_iss": True,
                    # Clerk session tokens carry no `aud` by default; `azp` is
                    # the party check, and it is enforced explicitly below
                    # rather than left to the library.
                    "verify_aud": False,
                },
            )
        except jwt.ExpiredSignatureError as exc:
            log.info("auth.rejected", reason="expired")
            raise InvalidTokenError from exc
        except jwt.ImmatureSignatureError as exc:
            log.info("auth.rejected", reason="not_yet_valid")
            raise InvalidTokenError from exc
        except jwt.InvalidIssuerError as exc:
            log.warning("auth.rejected", reason="issuer")
            raise InvalidTokenError from exc
        except jwt.InvalidSignatureError as exc:
            log.warning("auth.rejected", reason="signature")
            raise InvalidTokenError from exc
        except jwt.MissingRequiredClaimError as exc:
            log.warning("auth.rejected", reason="missing_claim", claim=exc.claim)
            raise InvalidTokenError from exc
        except jwt.InvalidTokenError as exc:
            log.warning("auth.rejected", reason="invalid", detail=type(exc).__name__)
            raise InvalidTokenError from exc

        self._check_authorized_party(payload)

        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            log.warning("auth.rejected", reason="missing_sub")
            raise InvalidTokenError

        return _claims_from_payload(subject, payload)

    def _read_header(self, token: str) -> dict[str, Any]:
        try:
            header: dict[str, Any] = jwt.get_unverified_header(token)
        except jwt.DecodeError as exc:
            log.info("auth.rejected", reason="malformed")
            raise InvalidTokenError from exc
        return header

    def _check_authorized_party(self, payload: dict[str, Any]) -> None:
        """Check 3 -- the one most often omitted.

        Enforced even when the allowlist is empty in local development, where an
        absent ``azp`` is accepted but a *present, unlisted* one is not. That
        asymmetry keeps local development working against a Clerk dev instance
        without ever teaching the code a "skip this check" branch that could be
        reached in production. Boot-time validation separately refuses to start a
        non-local environment with an empty allowlist (config.py).
        """
        allowed = self._settings.authorized_parties
        azp = payload.get("azp")

        if not allowed:
            if azp is None:
                return
            log.warning("auth.rejected", reason="azp_no_allowlist", azp=azp)
            raise InvalidTokenError

        if azp not in allowed:
            log.warning("auth.rejected", reason="azp", azp=azp)
            raise InvalidTokenError

    # -- Projection --------------------------------------------------------

    async def get_or_create_user(self, claims: ClerkClaims) -> User:
        """Resolve the ``users`` row for a verified caller, creating it if needed.

        The just-in-time half of the two write paths that keep the projection
        current (DATA_MODEL 4.1). The Clerk ``user.created`` webhook can lag a
        first login by seconds, and a brand-new user must not meet a 500 in that
        window.

        This path is deliberately **non-authoritative** about profile data: it
        fills email and name on first insert if the session token carries them,
        and never overwrites an existing row with them. The webhook is the
        authoritative writer; letting a token whose claim set happens to be
        narrower clobber a good row would make the projection worse on every
        request rather than better.
        """
        if self._users is None:
            raise RuntimeError("IdentityService was constructed without a user repository")

        user = await self._users.ensure_from_claims(
            clerk_user_id=claims.subject,
            email=claims.email,
            name=claims.name,
            image_url=claims.image_url,
            email_verified=claims.email_verified,
        )

        # A user Clerk has deleted keeps their row -- audit logs reference it --
        # but must not be able to act.
        if user.deactivated_at is not None:
            log.warning("auth.rejected", reason="deactivated", user_id=str(user.id))
            raise UserDeactivatedError

        user.last_seen_at = utc_now()
        return user


def _claims_from_payload(subject: str, payload: dict[str, Any]) -> ClerkClaims:
    """Read the optional profile claims defensively.

    Clerk's *default* session token carries only identity and session claims; the
    profile claims below appear when the instance's session-token template adds
    them. Both shapes must work: with them, a JIT-created row is complete
    immediately; without them, it is completed by the ``user.created`` webhook
    moments later. Neither shape may raise, because that would turn a dashboard
    setting into a login outage.
    """
    email = payload.get("email")
    first = payload.get("first_name") or ""
    last = payload.get("last_name") or ""
    name = payload.get("name") or f"{first} {last}".strip()

    return ClerkClaims(
        subject=subject,
        issuer=str(payload.get("iss", "")),
        authorized_party=payload.get("azp"),
        session_id=payload.get("sid"),
        email=email if isinstance(email, str) and email else None,
        email_verified=bool(payload.get("email_verified", False)),
        name=name if isinstance(name, str) else "",
        image_url=payload.get("image_url") or payload.get("picture"),
        raw=payload,
    )
