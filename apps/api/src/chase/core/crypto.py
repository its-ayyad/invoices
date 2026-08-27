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


# ---------------------------------------------------------------------------
# Provider token encryption (SECURITY 4)
# ---------------------------------------------------------------------------
#
# QuickBooks access and refresh tokens are stored as AES-256-GCM ciphertext in
# BYTEA columns, never as TEXT. The encryption key lives outside the database,
# so a database dump on its own yields no usable provider access -- that
# separation is the entire point of risk R22.
#
# GCM rather than CBC because it is authenticated: tampering with a stored
# ciphertext fails decryption rather than silently yielding different bytes.

NONCE_BYTES = 12  # 96 bits -- the size AES-GCM is specified and optimised for.


def encrypt_token(plaintext: str, key: bytes, aad: bytes) -> bytes:
    """Encrypt a provider token. Returns ``nonce || ciphertext || tag``.

    ``aad`` (additional authenticated data) is not encrypted but IS
    authenticated: decryption fails unless the caller supplies the identical
    value. We bind it to ``{organization_id, provider, connection_id}``, which
    means a token row copied into another tenant's connection -- by a bug, a bad
    migration, or an attacker with write access -- **fails to decrypt** rather
    than working. Tenant isolation, enforced by cryptography rather than by a
    WHERE clause.

    A fresh random nonce per call is mandatory: reusing a nonce under the same
    key is the one mistake that breaks GCM catastrophically, leaking the
    authentication key rather than merely one message.
    """
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(key) != 32:
        raise ValueError(f"AES-256 requires a 32-byte key, got {len(key)}")

    nonce = secrets.token_bytes(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return nonce + ciphertext


def decrypt_token(blob: bytes, key: bytes, aad: bytes) -> str:
    """Reverse of :func:`encrypt_token`. Raises on tampering or wrong ``aad``."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(key) != 32:
        raise ValueError(f"AES-256 requires a 32-byte key, got {len(key)}")
    if len(blob) <= NONCE_BYTES:
        raise ValueError("ciphertext is too short to contain a nonce")

    nonce, ciphertext = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    return AESGCM(key).decrypt(nonce, ciphertext, aad).decode("utf-8")


def token_aad(organization_id: object, provider: object, connection_id: object) -> bytes:
    """The binding that makes a stolen or misplaced ciphertext useless.

    Built from stable identifiers only. Anything mutable in here would make
    previously-written ciphertext undecryptable the moment it changed.
    """
    return f"{organization_id}|{provider}|{connection_id}".encode()
