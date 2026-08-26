"""Invitation tokens, and the rules that keep them safe (SECURITY 4).

An invitation token is a bearer credential that grants entry to an organization
holding another company's receivables. Three properties are non-negotiable:

* **256 bits of entropy** from ``secrets``, so guessing is not a strategy.
* **Hashed at rest.** The database stores SHA-256 of the token, never the token.
  A database dump therefore contains no usable invitation links.
* **The plaintext exists exactly once**, in the return value of ``new_invitation_token``,
  on its way into an email. It is never logged, never stored, and never returned
  by any read endpoint -- a Phase 1 exit criterion asserts this with a log-capture
  test.

SHA-256 rather than a password hash is correct *here* and would be wrong for a
password: the input already has 256 bits of entropy, so there is no dictionary to
slow down, and the lookup happens on a request path where bcrypt's cost would be
a denial-of-service lever pointed at ourselves.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

TOKEN_BYTES = 32  # 256 bits


class InvitationToken:
    """A plaintext token paired with the hash that will be persisted.

    Deliberately not a dataclass and deliberately without ``__repr__``: an
    accidental ``log.info("invite", token=tok)`` or an f-string in an exception
    would otherwise leak the plaintext into a sink. Printing this object shows
    the class name and nothing else.
    """

    __slots__ = ("_plaintext", "hash")

    def __init__(self, plaintext: str, token_hash: str) -> None:
        self._plaintext = plaintext
        self.hash = token_hash

    @property
    def plaintext(self) -> str:
        """Read exactly once, when composing the invitation email."""
        return self._plaintext

    def __repr__(self) -> str:
        return f"<InvitationToken hash=...{self.hash[-6:]}>"

    __str__ = __repr__


def new_invitation_token() -> InvitationToken:
    plaintext = secrets.token_urlsafe(TOKEN_BYTES)
    return InvitationToken(plaintext, hash_token(plaintext))


def hash_token(plaintext: str) -> str:
    """The value stored in ``invitations.token_hash``."""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def tokens_match(plaintext: str, token_hash: str) -> bool:
    """Constant-time comparison.

    The lookup is by hash and the hash is unique-indexed, so a timing signal here
    is close to worthless -- but ``compare_digest`` costs nothing and removes the
    need to reason about it.
    """
    return hmac.compare_digest(hash_token(plaintext), token_hash)
