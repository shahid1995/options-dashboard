"""Fernet encryption for broker credentials (Phase 10.2B-1).

Provides encrypt/decrypt helpers for broker API keys, secrets, and tokens.
All broker credentials stored in PostgreSQL are encrypted at rest using
Fernet symmetric encryption (AES-128-CBC + HMAC-SHA256).

Key derivation (v2, current)
  Every newly encrypted value generates a fresh, cryptographically random
  per-message salt (16 bytes, ``secrets.token_bytes``). The Fernet key is
  derived with PBKDF2-HMAC-SHA256 (480,000 iterations) from
  TOKEN_ENCRYPTION_KEY and that salt, and the salt is stored alongside the
  ciphertext in a versioned envelope::

      snenc:v2:<urlsafe-b64 salt>:<fernet token>

  A unique salt per message removes the precomputed-derivation (rainbow
  table) weakness of a fixed salt: two encryptions of the same secret never
  share a derived key.

Backward compatibility (legacy v1)
  Existing rows hold bare Fernet tokens encrypted with a key derived from
  TOKEN_ENCRYPTION_KEY and the historical fixed salt (_FIXED_SALT). Decryption
  still accepts that format so no stored broker credential becomes unreadable
  and no database migration is required. Legacy tokens are re-encrypted into
  the v2 envelope the next time the credential is written.

Key rotation
  TOKEN_ENCRYPTION_PREVIOUS_KEYS holds retired keys. Preferred form is a JSON
  array of exact key strings (``'["old,key", " old "]'``); a legacy
  comma-separated string is still accepted (it cannot express a key containing
  a comma or significant surrounding whitespace). Both decrypt paths try the
  current key first, then each previous key, so a key can be rotated by moving
  the old value into TOKEN_ENCRYPTION_PREVIOUS_KEYS and setting the new
  TOKEN_ENCRYPTION_KEY. Malformed configuration raises ValueError (fail closed).
  Re-encrypt rows to complete the rotation and then drop the retired key.

Security properties:
  - Tokens are never logged, repr'd, or returned in error messages.
  - Derived Fernet instances are cached per process (derivation is expensive).
  - TOKEN_ENCRYPTION_KEY must be set; empty string raises ValueError.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

logger = logging.getLogger(__name__)

# Module-level cache for the Fernet instance (expensive to derive).
_fernet_instance: Fernet | None = None

# Fixed salt used by the historical (v1) format. Decryption only — new
# ciphertext never uses it. Kept so existing rows remain readable.
_FIXED_SALT = b"strike-nova-10.2b-credential-encryption-v1"

# Versioned envelope constants (v2 format).
ENVELOPE_PREFIX = "snenc:v2:"
_SALT_BYTES = 16
_PBKDF2_ITERATIONS = 480_000
_DERIVED_KEY_BYTES = 32


def _require_key() -> str:
    """Return TOKEN_ENCRYPTION_KEY or raise ValueError when unset."""
    from app.config import settings

    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise ValueError(
            "TOKEN_ENCRYPTION_KEY must be set for broker credential encryption. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    return key


def _derive_key(key: str, salt: bytes) -> bytes:
    """Derive a 32-byte Fernet key from *key* and *salt* via PBKDF2-HMAC-SHA256."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=_DERIVED_KEY_BYTES,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    derived = kdf.derive(key.encode("utf-8"))
    return base64.urlsafe_b64encode(derived)


@lru_cache(maxsize=64)
def _cached_fernet(key: str, salt: bytes) -> Fernet:
    """Return a cached Fernet for (key, salt). Bounded cache; key is never logged."""
    return Fernet(_derive_key(key, salt))


def _previous_keys() -> list[str]:
    """Return retired encryption keys from TOKEN_ENCRYPTION_PREVIOUS_KEYS.

    Two accepted forms, in this order:

    - JSON array (preferred, exact): ``'["old,key", " old-key ", "k3"]'``.
      Each element is used verbatim — no trimming, no splitting — so a retired
      key containing a comma or meaningful leading/trailing whitespace stays
      exactly as it was when it encrypted the ciphertext.
    - Legacy comma-separated string (``"old-key,older-key"``). Kept for
      backward compatibility; this form cannot represent a key containing a
      comma or leading/trailing whitespace (documented limitation in
      SECURITY.md).

    Malformed configuration fails closed with ``ValueError`` rather than
    silently skipping entries or falling back to an unintended key.
    """
    from app.config import settings

    raw = getattr(settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        # Already a sequence (e.g. set programmatically or from a JSON provider).
        return _validate_previous_keys(raw)
    if not isinstance(raw, str):
        raise ValueError("TOKEN_ENCRYPTION_PREVIOUS_KEYS must be a string")

    stripped = raw.strip()
    if not stripped:
        return []

    if stripped.startswith(("[", "{")):
        # JSON form. Only a JSON array of key strings is valid.
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "TOKEN_ENCRYPTION_PREVIOUS_KEYS looks like JSON but is not valid JSON"
            ) from exc
        if not isinstance(parsed, list):
            raise ValueError("TOKEN_ENCRYPTION_PREVIOUS_KEYS JSON form must be an array of keys")
        return _validate_previous_keys(parsed)

    # Legacy comma-separated form. Trim whitespace around each entry (historical
    # behaviour) and reject empty entries rather than silently dropping them.
    keys: list[str] = []
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            raise ValueError(
                "TOKEN_ENCRYPTION_PREVIOUS_KEYS has an empty entry; remove the stray comma "
                "or use the JSON array form for exact values"
            )
        keys.append(entry)
    return keys


def _validate_previous_keys(values) -> list[str]:
    """Validate a sequence of previous keys, preserving each value exactly."""
    keys: list[str] = []
    for index, entry in enumerate(values):
        if not isinstance(entry, str):
            raise ValueError(
                f"TOKEN_ENCRYPTION_PREVIOUS_KEYS entry {index} must be a string"
            )
        if not entry:
            raise ValueError(f"TOKEN_ENCRYPTION_PREVIOUS_KEYS entry {index} is empty")
        keys.append(entry)
    return keys


def _candidate_keys() -> list[str]:
    """Current key first, then any retired keys (rotation compatibility)."""
    return [_require_key(), *_previous_keys()]


def get_fernet() -> Fernet:
    """Return the legacy (v1) Fernet instance derived from TOKEN_ENCRYPTION_KEY.

    Uses the historical fixed salt so previously stored ciphertext remains
    decryptable. New ciphertext is written with the versioned per-message-salt
    envelope by :func:`encrypt`.

    Raises
    ------
    ValueError
        If TOKEN_ENCRYPTION_KEY is empty or not set.
    """
    global _fernet_instance  # pylint: disable=global-statement  # process-wide Fernet cache (derivation is expensive); reset by tests
    if _fernet_instance is not None:
        return _fernet_instance

    key = _require_key()
    _fernet_instance = _cached_fernet(key, _FIXED_SALT)
    return _fernet_instance


def encrypt(plaintext: str) -> str:
    """Encrypt a string value. Returns a versioned envelope as a UTF-8 string.

    A new random salt is generated for every call, so separate encryptions of
    the same plaintext never derive the same key.

    Parameters
    ----------
    plaintext : str
        The value to encrypt (e.g. an API key or access token).

    Returns
    -------
    str
        ``snenc:v2:<salt>:<token>``, safe for storage in a TEXT column.

    Raises
    ------
    ValueError
        If TOKEN_ENCRYPTION_KEY is empty or not set.
    """
    key = _require_key()
    salt = secrets.token_bytes(_SALT_BYTES)
    fernet = _cached_fernet(key, salt)
    token = fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    return f"{ENVELOPE_PREFIX}{salt_b64}:{token}"


def _decrypt_envelope(encrypted: str, keys: list[str]) -> str:
    """Decrypt an ``snenc:v2:`` envelope, trying each candidate key in order."""
    body = encrypted[len(ENVELOPE_PREFIX):]
    salt_b64, sep, token = body.partition(":")
    if not sep or not salt_b64 or not token:
        raise InvalidToken("malformed encryption envelope")

    try:
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise InvalidToken("malformed encryption envelope") from exc
    if len(salt) != _SALT_BYTES:
        raise InvalidToken("malformed encryption envelope")

    for key in keys:
        try:
            return _cached_fernet(key, salt).decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken:
            continue
    raise InvalidToken("envelope could not be decrypted with any configured key")


def _decrypt_legacy(encrypted: str, keys: list[str]) -> str:
    """Decrypt a bare v1 Fernet token (fixed-salt derivation), trying each key."""
    raw = encrypted.encode("utf-8")
    for key in keys:
        try:
            return _cached_fernet(key, _FIXED_SALT).decrypt(raw).decode("utf-8")
        except InvalidToken:
            continue
    raise InvalidToken("token could not be decrypted with any configured key")


def decrypt(encrypted: str) -> str:
    """Decrypt a stored credential, supporting both v2 and legacy v1 formats.

    Parameters
    ----------
    encrypted : str
        A versioned envelope (``snenc:v2:...``) or a legacy bare Fernet token.

    Returns
    -------
    str
        The decrypted plaintext.

    Raises
    ------
    cryptography.fernet.InvalidToken
        If the ciphertext is corrupted, malformed, or no configured key
        (current or previous) can decrypt it.
    ValueError
        If TOKEN_ENCRYPTION_KEY is empty or not set.
    """
    if not isinstance(encrypted, str) or not encrypted:
        raise InvalidToken("empty ciphertext")
    keys = _candidate_keys()
    if encrypted.startswith(ENVELOPE_PREFIX):
        return _decrypt_envelope(encrypted, keys)
    return _decrypt_legacy(encrypted, keys)
