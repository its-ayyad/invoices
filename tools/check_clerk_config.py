"""Preflight the Clerk configuration before opening a browser.

    uv run --project apps/api python tools/check_clerk_config.py

Every check here corresponds to a way the sign-in flow fails *silently or
confusingly*. A wrong `CLERK_ISSUER` produces a 401 with no explanation on the
first authenticated request; an `azp` allowlist that omits the web origin
produces the same 401 for a completely different reason. Both are minutes of
staring at a network tab, and both are one comparison to detect.

Prints no secret values -- only whether they are present and well-formed.
"""

from __future__ import annotations

import base64
from urllib.error import URLError
from urllib.request import urlopen

from chase.config import get_settings

OK = "  ok   "
BAD = " FAIL  "
WARN = " warn  "


def decode_publishable_key(key: str) -> str | None:
    """A Clerk publishable key encodes its Frontend API host.

    The format is ``pk_(test|live)_<base64 of "host$">``. That makes the issuer
    derivable from a value you already have, rather than a second thing to find
    and get right -- and it makes a mismatch between the two detectable, which
    is the whole point of this script.
    """
    parts = key.split("_", 2)
    if len(parts) != 3 or parts[0] != "pk":
        return None
    body = parts[2]
    body += "=" * (-len(body) % 4)
    try:
        decoded = base64.b64decode(body).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return decoded.rstrip("$") or None


def main() -> int:
    settings = get_settings()
    failures = 0

    def report(status: str, message: str) -> None:
        nonlocal failures
        if status is BAD:
            failures += 1
        print(f"[{status}] {message}")

    print("Clerk configuration\n")

    publishable = settings.clerk_publishable_key
    secret = settings.clerk_secret_key.get_secret_value()
    webhook = settings.clerk_webhook_secret.get_secret_value()

    # --- 1. The four values are present and shaped correctly ---------------
    if not publishable:
        report(BAD, "CLERK_PUBLISHABLE_KEY is empty")
    elif not publishable.startswith(("pk_test_", "pk_live_")):
        report(BAD, "CLERK_PUBLISHABLE_KEY should start with pk_test_ or pk_live_")
    else:
        report(OK, f"CLERK_PUBLISHABLE_KEY present ({publishable[:8]}...)")

    if not secret:
        report(BAD, "CLERK_SECRET_KEY is empty")
    elif not secret.startswith(("sk_test_", "sk_live_")):
        report(BAD, "CLERK_SECRET_KEY should start with sk_test_ or sk_live_")
    elif secret.startswith("sk_live_") and settings.is_local:
        report(BAD, "a LIVE secret key is configured in a local environment")
    else:
        report(OK, f"CLERK_SECRET_KEY present ({secret[:8]}...)")

    if not webhook:
        report(
            WARN,
            "CLERK_WEBHOOK_SECRET is empty -- signup and org creation still work, "
            "but the user projection will carry no email until it is set "
            "(invitations cannot be accepted without one)",
        )
    elif not webhook.startswith("whsec_"):
        report(BAD, "CLERK_WEBHOOK_SECRET should start with whsec_")
    else:
        report(OK, "CLERK_WEBHOOK_SECRET present (whsec_...)")

    # --- 2. The issuer agrees with the publishable key ---------------------
    if not settings.clerk_issuer:
        report(BAD, "CLERK_ISSUER is empty")
    elif not settings.clerk_issuer.startswith("https://"):
        report(BAD, f"CLERK_ISSUER must be https, got {settings.clerk_issuer!r}")
    else:
        report(OK, f"CLERK_ISSUER = {settings.clerk_issuer}")

    host = decode_publishable_key(publishable) if publishable else None
    if host is not None:
        expected = f"https://{host}"
        if settings.clerk_issuer != expected:
            report(
                BAD,
                "CLERK_ISSUER does not match the publishable key.\n"
                f"          expected: {expected}\n"
                f"          found:    {settings.clerk_issuer or '(empty)'}",
            )
        else:
            report(OK, "CLERK_ISSUER matches the publishable key")

    # --- 2b. A stale CLERK_JWKS_URL silently overrides the issuer ----------
    #
    # `Settings.jwks_url` returns CLERK_JWKS_URL when it is non-empty and only
    # falls back to deriving it from the issuer when it is blank. A leftover
    # value from `.env.example` therefore points key lookup at a different Clerk
    # instance entirely, while CLERK_ISSUER looks perfectly correct -- so the
    # signature check fails and the 401 names nothing that is actually wrong.
    if settings.clerk_jwks_url:
        derived = settings.clerk_issuer.rstrip("/") + "/.well-known/jwks.json"
        if settings.clerk_jwks_url != derived:
            report(
                BAD,
                "CLERK_JWKS_URL is set and does NOT match CLERK_ISSUER. It "
                "overrides the issuer, so keys are fetched from the wrong "
                "instance.\n"
                f"          set to:  {settings.clerk_jwks_url}\n"
                f"          derived: {derived}\n"
                "          Fix: leave CLERK_JWKS_URL empty so it is derived.",
            )
        else:
            report(OK, "CLERK_JWKS_URL agrees with CLERK_ISSUER")

    # --- 3. The azp allowlist covers the web origin ------------------------
    parties = settings.authorized_parties
    if not parties:
        report(
            BAD if not settings.is_local else WARN,
            "CLERK_AUTHORIZED_PARTIES is empty -- a token minted for ANY other "
            "application on this Clerk instance would be accepted",
        )
    elif settings.app_url.rstrip("/") not in [p.rstrip("/") for p in parties]:
        report(
            BAD,
            f"APP_URL ({settings.app_url}) is not in CLERK_AUTHORIZED_PARTIES "
            f"({', '.join(parties)}) -- every request will 401 on the azp check",
        )
    else:
        report(OK, f"CLERK_AUTHORIZED_PARTIES = {', '.join(parties)}")

    # --- 4. The JWKS endpoint is actually reachable and usable -------------
    if settings.clerk_issuer:
        url = settings.jwks_url
        try:
            with urlopen(url, timeout=8) as response:
                import json

                payload = json.load(response)
            keys = payload.get("keys", [])
            if keys:
                report(OK, f"JWKS reachable at {url} ({len(keys)} key(s))")
            else:
                report(BAD, f"JWKS at {url} returned no keys")
        except (URLError, ValueError, OSError) as exc:
            report(BAD, f"JWKS unreachable at {url}: {exc}")

    print()
    if failures:
        print(f"{failures} problem(s) to fix before signing in.")
        return 1
    print("Clerk configuration looks good.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
