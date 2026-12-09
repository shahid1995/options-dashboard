"""Fernet encryption for broker credentials (Phase 10.2B-1).

Provides encrypt/decrypt helpers for broker API keys, secrets, and tokens.
All broker credentials stored in PostgreSQL are encrypted at rest using
Fernet symmetric encryption (AES-128-CBC + HMAC-SHA256).

Versioned ciphertext envelope (SonarCloud python:S2053):

  Legacy values (written before the envelope existed) are bare Fernet token
  strings. Their key is derived from TOKEN_ENCRYPTION_KEY with
  PBKDF2-HMAC-SHA256 (480,000 iterations) and the fixed, non-secret
  derivation salt ``_FIXED_SALT``. That fixed salt is part of the legacy
  algorithm: it is the only reason an existing stored ciphertext can still
  be decrypted, so it is never removed while legacy rows may exist.

  New values use ``v2:<salt>:<token>`` where ``<salt>`` is a fresh
  cryptographically random 16-byte derivation salt per encrypted value,
  rendered as urlsafe base64. The key is derived from the same
  TOKEN_ENCRYPTION_KEY but with that per-ciphertext salt, so two encryptions
  of the same plaintext get independent keys and independent ciphertexts.

  Decryption dispatches on the version prefix: a ``v2`` envelope uses its
  own salt, a bare token uses the legacy fixed salt, and an unknown version
  or a malformed envelope fails closed with ``InvalidToken``. Nothing is
  re-encrypted automatically and no key is rotated: existing rows stay
  readable in place, and a row is only rewritten when its owning code path
  writes it again.

Key rotation:
  Changing TOKEN_ENCRYPTION_KEY invalidates ALL previously encrypted
  ciphertext, legacy and v2 alike. Rotation requires: (1) set the new key,
  (2) re-encrypt every row in broker_connections and broker_tokens, (3)
  deploy. There is no automatic key rotation — TOKEN_ENCRYPTION_KEY is stable
  for the lifetime of the deployment. A per-ciphertext salt changes only the
  derivation input; it does not change the encryption secret or the rotation
  contract above.

Security properties:
  - Tokens are never logged, repr'd, or returned in error messages.
  - The legacy Fernet instance is cached per process (key derivation is
    expensive); v2 derivation results are cached in a bounded LRU keyed by a
    fingerprint of the current secret and the salt, so a key change cannot
    reuse a stale entry and salts cannot be mixed.
  - TOKEN_ENCRYPTION_KEY must be set; empty string raises ValueError.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from collections import OrderedDict

import threading

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

# Module-level cache for the legacy Fernet instance (expensive to derive).
_fernet_instance: Fernet | None = None

# Bounded cache of v2 derivation results. The key includes a fingerprint of
# the current secret, so rotating TOKEN_ENCRYPTION_KEY cannot serve a Fernet
# built from the previous secret, and each salt gets its own entry.
#: How many (secret, salt) derivations to keep. Every v2 ciphertext carries
#: its own salt, so the bound must exceed the number of ACTIVE credentials: a
#: deployment with more tokens than entries evicted the entry each request
#: needed and paid 480,000 PBKDF2 iterations on the event loop every time,
#: even after warm-up (review 4853428050). 256 covers the documented token
#: population with headroom while still bounding memory.
_MAX_DERIVED_KEYS = 256
_derived_key_cache: "OrderedDict[tuple[bytes, bytes], Fernet]" = OrderedDict()
# Review 4810123889: ``encrypt`` mints a salt per call and reaches this cache,
# so under threaded request handling concurrent get/move_to_end/__setitem__/
# popitem could interleave, corrupt the LRU ordering or raise from popitem. A
# lock around the (tiny, bounded) critical section removes the race; the
# expensive PBKDF2 derivation deliberately stays OUTSIDE it.
_derived_key_lock = threading.Lock()

# Fixed salt for legacy key derivation. The TOKEN_ENCRYPTION_KEY is the
# secret; the salt prevents rainbow-table attacks on the derivation itself.
# This salt is NOT a secret and is NOT configurable — it is part of the
# legacy algorithm, not a key-management parameter, and it must keep
# producing the exact key that already-encrypted rows were written with.
_FIXED_SALT = b"strike-nova-10.2b-credential-encryption-v1"

#: Current envelope version. Legacy ciphertexts have no prefix.
_CURRENT_VERSION = "v2"
#: Size in bytes of the random per-ciphertext derivation salt.
_SALT_BYTES = 16
#: PBKDF2 iteration count, shared by legacy and v2 derivation.
_PBKDF2_ITERATIONS = 480_000


def _configured_key() -> str:
    """Return TOKEN_ENCRYPTION_KEY or raise a value-free ValueError."""
    from app.config import settings

    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise ValueError(
            "TOKEN_ENCRYPTION_KEY must be set for broker credential encryption. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    return key


def _derive_fernet(secret: str, salt: bytes) -> Fernet:
    """Derive a Fernet instance from ``secret`` and a derivation ``salt``."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    derived = kdf.derive(secret.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived))


def get_fernet() -> Fernet:
    """Return the legacy Fernet instance derived from TOKEN_ENCRYPTION_KEY.

    The key is derived via PBKDF2-HMAC-SHA256 with 480,000 iterations and the
    fixed legacy salt, then cached for the process lifetime. This is the key
    every unprefixed stored ciphertext was written with.

    Raises
    ------
    ValueError
        If TOKEN_ENCRYPTION_KEY is empty or not set.
    """
    global _fernet_instance
    if _fernet_instance is not None:
        return _fernet_instance

    _fernet_instance = _derive_fernet(_configured_key(), _FIXED_SALT)
    return _fernet_instance


def _envelope_fernet(salt: bytes) -> Fernet:
    """Return the Fernet for one v2 salt, bounded-cached per (secret, salt)."""
    secret = _configured_key()
    secret_fingerprint = hashlib.sha256(secret.encode("utf-8")).digest()[:16]
    cache_key = (secret_fingerprint, salt)
    with _derived_key_lock:
        cached = _derived_key_cache.get(cache_key)
        if cached is not None:
            _derived_key_cache.move_to_end(cache_key)
            return cached

    fernet = _derive_fernet(secret, salt)
    with _derived_key_lock:
        _derived_key_cache[cache_key] = fernet
        while len(_derived_key_cache) > _MAX_DERIVED_KEYS:
            _derived_key_cache.popitem(last=False)
    return fernet


def _encode_salt(salt: bytes) -> str:
    return base64.urlsafe_b64encode(salt).decode("ascii")


def _decode_salt(encoded: str) -> bytes:
    """Decode a v2 salt, refusing anything that is not exactly 16 bytes.

    The error message deliberately contains none of the input.
    """
    try:
        salt = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except (binascii.Error, UnicodeEncodeError, ValueError):
        raise InvalidToken("malformed credential ciphertext envelope") from None
    if len(salt) != _SALT_BYTES:
        raise InvalidToken("malformed credential ciphertext envelope")
    return salt


def encrypt(plaintext: str) -> str:
    """Encrypt a string value into a versioned, independently salted envelope.

    Parameters
    ----------
    plaintext : str
        The value to encrypt (e.g. an API key or access token).

    Returns
    -------
    str
        ``v2:<base64url salt>:<fernet token>``, safe for a TEXT column.
    """
    salt = secrets.token_bytes(_SALT_BYTES)
    token = _envelope_fernet(salt).encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"{_CURRENT_VERSION}:{_encode_salt(salt)}:{token}"


def decrypt(encrypted: str) -> str:
    """Decrypt a legacy token or a versioned envelope.

    Parameters
    ----------
    encrypted : str
        A bare Fernet token (legacy) or a ``v2:<salt>:<token>`` envelope.

    Returns
    -------
    str
        The decrypted plaintext.

    Raises
    ------
    cryptography.fernet.InvalidToken
        If the token is corrupted, was encrypted with a different key, uses
        an unsupported envelope version, or is malformed. Error messages
        never carry the input, a salt or any derived key material.
    """
    version, separator, remainder = encrypted.partition(":")
    if separator and version.startswith("v") and version[1:].isdigit():
        if version != _CURRENT_VERSION:
            raise InvalidToken("unsupported credential ciphertext version")
        salt_text, salt_separator, token = remainder.partition(":")
        if not salt_separator or not token:
            raise InvalidToken("malformed credential ciphertext envelope")
        fernet = _envelope_fernet(_decode_salt(salt_text))
        return fernet.decrypt(token.encode("utf-8")).decode("utf-8")

    # Legacy format: a bare Fernet token derived with the fixed salt.
    return get_fernet().decrypt(encrypted.encode("utf-8")).decode("utf-8")


async def decrypt_in_thread(encrypted: str) -> str:
    """Decrypt off the event loop (review 4853428050).

    A cold-cache decrypt pays 480,000 PBKDF2 iterations. Calling
    :func:`decrypt` from an ``async def`` handler blocks the loop for that
    whole derivation, stalling every other request. Async callers await
    this instead; the derivation (and its cache lookup) runs in a worker
    thread. Synchronous callers keep using :func:`decrypt` unchanged.
    """
    import asyncio

    return await asyncio.to_thread(decrypt, encrypted)


async def encrypt_in_thread(plaintext: str) -> str:
    """Encrypt off the event loop; see :func:`decrypt_in_thread`."""
    import asyncio

    return await asyncio.to_thread(encrypt, plaintext)
