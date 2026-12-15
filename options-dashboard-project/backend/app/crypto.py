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
  or a malformed envelope fails closed with ``InvalidToken``. ``decrypt``
  does not rewrite values, so old rows stay readable in place and a row is
  only rewritten when its owning code path writes it again. The
  ``app.tools.rotate_token_encryption_key`` job rewrites every stored value
  explicitly; ``decrypt`` itself never writes.

Key rotation:
  Rotation to a new TOKEN_ENCRYPTION_KEY is a supported, multi-step
  procedure, not a bare key swap. During the transition window the
  deployment sets TOKEN_ENCRYPTION_KEY to the new key and
  TOKEN_ENCRYPTION_KEY_PREVIOUS to a comma-separated list containing the
  old key(s). ``decrypt`` then accepts values written under the new key
  and under each listed previous key (legacy and v2 alike), while every
  new ``encrypt`` uses only the new key. The rotation job
  (``app.tools.rotate_token_encryption_key``) then re-encrypts every
  stored value under the new key and verifies each one; only when it
  reports no stale values may an operator clear
  TOKEN_ENCRYPTION_KEY_PREVIOUS. Removing a previous key while values
  written under it still exist makes those values unreadable, exactly as
  before; the job's zero-stale report is the guard that prevents that.
  Performance during the window: reading a value written under a previous
  key first pays a failed current-key derivation (PBKDF2-HMAC-SHA256,
  480,000 iterations; legacy derivations are cached per key, each v2 salt
  is derived once and held in the bounded cache) before the previous-key
  derivation succeeds, so stale-row reads are slower while previous keys
  are configured. Run the rotation job promptly after configuring the
  previous key so the window (and its per-read penalty) stays short.
  OAuth state signing keys are derived the same way, so a state signed
  under the previous key stays *cryptographically verifiable* during
  the window and expires within its normal 10-minute lifetime. That is
  NOT the same as an in-flight login surviving: ``_pending_states`` in
  ``app.services.token_store`` is process-local and is empty after a
  restart, so a callback whose state was issued before the restart is
  still rejected by the pending-state (CSRF/replay) check even though
  its HMAC signature verifies and it is within TTL. Signature
  verification proves integrity; the pending entry proves this process
  initiated the flow. The user simply starts OAuth again. Do not
  persist pending states to work around this without a full design.
  A per-ciphertext salt changes only the derivation
  input; it does not change the encryption secret.

  TOKEN_ENCRYPTION_KEY_PREVIOUS accepts two forms (see
  :func:`_parse_previous_keys`): the legacy comma-separated list for
  ordinary URL-safe keys (entries stripped, as before), and a JSON
  array of strings whose entries are used EXACTLY as written
  (leading/trailing whitespace and commas inside a key preserved).
  Any structured-looking
  value (leading ``[`` or ``{``) that is not a valid JSON array of
  strings — including a JSON object — fails closed with a value-free
  error and is never reinterpreted as comma-separated. Only genuinely
  identical values are deduplicated; the current key always takes
  precedence and is used alone for ``encrypt``.

  Rollback and the compromised-key rule: if the previous key was
  exposed, it is compromised and must NEVER again be configured as
  TOKEN_ENCRYPTION_KEY (the current, encrypting key). Application
  rollback after a rotation is always FORWARD to a fresh fallback key:
  configure the fallback as current, list every key that may still
  encrypt stored values (compromised key included, decrypt-only) as
  previous, and run the rotation job until it exits 0. The full
  procedure, including interruption recovery, session handling, and
  the point after which downgrade to an older single-key build is
  prohibited, is documented in app/tools/rotate_token_encryption_key.py.
  A previous key leaves the list only after the job exits 0 with that
  key still listed and no running instance can write under it.

Security properties:
  - Tokens are never logged, repr'd, or returned in error messages.
  - Day-35 compatibility: ``get_fernet()`` and the cached ``_fernet_instance``
    are preserved and still return the legacy Fernet for the current key;
    tests that reset ``_fernet_instance`` keep working unchanged.
  - The legacy Fernet instance is cached per process (key derivation is
    expensive); v2 derivation results are cached in a bounded LRU keyed by a
    fingerprint of the secret and the salt, so a key change cannot
    reuse a stale entry and salts cannot be mixed. Previous-key entries
    share the same bounded cache. Cached Fernet objects hold derived key
    material only, never a secret string, and never enter an error.
  - TOKEN_ENCRYPTION_KEY must be set; empty string raises ValueError.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import hashlib
import hmac
import secrets
from collections import OrderedDict

import threading

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

logger = logging.getLogger(__name__)

# Module-level cache for the legacy Fernet instance (expensive to derive).
_fernet_instance: Fernet | None = None

# Bounded cache of v2 derivation results. The cache key is a keyed
# fingerprint (HMAC under a process-random salt) of the secret plus
# the derivation salt, so rotating TOKEN_ENCRYPTION_KEY cannot serve
# a Fernet built from the previous secret, each salt gets its own
# entry, and no offline-brute-forceable digest of the secret is
# retained: the HMAC salting key is random per process and never
# stored next to the keys it protects. Cached Fernet objects hold
# derived key material only, never a secret string, and never enter
# an error.
#: How many (secret, salt) derivations to keep. Every v2 ciphertext carries
#: its own salt, so the bound must exceed the number of ACTIVE credentials: a
#: deployment with more tokens than entries evicted the entry each request
#: needed and paid 480,000 PBKDF2 iterations on the event loop every time,
#: even after warm-up (review 4853428050). 256 covers the documented token
#: population with headroom while still bounding memory.
_MAX_DERIVED_KEYS = 256
_derived_key_cache: "OrderedDict[tuple[bytes, bytes], Fernet]" = OrderedDict()
# Legacy (fixed-salt) derivations live in their own small cache, keyed by
# the fixed public salt only. They are few (one per configured key), so they
# must not compete with the churning per-ciphertext v2 entries for the
# 256 slots above: evicting a hot v2 entry, or the legacy entry, would
# reintroduce the cold-cache 480,000-iteration derivation cost.
_legacy_key_cache: "OrderedDict[bytes, Fernet]" = OrderedDict()
_MAX_LEGACY_KEYS = 16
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


def _parse_previous_keys(raw: str) -> list[str]:
    """Parse TOKEN_ENCRYPTION_KEY_PREVIOUS preserving exact key bytes.

    Two forms, backwards compatible with existing deployments:

    * A JSON array of strings (leading ``[`` after optional surrounding
      whitespace): each string is used EXACTLY as written — no
      stripping, no normalization — so a historical key containing
      leading/trailing whitespace or commas survives intact. Empty
      strings and duplicate (byte-identical) values are dropped;
      near-duplicates that differ in any byte are kept. Malformed JSON,
      a non-array, or a non-string element fails closed with a
      value-free ``ValueError`` — never a silent fallback to comma
      parsing a structured-looking value.
    * Any other structured-looking value (leading ``{`` — e.g. a JSON
      object): also parsed as JSON and rejected. A JSON object, a
      malformed object, or any non-array JSON fails closed with the
      same value-free ``ValueError``. It must never fall through to
      legacy comma parsing, where braces/colons/commas inside it would
      be silently reinterpreted as different keys.
    * Anything else: the legacy comma-separated list. Entries are
      stripped of surrounding whitespace and blanks dropped, exactly as
      before, so existing comma-separated URL-safe configuration keeps
      working unchanged. This form cannot represent a key containing a
      comma or meaningful surrounding whitespace; use the JSON form for
      those.
    """
    text = raw or ""
    if not text.strip():
        return []
    if text.lstrip().startswith(("[", "{")):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY_PREVIOUS is not a valid JSON array of keys"
            ) from None
        if not isinstance(parsed, list) or any(
            not isinstance(item, str) for item in parsed
        ):
            raise ValueError(
                "TOKEN_ENCRYPTION_KEY_PREVIOUS must be a JSON array of strings"
            )
        keys: list[str] = []
        for item in parsed:
            if item and item not in keys:
                keys.append(item)
        return keys
    keys = []
    for candidate in text.split(","):
        candidate = candidate.strip()
        if candidate and candidate not in keys:
            keys.append(candidate)
    return keys


# Parsed-config cache (round-5). ``_configured_keys`` used to re-read
# settings and re-parse TOKEN_ENCRYPTION_KEY_PREVIOUS on every
# encrypt/decrypt call. The parsed result is now cached per
# (current, previous-raw) pair: a settings change produces a different
# pair and takes effect on the next call, an unchanged configuration
# reuses the parse, and no lock is needed (a racing duplicate parse is
# harmless). Malformed previous-key input still raises on every call
# (the failure is not cached) so it fails closed.
_configured_keys_cache: tuple[str, str, list[str]] | None = None


def _configured_keys() -> list[str]:
    """Return [current key, *previous keys], each distinct and non-empty.

    The current key is first and is the only key ``encrypt`` writes with.
    Previous keys come from :func:`_parse_previous_keys` (exact JSON form
    or legacy comma-separated form). Duplicates of the current key are
    dropped so the current key always wins. Raises ValueError,
    value-free, when the current key is unset or the previous-key
    setting is malformed.
    """
    global _configured_keys_cache
    from app.config import settings

    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise ValueError(
            "TOKEN_ENCRYPTION_KEY must be set for broker credential encryption. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    previous = getattr(settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", "") or ""
    cached = _configured_keys_cache
    if cached is not None and cached[0] == key and cached[1] == previous:
        return list(cached[2])
    keys = [key]
    for candidate in _parse_previous_keys(previous):
        if candidate not in keys:
            keys.append(candidate)
    _configured_keys_cache = (key, previous, list(keys))
    return keys


# Process-random salting key for cache fingerprints. Generated once at
# import; it never leaves the process and is never logged, persisted or
# compared. Because it is random, a dumped cache key cannot be used for
# offline dictionary attacks against low-entropy secrets, and two
# distinct secrets collide only at full HMAC-SHA256 collision strength
# (the full 32-byte tag is retained in the key, never truncated).
_CACHE_FINGERPRINT_KEY = secrets.token_bytes(32)


def _secret_fingerprint(secret: str) -> bytes:
    """Keyed cache fingerprint of ``secret`` (full HMAC-SHA256 tag).

    Used only as an LRU cache key. The HMAC key is process-random and
    in-memory only, so the retained value is not an offline oracle.
    """
    return hmac.new(
        _CACHE_FINGERPRINT_KEY, secret.encode("utf-8"), hashlib.sha256
    ).digest()


def _derived_key_bytes(secret: str, salt: bytes) -> bytes:
    """The 32 derived key bytes for (secret, salt), via PBKDF2."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    return kdf.derive(secret.encode("utf-8"))


def _derive_fernet(secret: str, salt: bytes) -> Fernet:
    """Derive a Fernet instance from ``secret`` and a derivation ``salt``."""
    return Fernet(base64.urlsafe_b64encode(_derived_key_bytes(secret, salt)))


def _legacy_fernet_for(secret: str) -> Fernet:
    """Return the legacy-format Fernet for one secret, in its own cache."""
    cache_key = _secret_fingerprint(secret)
    with _derived_key_lock:
        cached = _legacy_key_cache.get(cache_key)
        if cached is not None:
            _legacy_key_cache.move_to_end(cache_key)
            return cached
    fernet = _derive_fernet(secret, _FIXED_SALT)
    with _derived_key_lock:
        _legacy_key_cache[cache_key] = fernet
        while len(_legacy_key_cache) > _MAX_LEGACY_KEYS:
            _legacy_key_cache.popitem(last=False)
    return fernet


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

    _fernet_instance = _legacy_fernet_for(_configured_keys()[0])
    return _fernet_instance


def _envelope_fernet(salt: bytes, secret: str | None = None) -> Fernet:
    """Return the Fernet for one v2 salt under ``secret`` (default: current).

    Bounded-cached per (secret fingerprint, salt). ``secret`` is an
    internal parameter used by the multi-key read path; public callers
    never pass it, and it is never logged or returned.
    """
    if secret is None:
        secret = _configured_keys()[0]
    cache_key = (_secret_fingerprint(secret), salt)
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

    The salt text must be the exact canonical encoding ``_encode_salt``
    emits: a stray character decoded away by the base64 decoder (for
    example a leading ``!``) would otherwise make two different salt
    texts equivalent. The 16-byte check alone is not enough, so the
    decoded bytes must re-encode to the input text exactly.

    The error message deliberately contains none of the input.
    """
    try:
        salt = base64.urlsafe_b64decode(encoded.encode("ascii"))
    except (binascii.Error, UnicodeEncodeError, ValueError):
        raise InvalidToken("malformed credential ciphertext envelope") from None
    if len(salt) != _SALT_BYTES or _encode_salt(salt) != encoded:
        raise InvalidToken("malformed credential ciphertext envelope")
    return salt


def _v2_writes_enabled() -> bool:
    """Reader-first rollout gate for the v2 write format (finding F).

    Defaults to False: while disabled, ``encrypt`` writes the
    legacy-compatible bare-Fernet format (fixed-salt derivation under the
    current key) that a pre-v2 Day-35 reader can decrypt with the same
    current key. Enable only after every serving instance is proven to
    run reader-compatible code (reads legacy AND v2). The rotation job
    forces v2 writes itself when caller-requested (see
    ``encrypt(..., force_v2=True)``) because by then all readers have
    been proven to accept both keys and both formats.
    """
    from app.config import settings

    return bool(getattr(settings, "TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED", False))


def encrypt(plaintext: str, *, force_v2: bool = False) -> str:
    """Encrypt a string value under the current key only.

    Format dispatch is gated by
    ``TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED`` (default False): while
    disabled, writes use the legacy-compatible bare-Fernet format so a
    pre-v2 (Day-35) reader sharing the same current key can read them.
    Once every serving instance is proven to support legacy+v2 reads,
    the operator enables the setting and new writes use
    ``v2:<salt>:<token>``. ``force_v2=True`` is reserved for the
    rotation job, which runs only after all readers are proven to
    accept both keys and both formats.

    Parameters
    ----------
    plaintext : str
        The value to encrypt (e.g. an API key or access token).
    force_v2 : bool
        Rotation-job-only: write the v2 envelope regardless of the
        gate. Never use from request paths.

    Returns
    -------
    str
        A bare Fernet token (gate disabled) or a ``v2:`` envelope,
        safe for a TEXT column.
    """
    # Write-cost contract (round-5): a v2 write ALWAYS pays one cold
    # 480,000-iteration PBKDF2 derivation, because each ciphertext mints
    # a fresh salt by design. ``encrypt_in_thread`` is therefore not an
    # optimization of the write; it only moves that unavoidable cost
    # off the event loop. Reads of a stored v2 value reuse the bounded
    # (256-entry) derived-key cache while their entry survives; a
    # working set larger than that re-derives per read. This is the
    # documented cost of per-ciphertext salts, retained deliberately.
    if force_v2 or _v2_writes_enabled():
        salt = secrets.token_bytes(_SALT_BYTES)
        token = _envelope_fernet(salt).encrypt(plaintext.encode("utf-8")).decode("utf-8")
        return f"{_CURRENT_VERSION}:{_encode_salt(salt)}:{token}"
    return _legacy_fernet_for(_configured_keys()[0]).encrypt(
        plaintext.encode("utf-8")
    ).decode("utf-8")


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
    if not isinstance(encrypted, str):
        # Stored values are TEXT; anything else is malformed input, not a
        # decryption attempt. Fail closed with the same error callers
        # already handle instead of an incidental AttributeError/TypeError
        # from str methods on a non-string.
        raise InvalidToken("credential ciphertext is not a string")
    try:
        encrypted_bytes = encrypted.encode("utf-8")
    except UnicodeEncodeError:
        # A stored value that cannot even be utf-8 encoded (e.g. lone
        # surrogates) is malformed ciphertext; report it through the same
        # InvalidToken contract instead of leaking a codec error.
        raise InvalidToken("malformed credential ciphertext") from None
    version, separator, remainder = encrypted.partition(":")
    keys = _configured_keys()
    last_error: InvalidToken | None = None
    if separator and version.startswith("v") and version[1:].isdigit():
        if version != _CURRENT_VERSION:
            raise InvalidToken("unsupported credential ciphertext version")
        salt_text, salt_separator, token = remainder.partition(":")
        if not salt_separator or not token:
            raise InvalidToken("malformed credential ciphertext envelope")
        salt = _decode_salt(salt_text)
        for secret in keys:
            try:
                plaintext_bytes = _envelope_fernet(salt, secret).decrypt(
                    token.encode("utf-8")
                )
            except InvalidToken as exc:
                last_error = exc
                continue
            # The key authenticated the payload, so it is not a bad-key
            # failure. A non-UTF-8 payload is not a stored credential
            # text value; report it through the same InvalidToken
            # contract instead of leaking a codec error that callers
            # do not handle.
            try:
                return plaintext_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise InvalidToken("credential ciphertext is not text") from None
        raise InvalidToken("credential ciphertext does not match any configured key") from last_error

    # Legacy format: a bare Fernet token derived with the fixed salt. Try
    # the current key first, then each previous key during rotation.
    for secret in keys:
        try:
            plaintext_bytes = _legacy_fernet_for(secret).decrypt(
                encrypted_bytes
            )
        except InvalidToken as exc:
            last_error = exc
            continue
        try:
            return plaintext_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidToken("credential ciphertext is not text") from None
    raise InvalidToken("credential ciphertext does not match any configured key") from last_error


def is_current_key_value(encrypted: str) -> bool:
    """True only when ``encrypted`` decrypts under the current key alone.

    The rotation job uses this to count stale values: a value that needs a
    previous key (or fails every key) is stale. Malformed or unexpected
    stored values (non-strings, bad envelopes, bad salts, undecodable
    text) are reported as False, never raised, so one corrupt row is
    counted stale/undecryptable by the job instead of aborting its scan;
    no plaintext or key material is exposed. This helper performs no
    I/O, so there are no database/infrastructure failures here to
    propagate or swallow; the only configuration failure it can meet is
    an unset current key, which also fails closed as False (the job then
    counts every value stale and exits non-zero).
    """
    if not isinstance(encrypted, str) or not encrypted:
        return False
    try:
        current = _configured_keys()[0]
    except ValueError:
        return False
    version, separator, remainder = encrypted.partition(":")
    try:
        if separator and version.startswith("v") and version[1:].isdigit():
            if version != _CURRENT_VERSION:
                return False
            salt_text, salt_separator, token = remainder.partition(":")
            if not salt_separator or not token:
                return False
            _envelope_fernet(_decode_salt(salt_text), current).decrypt(
                token.encode("utf-8")
            ).decode("utf-8")
            return True
        _legacy_fernet_for(current).decrypt(encrypted.encode("utf-8")).decode("utf-8")
        return True
    except (InvalidToken, UnicodeDecodeError, UnicodeEncodeError, TypeError, AttributeError, ValueError):
        # InvalidToken: no match under the current key / malformed envelope.
        # UnicodeDecodeError: the key authenticated bytes that are not
        # text; decrypt() rejects those as InvalidToken, so the job must
        # count them stale/undecryptable, never certify them current.
        # UnicodeEncodeError: a stored value that is not utf-8 encodable
        # (e.g. lone surrogates); decrypt() rejects those the same way.
        # TypeError/AttributeError/ValueError: an unexpected stored value
        # shape. All are per-value data problems, counted by the caller;
        # nothing infrastructural can raise here.
        return False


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


async def encrypt_in_thread(plaintext: str, *, force_v2: bool = False) -> str:
    """Encrypt off the event loop; see :func:`decrypt_in_thread`.

    Only the CPU-intensive derivation/encryption runs in the worker
    thread; callers must not pass (or touch) any SQLAlchemy session
    from here — see the async-preparation helpers in ``app.identity``
    and ``app.services.token_store``, which encrypt extracted plaintext
    values and then persist the resulting ciphertext on the original
    thread/session.
    """
    import asyncio

    return await asyncio.to_thread(encrypt, plaintext, force_v2=force_v2)
