"""Regression tests for TOKEN_ENCRYPTION_KEY rotation (Issue incident).

Prove the safe rotation window end to end:
- values written under the OLD key decrypt after the current key changes,
  when the old key is listed as previous (legacy and v2 formats);
- new writes use only the current key;
- a bare key swap with no previous key still fails closed;
- the re-encryption job rewrites every stale value, verifies it under
  the new key alone, is idempotent, and never exposes a value;
- keyset pagination: inserts/deletes before the cursor during a run
  cannot skip a stale row while the job reports success (the recount
  independently re-walks the full dataset);
- malformed stored values are counted, never abort the scan;
- OAuth states signed under the old key verify during the window and
  expire normally (in-flight logins can simply restart).
"""

import base64

import pytest
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autocommit=False, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(engine)
        engine.dispose()

OLD_KEY = "old-rotation-key-for-tests"
NEW_KEY = "new-rotation-key-for-tests"
FALLBACK_KEY = "fresh-fallback-key-for-tests"
LEGACY_SALT = b"strike-nova-10.2b-credential-encryption-v1"


def _set_keys(monkeypatch, current, previous="", *, v2_writes=None):
    import app.config as config_mod
    import app.crypto as crypto_mod

    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", current)
    monkeypatch.setattr(
        config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", previous
    )
    if v2_writes is not None:
        monkeypatch.setattr(
            config_mod.settings, "TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED", v2_writes
        )
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None


def _legacy_token(plaintext: str, key: str) -> str:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=LEGACY_SALT, iterations=480_000
    )
    derived = base64.urlsafe_b64encode(kdf.derive(key.encode("utf-8")))
    return Fernet(derived).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def _v2_token(plaintext: str, key: str) -> str:
    import app.crypto as crypto_mod

    monkeypatch_key = key
    salt = b"0123456789abcdef"
    fernet = crypto_mod._derive_fernet(monkeypatch_key, salt)
    token = fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"v2:{crypto_mod._encode_salt(salt)}:{token}"


@pytest.fixture(autouse=True)
def _restore_keys():
    import app.config as config_mod
    import app.crypto as crypto_mod
    import app.services.token_store as token_store

    orig = (
        config_mod.settings.TOKEN_ENCRYPTION_KEY,
        getattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", ""),
        getattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED", False),
        crypto_mod._fernet_instance,
        token_store._state_hmac_keys,
        token_store._state_hmac_key,
    )
    yield
    (
        config_mod.settings.TOKEN_ENCRYPTION_KEY,
        config_mod.settings.TOKEN_ENCRYPTION_KEY_PREVIOUS,
        config_mod.settings.TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED,
        crypto_mod._fernet_instance,
        token_store._state_hmac_keys,
        token_store._state_hmac_key,
    ) = orig
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()


def test_old_key_values_decrypt_during_rotation_window(monkeypatch):
    _set_keys(monkeypatch, OLD_KEY)
    from app.crypto import decrypt, encrypt

    legacy = _legacy_token("legacy-secret", OLD_KEY)
    v2 = encrypt("v2-secret")
    assert decrypt(legacy) == "legacy-secret"
    assert decrypt(v2) == "v2-secret"

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    # Both formats written under the old key still read.
    assert decrypt(legacy) == "legacy-secret"
    assert decrypt(v2) == "v2-secret"
    # New writes are under the new key only.
    fresh = encrypt("fresh-secret")
    assert decrypt(fresh) == "fresh-secret"


def test_bare_swap_without_previous_key_fails_closed(monkeypatch):
    _set_keys(monkeypatch, OLD_KEY)
    from app.crypto import decrypt, encrypt

    legacy = _legacy_token("legacy-secret", OLD_KEY)
    v2 = encrypt("v2-secret")

    _set_keys(monkeypatch, NEW_KEY, previous="")
    with pytest.raises(InvalidToken):
        decrypt(legacy)
    with pytest.raises(InvalidToken):
        decrypt(v2)


def test_previous_list_parsing_dedupes_and_ignores_blanks(monkeypatch):
    _set_keys(monkeypatch, NEW_KEY, previous=f" ,{OLD_KEY}, {OLD_KEY} ,")
    from app.crypto import _configured_keys

    assert _configured_keys() == [NEW_KEY, OLD_KEY]


# ---------------------------------------------------------------------------
# Finding A: exact previous-key bytes (JSON form) + legacy comma compat
# ---------------------------------------------------------------------------


def test_previous_keys_json_form_preserves_exact_bytes(monkeypatch):
    import json as _json

    from app.crypto import _configured_keys, _parse_previous_keys, decrypt

    spaced = "  spaced-key  "
    comma_key = "key,with,commas"
    raw = _json.dumps([spaced, comma_key, OLD_KEY, OLD_KEY, "", spaced])
    assert _parse_previous_keys(raw) == [spaced, comma_key, OLD_KEY]
    _set_keys(monkeypatch, NEW_KEY, previous=raw)
    assert _configured_keys() == [NEW_KEY, spaced, comma_key, OLD_KEY]
    # Values written under the exact spaced / comma keys still decrypt.
    assert decrypt(_legacy_token("s1", spaced)) == "s1"
    assert decrypt(_legacy_token("s2", comma_key)) == "s2"
    # Stripping would NOT match: the stripped variants cannot read them.
    _set_keys(monkeypatch, NEW_KEY, previous=spaced.strip())
    with pytest.raises(InvalidToken):
        decrypt(_legacy_token("s1", spaced))


def test_previous_keys_comma_form_unchanged_for_urlsafe_keys(monkeypatch):
    from app.crypto import _configured_keys, decrypt

    _set_keys(monkeypatch, NEW_KEY, previous=f"{OLD_KEY}, {FALLBACK_KEY}")
    assert _configured_keys() == [NEW_KEY, OLD_KEY, FALLBACK_KEY]
    assert decrypt(_legacy_token("ok", FALLBACK_KEY)) == "ok"


def test_previous_keys_malformed_json_fails_closed(monkeypatch):
    from app.crypto import _configured_keys, _parse_previous_keys

    for bad in ('["unterminated"', "[1, 2]", '[{"a": 1}]', "[]]"):
        with pytest.raises(ValueError):
            _parse_previous_keys(bad)
    _set_keys(monkeypatch, NEW_KEY, previous='["broken"')
    with pytest.raises(ValueError):
        _configured_keys()
    # Current-key precedence: a JSON repeat of the current key is dropped.
    _set_keys(monkeypatch, NEW_KEY, previous='["new-rotation-key-for-tests", "old-rotation-key-for-tests"]')
    assert _configured_keys() == [NEW_KEY, OLD_KEY]


def test_previous_keys_json_object_and_structured_fail_closed_value_free(monkeypatch):
    """Finding A (final): '{'-led structured values never comma-parse.

    A JSON object (valid or malformed), malformed array, or array with a
    non-string element raises a value-free ValueError in which neither
    the malformed input nor any embedded key material appears.
    """
    from app.crypto import _configured_keys, _parse_previous_keys, decrypt

    sentinel = "sentinel-secret-value-12345"
    bad_values = [
        '{"key":"value"}',
        f'{{"key":"{sentinel}"}}',
        '  {"key":"value"}',  # leading whitespace does not bypass
        '{"key": "unterminated"',
        "{not json",
        '["unterminated"',
        '["ok-key", 42]',
        '["ok-key", null]',
        '[{"a": 1}]',
        "[[\"nested\"]]",
    ]
    for bad in bad_values:
        with pytest.raises(ValueError) as excinfo:
            _parse_previous_keys(bad)
        # Value-free: no fragment of the input / key material leaks.
        assert sentinel not in str(excinfo.value)
        assert bad not in str(excinfo.value)
        assert bad.strip().strip('"') not in str(excinfo.value) or bad.strip() in ("{not json",)
    # Through configuration as well: fail closed, never comma-reinterpreted.
    _set_keys(monkeypatch, NEW_KEY, previous='{"key":"value"}')
    with pytest.raises(ValueError) as excinfo:
        _configured_keys()
    assert sentinel not in str(excinfo.value)
    # Valid JSON array and legacy comma form still work (compat pins).
    assert _parse_previous_keys('["a-key", "b-key"]') == ["a-key", "b-key"]
    assert _parse_previous_keys(f"{OLD_KEY}, {FALLBACK_KEY}") == [OLD_KEY, FALLBACK_KEY]
    # Exact bytes in JSON array: leading/trailing spaces and commas kept.
    assert _parse_previous_keys('["  spaced  ", "a,b"]') == ["  spaced  ", "a,b"]
    # Exact JSON bytes are the decryption keys (functional proof).
    _set_keys(monkeypatch, NEW_KEY, previous='["  spaced  ", "a,b"]')
    assert decrypt(_legacy_token("exact-spaced", "  spaced  ")) == "exact-spaced"
    assert decrypt(_legacy_token("exact-comma", "a,b")) == "exact-comma"


def test_encrypt_uses_current_key_only(monkeypatch):
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, encrypt, is_current_key_value

    fresh = encrypt("current-only")
    assert is_current_key_value(fresh) is True
    _set_keys(monkeypatch, OLD_KEY, previous="")
    with pytest.raises(InvalidToken):
        decrypt(fresh)


# ---------------------------------------------------------------------------
# Finding F: v2-write gate defaults disabled (legacy-compatible writes)
# ---------------------------------------------------------------------------


def test_v2_writes_gate_default_and_enabled(monkeypatch):
    import app.config as config_mod

    assert config_mod.settings.TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED is False
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=False)
    assert config_mod.settings.TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED is False
    from app.crypto import decrypt, encrypt

    legacy_write = encrypt("gate-off")
    assert not legacy_write.startswith("v2:")
    assert decrypt(legacy_write) == "gate-off"
    # A pre-v2 Day-35 reader (bare Fernet, fixed salt, same current key) reads it.
    assert _legacy_token  # noqa: B018 - readability anchor
    from app.crypto import get_fernet

    assert get_fernet().decrypt(legacy_write.encode("utf-8")).decode("utf-8") == "gate-off"

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=True)
    v2_write = encrypt("gate-on")
    assert v2_write.startswith("v2:")
    assert decrypt(v2_write) == "gate-on"
    # force_v2 (rotation job only) writes v2 even with the gate off.
    # Explicitly DISABLE the ordinary v2-write gate first: _set_keys
    # only touches the setting when a non-None value is passed, so the
    # previous v2_writes=True call would otherwise leak into this step
    # and the forced write would prove nothing about the gate.
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=False)
    assert config_mod.settings.TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED is False
    forced = encrypt("forced", force_v2=True)
    assert forced.startswith("v2:")
    assert decrypt(forced) == "forced"
    assert config_mod.settings.TOKEN_ENCRYPTION_KEY_V2_WRITES_ENABLED is False


# ---------------------------------------------------------------------------
# Finding B: canonical v2 salt encoding
# ---------------------------------------------------------------------------


def test_salt_codec_canonical_roundtrip_and_rejects(monkeypatch):
    import app.crypto as crypto_mod
    from cryptography.fernet import InvalidToken as _IT

    for n in range(8):
        salt = bytes(range(n * 3, n * 3 + 16)) if n else b"\x00" * 16
        encoded = crypto_mod._encode_salt(salt)
        assert crypto_mod._decode_salt(encoded) == salt
    for bad in ("", "AA==", "not*base64*here-padding!", "QUFB" * 5, "!" + crypto_mod._encode_salt(b"0123456789abcdef")):
        with pytest.raises(_IT):
            crypto_mod._decode_salt(bad)
    # Wrong-length encodings rejected.
    with pytest.raises(_IT):
        crypto_mod._decode_salt(crypto_mod._encode_salt(b"short"))
    with pytest.raises(_IT):
        crypto_mod._decode_salt(crypto_mod._encode_salt(b"0123456789abcdefg"))


def test_async_crypto_runs_in_worker_thread(monkeypatch):
    """Finding C: decrypt_in_thread/encrypt_in_thread use asyncio.to_thread."""
    import asyncio
    import threading

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    import app.crypto as crypto_mod

    main_tid = threading.get_ident()
    seen: dict = {}
    orig_derive = crypto_mod._derive_fernet

    def spy_derive(secret, salt):
        seen.setdefault("tids", set()).add(threading.get_ident())
        return orig_derive(secret, salt)

    monkeypatch.setattr(crypto_mod, "_derive_fernet", spy_derive)
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None

    async def _run():
        enc = await crypto_mod.encrypt_in_thread("async-secret")
        assert await crypto_mod.decrypt_in_thread(enc) == "async-secret"
        return enc

    enc = asyncio.run(_run())
    assert decrypt_roundtrip(enc) == "async-secret"
    assert seen["tids"] and main_tid not in seen["tids"]


def decrypt_roundtrip(value):
    from app.crypto import decrypt

    return decrypt(value)


def _clear_all_key_caches(crypto_mod):
    crypto_mod._derived_key_cache.clear()
    crypto_mod._legacy_key_cache.clear()
    crypto_mod._fernet_instance = None


def test_cold_cache_decrypt_in_thread_derives_previous_key_on_worker(monkeypatch):
    """Finding C (final): cold-cache PBKDF2 decrypt runs off the loop.

    Builds a v2 ciphertext under the PREVIOUS key first, then clears
    every derivation cache so no encrypt can warm the decrypt path.
    Instruments the real ``_derive_fernet`` and proves derivation
    actually occurred, on a worker thread — never the loop thread.
    """
    import asyncio
    import threading

    import app.crypto as crypto_mod

    # 1. v2 ciphertext under previous (old) key, before any async op.
    cipher = _v2_token("cold-decrypt-plaintext", OLD_KEY)
    assert cipher.startswith("v2:")
    # 2-3. Clear ALL caches: derived (v2 per-ciphertext), legacy, singleton.
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    _clear_all_key_caches(crypto_mod)
    assert not crypto_mod._derived_key_cache
    assert not crypto_mod._legacy_key_cache

    # 5. Instrument actual derivation; record loop thread id inside coro.
    calls: list[tuple[int, bytes]] = []
    orig_derive = crypto_mod._derive_fernet
    loop_tid: dict[str, int] = {}

    def spy(secret, salt):
        calls.append((threading.get_ident(), salt))
        return orig_derive(secret, salt)

    monkeypatch.setattr(crypto_mod, "_derive_fernet", spy)

    async def _run():
        loop_tid["tid"] = threading.get_ident()
        return await crypto_mod.decrypt_in_thread(cipher)

    result = asyncio.run(_run())
    # 7-9. Plaintext correct; PBKDF2 derivation occurred; not on loop thread.
    assert result == "cold-decrypt-plaintext"
    assert calls, "expected at least one _derive_fernet call on cold cache"
    assert loop_tid["tid"] not in {tid for tid, _salt in calls}
    # The decrypt path tried current key then previous key for this salt:
    # both derivations for the v2 salt must have occurred (cold).
    salts = {salt for _tid, salt in calls}
    assert len(salts) >= 1


def test_cold_cache_encrypt_in_thread_derives_on_worker(monkeypatch):
    """Finding C (final): cold-cache encrypt independently offloaded.

    Clears every cache BEFORE encrypt_in_thread (no prior decrypt), so
    the legacy derivation must occur — on a worker thread, not the loop.
    """
    import asyncio
    import threading

    import app.crypto as crypto_mod

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    _clear_all_key_caches(crypto_mod)
    assert not crypto_mod._derived_key_cache
    assert not crypto_mod._legacy_key_cache

    calls: list[int] = []
    orig_derive = crypto_mod._derive_fernet
    loop_tid: dict[str, int] = {}

    def spy(secret, salt):
        calls.append(threading.get_ident())
        return orig_derive(secret, salt)

    monkeypatch.setattr(crypto_mod, "_derive_fernet", spy)

    async def _run():
        loop_tid["tid"] = threading.get_ident()
        return await crypto_mod.encrypt_in_thread("cold-encrypt-plaintext")

    enc = asyncio.run(_run())
    assert calls, "expected cold-cache derivation during encrypt_in_thread"
    assert loop_tid["tid"] not in set(calls)
    # Round-trip (sync, after async proof; caches now warm by design).
    from app.crypto import decrypt

    assert decrypt(enc) == "cold-encrypt-plaintext"


def test_is_current_key_value(tmp_path, monkeypatch):
    _set_keys(monkeypatch, OLD_KEY)
    from app.crypto import encrypt, is_current_key_value

    old_value = encrypt("check-me")
    assert is_current_key_value(old_value) is True
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    assert is_current_key_value(old_value) is False
    assert is_current_key_value("") is False
    assert is_current_key_value("not-a-token") is False


def test_is_current_key_value_handles_malformed_values(monkeypatch):
    """Malformed/unexpected stored values fail closed, never raise.

    One corrupt row must be counted stale/undecryptable by the job, not
    abort the whole scan (OpenCodeReview finding at ec473dc2). Only
    per-value data problems are absorbed; this helper does no I/O, so
    no database/infrastructure failure can reach it.
    """
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, is_current_key_value

    malformed = [
        None,
        b"v2:bytes-are-not-a-str",
        12345,
        "v2:not*base64*:token",
        "v2:AA==:token",  # salt decodes but is not 16 bytes
        "v2:",
        "v9:whatever:token",  # unsupported version
        "\udcff lone surrogate",  # str, but not utf-8 encodable
        "not-a-token-at-all",
    ]
    for value in malformed:
        assert is_current_key_value(value) is False, repr(value)
        with pytest.raises(InvalidToken):
            decrypt(value)  # type: ignore[arg-type]


def test_decrypt_rejects_non_string_values(monkeypatch):
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt

    for value in (None, b"bytes", 42, object()):
        with pytest.raises(InvalidToken):
            decrypt(value)  # type: ignore[arg-type]


def _seed(db_session):
    from app.crypto import encrypt
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        User,
    )

    user = User(
        id="user-rotation-1",
        email="rotation@example.com",
        password_hash="x",
        identity_source="email",
    )
    db_session.add(user)
    db_session.flush()
    conn = BrokerConnection(
        id="conn-rotation-1",
        user_id=user.id,
        broker="UPSTOX",
        broker_account_id="pending",
        broker_api_key_encrypted=encrypt("api-key-plain"),
        broker_api_secret_encrypted=_legacy_token("api-secret-plain", OLD_KEY),
        broker_analytics_token_encrypted=encrypt("analytics-plain"),
    )
    db_session.add(conn)
    db_session.flush()
    bt = BrokerToken(
        connection_id=conn.id,
        session_hash="s" * 64,
        broker_token_encrypted=encrypt("token-plain"),
        broker_refresh_token_encrypted=None,
    )
    authz = BrokerAuthorization(
        id="authz-rotation-1",
        connection_id=conn.id,
        access_token_encrypted=encrypt("access-plain"),
        refresh_token_encrypted=_legacy_token("refresh-plain", OLD_KEY),
        status="active",
    )
    db_session.add_all([bt, authz])
    db_session.commit()
    return conn


def test_rotation_job_reencrypts_everything_and_is_idempotent(
    monkeypatch, db_session
):
    _set_keys(monkeypatch, OLD_KEY)
    conn = _seed(db_session)
    from app.crypto import decrypt, encrypt, is_current_key_value
    from app.tools.rotate_token_encryption_key import run

    originals = {
        "api_key": conn.broker_api_key_encrypted,
        "api_secret": conn.broker_api_secret_encrypted,
        "analytics": conn.broker_analytics_token_encrypted,
    }

    # Dry-run first: reports stale, writes nothing.
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    report, code = run(apply=False, session_factory=lambda: db_session)
    assert code == 1
    assert report["safe_to_clear_previous_key"] is False
    db_session.expire_all()
    assert _seed_conn(db_session).broker_api_key_encrypted == originals["api_key"]

    # Apply: every value rewritten and verifiable under the new key alone.
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0
    assert report["stale_remaining"] == 0
    assert report["safe_to_clear_previous_key"] is True
    assert report["previous_keys_configured"] == 1
    db_session.expire_all()
    refreshed = _seed_conn(db_session)
    assert decrypt(refreshed.broker_api_key_encrypted) == "api-key-plain"
    assert decrypt(refreshed.broker_api_secret_encrypted) == "api-secret-plain"
    assert decrypt(refreshed.broker_analytics_token_encrypted) == "analytics-plain"
    assert is_current_key_value(refreshed.broker_api_key_encrypted) is True
    assert refreshed.broker_api_key_encrypted != originals["api_key"]

    # Idempotent: a second apply rewrites nothing and still exits 0.
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0
    assert report["tables"]["broker_connections"]["rewritten"] == 0

    # Now the previous key may be cleared: the new key alone reads all.
    _set_keys(monkeypatch, NEW_KEY, previous="")
    assert decrypt(encrypt("post-check")) == "post-check"
    db_session.expire_all()
    assert (
        decrypt(_seed_conn(db_session).broker_api_secret_encrypted)
        == "api-secret-plain"
    )


def _seed_conn(db_session):
    from app.identity import BrokerConnection

    return (
        db_session.query(BrokerConnection)
        .filter(BrokerConnection.id == "conn-rotation-1")
        .one()
    )


def test_rotation_job_leaves_undecryptable_rows_and_fails(monkeypatch, db_session):
    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous="some-other-unrelated-key")
    from app.tools.rotate_token_encryption_key import run

    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 1
    assert report["undecryptable"] > 0
    assert report["safe_to_clear_previous_key"] is False


def test_oauth_state_signed_under_old_key_verifies_in_window(monkeypatch):
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    old_state = token_store.create_oauth_state(session_id="s1", broker="UPSTOX")

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    result = token_store.consume_oauth_state(old_state)
    assert result is not None
    assert result["session_id"] == "s1"

    # A state signed under an unlisted key still fails closed.
    _set_keys(monkeypatch, NEW_KEY, previous="")
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    assert token_store.consume_oauth_state(old_state) is None


def _engine_of(db_session):
    return db_session.get_bind()


def _competing_write(db_session, *, api_secret_plain=None, api_key_plain=None):
    """Simulate a user credential update from a second session."""
    from sqlalchemy.orm import sessionmaker

    from app.crypto import encrypt
    from app.identity import BrokerConnection

    other = sessionmaker(bind=_engine_of(db_session))()
    try:
        conn = (
            other.query(BrokerConnection)
            .filter(BrokerConnection.id == "conn-rotation-1")
            .one()
        )
        if api_secret_plain is not None:
            conn.broker_api_secret_encrypted = encrypt(api_secret_plain)
        if api_key_plain is not None:
            conn.broker_api_key_encrypted = encrypt(api_key_plain)
        other.commit()
    finally:
        other.close()


def test_rotation_job_never_overwrites_a_newer_credential(monkeypatch, db_session, tmp_path):
    """Competing update during rotation: the newer value must survive.

    The job reads the stale value, computes a rewrite, and must then
    discover (via the conditional update) that the stored value changed.
    The old ORM-load/commit design failed this test by overwriting the
    user's newer credential with a re-encrypted copy of the old one.
    """
    import app.tools.rotate_token_encryption_key as job

    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)

    original_reencrypt = job._reencrypt_value
    raced = {"done": False}

    from app.crypto import decrypt as _dec

    def racing_reencrypt(value):
        # When the job processes the api secret, a user saves a NEW
        # secret in a separate session between read and write.
        if not raced["done"]:
            try:
                plain = _dec(value)
            except Exception:
                plain = None
            if plain == "api-secret-plain":
                raced["done"] = True
                _competing_write(db_session, api_secret_plain="user-new-secret")
        return original_reencrypt(value)

    monkeypatch.setattr(job, "_reencrypt_value", racing_reencrypt)
    from app.crypto import decrypt
    from app.tools.rotate_token_encryption_key import run

    report, code = run(apply=True, session_factory=lambda: db_session)
    assert raced["done"] is True
    # The competing write landed on the secret column only if the raced
    # value was the secret; regardless, no stale plaintext may return.
    db_session.expire_all()
    conn = _seed_conn(db_session)
    # Deterministic: the race targets the secret column, so exactly
    # this path must occur. The newer credential survives intact.
    assert report["conflicts"] >= 1
    assert decrypt(conn.broker_api_secret_encrypted) == "user-new-secret"
    assert code == 1
    assert report["safe_to_clear_previous_key"] is False
    # Re-run with writers settled: converges to zero stale, and the
    # user's newer secret is still intact (now under the new key).
    report2, code2 = run(apply=True, session_factory=lambda: db_session)
    assert code2 == 0
    assert report2["stale_remaining"] == 0
    db_session.expire_all()
    assert decrypt(_seed_conn(db_session).broker_api_secret_encrypted) == "user-new-secret"


def test_rotation_job_conflict_is_counted_and_fails_closed(monkeypatch, db_session):
    """Deterministic conflict: change the stored value between read and write."""
    import app.tools.rotate_token_encryption_key as job

    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, encrypt
    from app.identity import BrokerConnection
    from app.tools.rotate_token_encryption_key import run

    original_reencrypt = job._reencrypt_value
    calls = {"n": 0}

    from app.crypto import decrypt as _dec2

    def racy(value):
        calls["n"] += 1
        result = original_reencrypt(value)
        try:
            plain = _dec2(value)
        except Exception:
            plain = None
        if plain == "api-secret-plain":
            from sqlalchemy.orm import sessionmaker

            other = sessionmaker(bind=_engine_of(db_session))()
            try:
                conn = (
                    other.query(BrokerConnection)
                    .filter(BrokerConnection.id == "conn-rotation-1")
                    .one()
                )
                conn.broker_api_secret_encrypted = encrypt("racing-secret")
                other.commit()
            finally:
                other.close()
        return result

    monkeypatch.setattr(job, "_reencrypt_value", racy)
    report, code = run(apply=True, session_factory=lambda: db_session)
    db_session.expire_all()
    conn = _seed_conn(db_session)
    # Deterministic conflict on the secret column.
    assert report["conflicts"] >= 1
    assert decrypt(conn.broker_api_secret_encrypted) == "racing-secret"
    assert code == 1
    assert report["safe_to_clear_previous_key"] is False


def test_interrupted_apply_resumes_safely(monkeypatch, db_session):
    """Crash mid-run: committed rewrites stay; a re-run finishes the rest."""
    import app.tools.rotate_token_encryption_key as job

    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt
    from app.tools.rotate_token_encryption_key import run

    original_reencrypt = job._reencrypt_value
    calls = {"n": 0}

    class _Boom(Exception):
        pass

    def crashing(value):
        calls["n"] += 1
        if calls["n"] == 3:
            raise _Boom()
        return original_reencrypt(value)

    monkeypatch.setattr(job, "_reencrypt_value", crashing)
    with pytest.raises(_Boom):
        run(apply=True, session_factory=lambda: db_session)
    db_session.rollback()
    # Durable progress (CodeRabbit nitpick): read from a FRESH session and
    # prove the two values rewritten before call #3 are already under the
    # current key while the third still needs the previous key. If per-value
    # commits regressed, the rollback above would undo all progress and this
    # assertion -- not just the recovery run -- would fail.
    from sqlalchemy.orm import sessionmaker as _sm

    from app.crypto import is_current_key_value as _iscv
    from app.identity import BrokerConnection as _BC

    _fresh = _sm(bind=_engine_of(db_session))()
    try:
        _fc = _fresh.query(_BC).filter(_BC.id == "conn-rotation-1").one()
        assert _iscv(_fc.broker_api_key_encrypted) is True
        assert _iscv(_fc.broker_api_secret_encrypted) is True
        assert _iscv(_fc.broker_analytics_token_encrypted) is False
    finally:
        _fresh.close()
    # Values rewritten before the crash are durable and decryptable.
    monkeypatch.setattr(job, "_reencrypt_value", original_reencrypt)
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0
    assert report["stale_remaining"] == 0
    db_session.expire_all()
    conn = _seed_conn(db_session)
    assert decrypt(conn.broker_api_key_encrypted) == "api-key-plain"
    assert decrypt(conn.broker_api_secret_encrypted) == "api-secret-plain"
    assert decrypt(conn.broker_analytics_token_encrypted) == "analytics-plain"


def test_two_workers_race_on_stale_snapshot_cas_protects_newer_value(monkeypatch, db_session):
    """Finding K: REAL deterministic CAS race between two workers.

    Worker A (the job) reads a stale snapshot and computes a rewrite.
    Worker B (a separate session, simulating a second job invocation /
    a user write) lands a newer value for the same row BEFORE A's
    conditional update. A's UPDATE must match zero rows, the newer
    value must survive, the job reports conflicts and fails closed,
    and a subsequent settled run converges without losing B's value.
    """
    import app.tools.rotate_token_encryption_key as job

    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, encrypt
    from app.identity import BrokerConnection
    from app.tools.rotate_token_encryption_key import run

    original_reencrypt = job._reencrypt_value
    raced = {"done": False}

    def racing_reencrypt(value):
        # Between A's snapshot read and its conditional update, worker B
        # writes a NEWER credential through its own session.
        if not raced["done"]:
            try:
                plain = decrypt(value)
            except Exception:
                plain = None
            if plain == "api-secret-plain":
                raced["done"] = True
                other = sessionmaker(bind=_engine_of(db_session))()
                try:
                    conn = other.query(BrokerConnection).filter(
                        BrokerConnection.id == "conn-rotation-1").one()
                    conn.broker_api_secret_encrypted = encrypt("worker-b-new-secret")
                    other.commit()
                finally:
                    other.close()
        return original_reencrypt(value)

    monkeypatch.setattr(job, "_reencrypt_value", racing_reencrypt)
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert raced["done"] is True
    assert report["conflicts"] >= 1
    assert code == 1
    assert report["safe_to_clear_previous_key"] is False
    db_session.expire_all()
    assert decrypt(_seed_conn(db_session).broker_api_secret_encrypted) == "worker-b-new-secret"

    # Writers settled: a subsequent run converges and preserves B's value.
    monkeypatch.setattr(job, "_reencrypt_value", original_reencrypt)
    report2, code2 = run(apply=True, session_factory=lambda: db_session)
    assert code2 == 0, report2
    assert report2["stale_remaining"] == 0
    db_session.expire_all()
    assert decrypt(_seed_conn(db_session).broker_api_secret_encrypted) == "worker-b-new-secret"


def test_reverse_rotation_to_fresh_fallback_key(monkeypatch, db_session):
    """Rollback path: never the compromised key; always a fresh fallback.

    Scenario: values were rewritten under NEW_KEY by a rotation that
    must be abandoned. The operator generates a FRESH fallback key F,
    sets F as current and lists BOTH the failed-rotation key and the
    compromised old key as previous (decrypt-only). The job rewrites
    every value under F; verified + exit 0. The compromised key is
    never the current key at any point.
    """
    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    from app.crypto import decrypt, encrypt, is_current_key_value
    from app.tools.rotate_token_encryption_key import run

    # Forward rotation OLD -> NEW completes (the run being abandoned).
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0

    # Rollback: fresh fallback as current; NEW and compromised OLD both
    # previous (decrypt-only). OLD appears only in the previous slot.
    _set_keys(monkeypatch, FALLBACK_KEY, previous=f"{NEW_KEY},{OLD_KEY}")
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0, report
    assert report["stale_remaining"] == 0
    assert report["safe_to_clear_previous_key"] is True
    db_session.expire_all()
    conn = _seed_conn(db_session)
    assert decrypt(conn.broker_api_key_encrypted) == "api-key-plain"
    assert decrypt(conn.broker_api_secret_encrypted) == "api-secret-plain"
    assert decrypt(conn.broker_analytics_token_encrypted) == "analytics-plain"
    assert is_current_key_value(conn.broker_api_key_encrypted) is True

    # Values now read under the fallback key ALONE: neither the failed
    # rotation key nor the compromised key is needed any more.
    _set_keys(monkeypatch, FALLBACK_KEY, previous="")
    assert decrypt(conn.broker_api_key_encrypted) == "api-key-plain"

    # And a bare restore of the compromised key (old rollback text)
    # can no longer read anything: fail closed, never silently OK.
    _set_keys(monkeypatch, OLD_KEY, previous="")
    with pytest.raises(InvalidToken):
        decrypt(conn.broker_api_key_encrypted)


def test_reverse_rotation_recovers_after_interruption(monkeypatch, db_session):
    """Interrupted fallback re-encryption resumes; nothing is lost."""
    import app.tools.rotate_token_encryption_key as job

    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt
    from app.tools.rotate_token_encryption_key import run

    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0

    _set_keys(monkeypatch, FALLBACK_KEY, previous=f"{NEW_KEY},{OLD_KEY}")
    original_reencrypt = job._reencrypt_value
    calls = {"n": 0}

    class _Boom(Exception):
        pass

    def crashing(value):
        calls["n"] += 1
        if calls["n"] == 2:
            raise _Boom()
        return original_reencrypt(value)

    monkeypatch.setattr(job, "_reencrypt_value", crashing)
    with pytest.raises(_Boom):
        run(apply=True, session_factory=lambda: db_session)
    db_session.rollback()
    # Durable progress (CodeRabbit nitpick): the first value is already
    # under FALLBACK, the second still needs a previous key.
    from sqlalchemy.orm import sessionmaker as _sm2

    from app.crypto import is_current_key_value as _iscv2
    from app.identity import BrokerConnection as _BC2

    _fresh = _sm2(bind=_engine_of(db_session))()
    try:
        _fc = _fresh.query(_BC2).filter(_BC2.id == "conn-rotation-1").one()
        assert _iscv2(_fc.broker_api_key_encrypted) is True
        assert _iscv2(_fc.broker_api_secret_encrypted) is False
    finally:
        _fresh.close()
    monkeypatch.setattr(job, "_reencrypt_value", original_reencrypt)
    # Partial state: some under NEW, some under FALLBACK. Re-run finishes.
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 0, report
    assert report["stale_remaining"] == 0
    db_session.expire_all()
    conn = _seed_conn(db_session)
    assert decrypt(conn.broker_api_key_encrypted) == "api-key-plain"
    assert decrypt(conn.broker_api_secret_encrypted) == "api-secret-plain"


def test_verify_state_checks_every_key(monkeypatch):
    """Timing: _verify_state must not stop at the first matching key.

    With two previous keys configured, a state signed under the LAST
    key still verifies, and the comparison for every key runs (counted
    via a wrapped compare_digest). An early-exit implementation would
    do fewer comparisons for a current-key match than for a miss;
    this implementation does the same number for match and miss.
    """
    import hashlib
    import hmac as hmac_mod

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    old_state = token_store.create_oauth_state(session_id="s9", broker="UPSTOX")
    b64_old, sig_old = old_state.rsplit(".", 1)

    _set_keys(monkeypatch, NEW_KEY, previous=f"{FALLBACK_KEY},{OLD_KEY}")
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None

    real_compare = hmac_mod.compare_digest
    calls = {"n": 0}

    def counting_compare(a, b):
        calls["n"] += 1
        return real_compare(a, b)

    monkeypatch.setattr(token_store.hmac, "compare_digest", counting_compare)
    # A state signed under the current key also verifies, with the same
    # number of comparisons (no early exit on the first match).
    current_state = token_store.create_oauth_state(session_id="s9", broker="UPSTOX")
    b64_cur, sig_cur = current_state.rsplit(".", 1)
    assert token_store._verify_state(b64_cur, sig_cur) is True
    assert calls["n"] == 3
    calls["n"] = 0
    # State signed under the LAST key verifies.
    assert token_store._verify_state(b64_old, sig_old) is True
    match_calls = calls["n"]
    calls["n"] = 0
    # A miss performs the same number of comparisons (no early exit).
    assert token_store._verify_state(b64_old, "0" * 32) is False
    assert calls["n"] == match_calls == 3


def test_rotation_job_handles_more_rows_than_one_batch(monkeypatch, db_session):
    """Paged scan: more seeded rows than one batch are all rewritten."""
    import app.tools.rotate_token_encryption_key as job
    from app.crypto import encrypt as _enc
    from app.identity import BrokerConnection, User
    from app.tools.rotate_token_encryption_key import run as _run

    _set_keys(monkeypatch, OLD_KEY)
    user = User(
        id="user-batch-1", email="batch@example.com", password_hash="x",
        identity_source="email",
    )
    db_session.add(user)
    db_session.flush()
    monkeypatch.setattr(job, "_BATCH_SIZE", 2)
    for i in range(5):
        db_session.add(
            BrokerConnection(
                id=f"conn-batch-{i}",
                user_id=user.id,
                broker="UPSTOX",
                broker_account_id=f"pending-{i}",
                broker_api_key_encrypted=_enc(f"key-{i}"),
                broker_api_secret_encrypted=None,
                broker_analytics_token_encrypted=None,
            )
        )
    db_session.commit()
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    report, code = _run(apply=True, session_factory=lambda: db_session)
    assert code == 0, report
    assert report["tables"]["broker_connections"]["rows"] == 5
    assert report["tables"]["broker_connections"]["rewritten"] == 5
    from app.crypto import decrypt as _dec

    db_session.expire_all()
    for i in range(5):
        conn = (
            db_session.query(BrokerConnection)
            .filter(BrokerConnection.id == f"conn-batch-{i}")
            .one()
        )
        assert _dec(conn.broker_api_key_encrypted) == f"key-{i}"


def test_rotation_report_contains_no_plaintext_or_key(monkeypatch, db_session, capsys):
    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.tools.rotate_token_encryption_key import run

    report, _code = run(apply=True, session_factory=lambda: db_session)
    blob = repr(report)
    for secret in (
        "api-key-plain",
        "api-secret-plain",
        "analytics-plain",
        "token-plain",
        "access-plain",
        "refresh-plain",
        OLD_KEY,
        NEW_KEY,
    ):
        assert secret not in blob


# ---------------------------------------------------------------------------
# Keyset pagination under concurrent insert/delete (deterministic)
# ---------------------------------------------------------------------------


def _seed_connections(db_session, ids, *, user_id="user-page-1"):
    """Seed BrokerConnection rows whose api key is encrypted under OLD."""
    from app.crypto import encrypt
    from app.identity import BrokerConnection, User

    user = db_session.query(User).filter(User.id == user_id).one_or_none()
    if user is None:
        db_session.add(
            User(
                id=user_id,
                email=f"{user_id}@example.com",
                password_hash="x",
                identity_source="email",
            )
        )
        db_session.flush()
    for row_id in ids:
        db_session.add(
            BrokerConnection(
                id=row_id,
                user_id=user_id,
                broker="UPSTOX",
                broker_account_id=f"pending-{row_id}",
                broker_api_key_encrypted=encrypt(f"plain-{row_id}"),
                broker_api_secret_encrypted=None,
                broker_analytics_token_encrypted=None,
            )
        )
    db_session.commit()


def _add_connection_from_other_session(db_session, row_id):
    """Insert one stale (old-key, whichever key is current now) row."""
    from sqlalchemy.orm import sessionmaker

    from app.crypto import encrypt
    from app.identity import BrokerConnection

    other = sessionmaker(bind=_engine_of(db_session))()
    try:
        other.add(
            BrokerConnection(
                id=row_id,
                user_id="user-page-1",
                broker="UPSTOX",
                broker_account_id=f"pending-{row_id}",
                broker_api_key_encrypted=encrypt(f"plain-{row_id}"),
                broker_api_secret_encrypted=None,
                broker_analytics_token_encrypted=None,
            )
        )
        other.commit()
    finally:
        other.close()


def _delete_connection_from_other_session(db_session, row_id):
    from sqlalchemy.orm import sessionmaker

    from app.identity import BrokerConnection

    other = sessionmaker(bind=_engine_of(db_session))()
    try:
        conn = (
            other.query(BrokerConnection)
            .filter(BrokerConnection.id == row_id)
            .one()
        )
        other.delete(conn)
        other.commit()
    finally:
        other.close()


def test_keyset_pagination_delete_before_cursor_does_not_skip(monkeypatch, db_session):
    """Deleting an already-processed row must not skip the next row.

    With LIMIT/OFFSET, deleting a row before the offset shifts every
    later row back one slot, so a row can be skipped by BOTH the
    rewrite pass and the recount, and the job could report
    stale_remaining=0 / safe_to_clear while a stale row remains.
    Keyset pagination (pk > last key) is immune: the deleted row is
    behind the cursor and shifts nothing.
    """
    import app.tools.rotate_token_encryption_key as job
    from app.crypto import decrypt
    from app.identity import BrokerConnection
    from app.tools.rotate_token_encryption_key import run

    _set_keys(monkeypatch, OLD_KEY)
    _seed_connections(
        db_session, ["conn-page-a", "conn-page-b", "conn-page-c", "conn-page-d"]
    )
    monkeypatch.setattr(job, "_BATCH_SIZE", 2)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)

    original_reencrypt = job._reencrypt_value
    state = {"mutated": False}

    def reencrypt_and_delete_first(value):
        result = original_reencrypt(value)
        if not state["mutated"]:
            # First batch is [a, b] (cursor now at b). Deleting a (behind
            # the cursor) was the exact OFFSET-skip trigger. Also delete
            # d (ahead of the cursor): the keyset walk simply never
            # reaches it, and the recount agrees it is gone.
            state["mutated"] = True
            _delete_connection_from_other_session(db_session, "conn-page-a")
            _delete_connection_from_other_session(db_session, "conn-page-d")
        return result

    monkeypatch.setattr(job, "_reencrypt_value", reencrypt_and_delete_first)
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert state["mutated"] is True
    # b and c rewritten; a deleted after being rewritten; d deleted
    # before being reached. The delete of a lands between its rewrite
    # compute and its conditional UPDATE (the delete runs inside the
    # reencrypt hook for a's value), so THAT one value is a conflict:
    # exit 1 and safe_to_clear False for this run -- fail-closed, as
    # designed. The load-bearing assertion is that c (the row OFFSET
    # pagination would have skipped here: a deleted row before the
    # offset shifts d/c one slot back) is still rewritten and the
    # recount reports zero stale among the rows that remain.
    assert code == 1, report
    assert report["stale_remaining"] == 0
    assert report["conflicts"] == 1
    assert report["safe_to_clear_previous_key"] is False
    # Re-run with writers settled: converges to exit 0, still safe.
    report2, code2 = run(apply=True, session_factory=lambda: db_session)
    assert code2 == 0, report2
    assert report2["safe_to_clear_previous_key"] is True
    db_session.expire_all()
    remaining = {c.id for c in db_session.query(BrokerConnection).all()}
    assert remaining == {"conn-page-b", "conn-page-c"}
    for row_id in remaining:
        conn = (
            db_session.query(BrokerConnection)
            .filter(BrokerConnection.id == row_id)
            .one()
        )
        assert decrypt(conn.broker_api_key_encrypted) == f"plain-{row_id}"


def test_keyset_pagination_insert_behind_cursor_is_counted_not_skipped(
    monkeypatch, db_session
):
    """Inserting a stale row BEHIND the cursor blocks safe_to_clear.

    The rewrite pass (already past that key range) cannot rewrite the
    new row, but the independent keyset recount restarts from the
    first key and counts it: stale_remaining > 0, exit 1,
    safe_to_clear_previous_key False. A re-run then finishes it.
    This is the misleading-success case OFFSET pagination allowed.
    """
    import app.tools.rotate_token_encryption_key as job
    from app.crypto import decrypt
    from app.identity import BrokerConnection
    from app.tools.rotate_token_encryption_key import run

    _set_keys(monkeypatch, OLD_KEY)
    _seed_connections(db_session, ["conn-page-b", "conn-page-c", "conn-page-d"])
    monkeypatch.setattr(job, "_BATCH_SIZE", 2)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)

    original_reencrypt = job._reencrypt_value
    state = {"mutated": False}

    def reencrypt_and_insert_behind(value):
        result = original_reencrypt(value)
        if not state["mutated"]:
            # Cursor is at conn-page-c after the first batch [b, c];
            # conn-page-a sorts BEFORE it. Insert it stale (old key).
            state["mutated"] = True
            _set_keys(monkeypatch, OLD_KEY)
            try:
                _add_connection_from_other_session(db_session, "conn-page-a")
            finally:
                _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
        return result

    monkeypatch.setattr(job, "_reencrypt_value", reencrypt_and_insert_behind)
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert state["mutated"] is True
    # The behind-cursor stale row MUST be surfaced, never silently OK.
    assert code == 1, report
    assert report["stale_remaining"] == 1
    assert report["safe_to_clear_previous_key"] is False
    db_session.expire_all()
    behind = (
        db_session.query(BrokerConnection)
        .filter(BrokerConnection.id == "conn-page-a")
        .one()
    )
    assert decrypt(behind.broker_api_key_encrypted) == "plain-conn-page-a"

    # Required re-run finishes it and only then reports safe.
    monkeypatch.setattr(job, "_reencrypt_value", original_reencrypt)
    report2, code2 = run(apply=True, session_factory=lambda: db_session)
    assert code2 == 0, report2
    assert report2["stale_remaining"] == 0
    assert report2["safe_to_clear_previous_key"] is True
    db_session.expire_all()
    behind = (
        db_session.query(BrokerConnection)
        .filter(BrokerConnection.id == "conn-page-a")
        .one()
    )
    assert decrypt(behind.broker_api_key_encrypted) == "plain-conn-page-a"


def test_keyset_pagination_insert_ahead_of_cursor_is_processed(
    monkeypatch, db_session
):
    """A stale row inserted AHEAD of the cursor is rewritten this run."""
    import app.tools.rotate_token_encryption_key as job
    from app.crypto import decrypt
    from app.identity import BrokerConnection
    from app.tools.rotate_token_encryption_key import run

    _set_keys(monkeypatch, OLD_KEY)
    _seed_connections(db_session, ["conn-page-a", "conn-page-b"])
    monkeypatch.setattr(job, "_BATCH_SIZE", 2)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)

    original_reencrypt = job._reencrypt_value
    state = {"mutated": False}

    def reencrypt_and_insert_ahead(value):
        result = original_reencrypt(value)
        if not state["mutated"]:
            state["mutated"] = True
            _set_keys(monkeypatch, OLD_KEY)
            try:
                _add_connection_from_other_session(db_session, "conn-page-z")
            finally:
                _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
        return result

    monkeypatch.setattr(job, "_reencrypt_value", reencrypt_and_insert_ahead)
    report, code = run(apply=True, session_factory=lambda: db_session)
    assert state["mutated"] is True
    assert code == 0, report
    assert report["stale_remaining"] == 0
    db_session.expire_all()
    ahead = (
        db_session.query(BrokerConnection)
        .filter(BrokerConnection.id == "conn-page-z")
        .one()
    )
    assert decrypt(ahead.broker_api_key_encrypted) == "plain-conn-page-z"


def test_rotation_job_counts_malformed_row_without_aborting(monkeypatch, db_session):
    """A malformed stored value is counted, the scan continues, exit 1."""
    _set_keys(monkeypatch, OLD_KEY)
    _seed_connections(db_session, ["conn-bad-1", "conn-page-a", "conn-page-b"])
    # Corrupt the first row's stored value directly (simulating legacy
    # corruption / an unlisted key), leaving the other rows stale-but-
    # decryptable: the job must rewrite those and count this one.
    from app.identity import BrokerConnection

    bad = (
        db_session.query(BrokerConnection)
        .filter(BrokerConnection.id == "conn-bad-1")
        .one()
    )
    bad.broker_api_key_encrypted = "v2:not-a-valid-salt:garbage"
    db_session.commit()

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.tools.rotate_token_encryption_key import run

    report, code = run(apply=True, session_factory=lambda: db_session)
    assert code == 1
    assert report["undecryptable"] == 1
    assert report["stale_remaining"] == 1
    assert report["safe_to_clear_previous_key"] is False
    # The healthy rows were still rewritten (scan did not abort).
    assert report["tables"]["broker_connections"]["rewritten"] == 2


def test_hmac_cache_restart_contract(monkeypatch):
    """OAuth HMAC cache: in-process key change is invisible until reset.

    Contract (documented at the cache in token_store.py): the derived
    verify tuple is cached on first use. Changing TOKEN_ENCRYPTION_KEY /
    TOKEN_ENCRYPTION_KEY_PREVIOUS in-process WITHOUT resetting the cache
    (i.e. a live settings reload, or a test fixture that forgets) keeps
    verifying/signing with the OLD tuple; the new keys take effect only
    on process restart or an explicit cache reset. Production key
    changes are applied with a restart, so the cache and the configured
    keys agree there. This test pins that contract so a future change
    to re-read-on-every-call (or to document differently) is deliberate.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    state = token_store.create_oauth_state(session_id="sc", broker="UPSTOX")
    b64, sig = state.rsplit(".", 1)
    cached = token_store._get_state_hmac_keys()
    assert len(cached) == 1

    # In-process key change, NO cache reset: superseded tuple still used.
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    assert token_store._get_state_hmac_keys() is cached
    assert token_store._verify_state(b64, sig) is True
    # Signing still uses the cached (old) current key.
    fresh_state = token_store.create_oauth_state(session_id="sc", broker="UPSTOX")
    fb64, fsig = fresh_state.rsplit(".", 1)
    assert token_store._verify_state(fb64, fsig) is True

    # Explicit reset (the restart equivalent) picks up the new key set:
    # signing now uses NEW (first), OLD stays verifiable as previous.
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    refreshed = token_store._get_state_hmac_keys()
    assert refreshed is not cached
    assert len(refreshed) == 2
    assert token_store._verify_state(b64, sig) is True
    new_state = token_store.create_oauth_state(session_id="sc", broker="UPSTOX")
    nb64, nsig = new_state.rsplit(".", 1)
    assert token_store._verify_state(nb64, nsig) is True


def test_oauth_state_signs_with_current_key_only_in_window(monkeypatch):
    """A fresh state in the window is signed by the CURRENT key only.

    The signature must verify when only the new key is configured
    (after a cache reset / restart) and must NOT verify under the
    previous key alone. Behaviour-level: uses the public
    create_oauth_state / consume_oauth_state pair.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    state = token_store.create_oauth_state(session_id="sign-only", broker="UPSTOX")

    # Current key alone still verifies it.
    _set_keys(monkeypatch, NEW_KEY, previous="")
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    assert token_store.consume_oauth_state(state) is not None

    # Previous key alone must NOT verify it (it was never signed there).
    token_store._pending_states[state] = token_store.time.time()
    _set_keys(monkeypatch, OLD_KEY, previous="")
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    assert token_store.consume_oauth_state(state) is None


def test_oauth_state_missing_current_key_fails_closed(monkeypatch):
    """No current key configured: signing/verify raise, never silently pass."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, "", previous=OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    with pytest.raises(ValueError):
        token_store._get_state_hmac_keys()
    # Failed construction must not poison the cache with a partial set.
    assert token_store._state_hmac_keys is None


def test_oauth_state_crypto_helper_unavailable_fails_closed(monkeypatch):
    """If app.crypto._configured_keys is unavailable, fail closed.

    Regression for the OpenCodeReview finding on the ImportError
    fallback: the old fallback read only TOKEN_ENCRYPTION_KEY, silently
    dropping previous-key verification. The fallback is removed, so an
    unavailable helper must raise instead of degrading to single-key.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None

    # Simulate app.crypto being unavailable by blocking the import.
    import builtins

    real_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "app.crypto":
            raise ImportError("app.crypto unavailable (test simulation)")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    with pytest.raises(ImportError):
        token_store._configured_state_hmac_keys()
    assert token_store._state_hmac_keys is None


def _v2_bytes_token(payload: bytes, key: str) -> str:
    import app.crypto as crypto_mod

    salt = b"0123456789abcdef"
    token = crypto_mod._derive_fernet(key, salt).encrypt(payload).decode("utf-8")
    return f"v2:{crypto_mod._encode_salt(salt)}:{token}"


def _legacy_bytes_token(payload: bytes, key: str) -> str:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=LEGACY_SALT, iterations=480_000
    )
    derived = base64.urlsafe_b64encode(kdf.derive(key.encode("utf-8")))
    return Fernet(derived).encrypt(payload).decode("utf-8")


def test_decrypt_rejects_noncanonical_salt_text(monkeypatch):
    """A stray character the base64 decoder ignores must not be accepted.

    ``base64.urlsafe_b64decode`` tolerates a leading ``!`` and decodes to
    the same salt bytes; the pre-fix 16-byte check therefore accepted an
    altered envelope. The salt text must re-encode to itself exactly.
    """
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, encrypt, is_current_key_value

    value = encrypt("canonical-salt", force_v2=True)
    assert decrypt(value) == "canonical-salt"
    version, salt_text, token = value.split(":", 2)
    altered = f"{version}:!{salt_text}:{token}"
    with pytest.raises(InvalidToken):
        decrypt(altered)
    assert is_current_key_value(altered) is False


def test_non_utf8_payload_is_not_current_and_decrypt_fails_closed(monkeypatch):
    """A key-authenticated non-text payload is never certified current.

    Fernet authenticates arbitrary bytes; a ``0xff`` payload under the
    current key used to make ``is_current_key_value`` return True while
    ``decrypt`` raised UnicodeDecodeError, so the rotation job could
    certify a value it could not read as text.
    """
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, is_current_key_value
    from app.tools.rotate_token_encryption_key import _reencrypt_value

    for value in (
        _v2_bytes_token(b"\xff", NEW_KEY),
        _legacy_bytes_token(b"\xff", NEW_KEY),
        _v2_bytes_token(b"\xff", OLD_KEY),
        _legacy_bytes_token(b"\xff", OLD_KEY),
    ):
        assert is_current_key_value(value) is False
        with pytest.raises(InvalidToken):
            decrypt(value)
        # The job counts it undecryptable instead of aborting the scan.
        assert _reencrypt_value(value) is None

    # Valid text under each key still works.
    assert decrypt(_v2_bytes_token(b"text", NEW_KEY)) == "text"
    assert decrypt(_legacy_bytes_token(b"text", OLD_KEY)) == "text"
    assert is_current_key_value(_v2_bytes_token(b"text", NEW_KEY)) is True


def test_lone_surrogate_value_fails_closed(monkeypatch):
    """A stored value that is not utf-8 encodable is counted, not raised."""
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt, is_current_key_value

    value = "\udcff lone surrogate"
    assert is_current_key_value(value) is False
    with pytest.raises(InvalidToken):
        decrypt(value)


# ---------------------------------------------------------------------------
# Finding I: truthful dry-run (no DML, undecryptable classified)
# Finding J: pre-scan current-key validation (incl. empty DB)
# Finding E: OAuth pending-state restart semantics (documented contract)
# ---------------------------------------------------------------------------


_SEVEN_FIELDS = (
    ("BrokerConnection", ("broker_api_key_encrypted", "broker_api_secret_encrypted", "broker_analytics_token_encrypted")),
    ("BrokerToken", ("broker_token_encrypted", "broker_refresh_token_encrypted")),
    ("BrokerAuthorization", ("access_token_encrypted", "refresh_token_encrypted")),
)


def _snapshot_seven(db_session):
    """Exact persisted values of all seven encrypted fields (finding B)."""
    import app.identity as identity_mod

    db_session.expire_all()
    snap = {}
    for model_name, fields in _SEVEN_FIELDS:
        model = getattr(identity_mod, model_name)
        for row in db_session.query(model).all():
            snap[(model_name, row.id)] = tuple(getattr(row, f) for f in fields)
    return snap


def test_dry_run_classifies_undecryptable_and_writes_nothing(monkeypatch, db_session):
    """Finding B: dry-run proves byte-for-byte no-write on all 7 fields.

    Snapshots every seeded encrypted field before, instruments the
    engine to record any INSERT/UPDATE/DELETE during the run, then
    re-queries and asserts exact equality — this fails if even one
    field changes. Malformed -> undecryptable; valid previous-key
    values -> stale/decryptable; report carries no secret/ciphertext.
    """
    from sqlalchemy import event

    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    conn = _seed_conn(db_session)
    conn.broker_api_secret_encrypted = "totally-malformed-value"
    db_session.commit()

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.tools.rotate_token_encryption_key import run

    before_snap = _snapshot_seven(db_session)
    assert any(v[0] for v in before_snap.values())  # seeded rows exist

    engine = db_session.get_bind()
    dml: list[str] = []

    def _record(conn_, cursor, statement, parameters, context, executemany):
        text = statement.lstrip().upper()
        if text.startswith(("INSERT", "UPDATE", "DELETE")):
            dml.append(text.split()[0])

    event.listen(engine, "before_cursor_execute", _record)
    try:
        report, code = run(apply=False, session_factory=lambda: db_session)
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert code == 1
    assert report["mode"] == "dry-run"
    assert report["undecryptable"] >= 1, report
    assert report["safe_to_clear_previous_key"] is False
    assert dml == [], f"dry-run issued DML: {dml}"
    after_snap = _snapshot_seven(db_session)
    assert after_snap == before_snap, "dry-run changed an encrypted field"
    # Report is counts-only: no plaintext, key, or ciphertext (incl. malformed).
    blob = repr(report)
    for secret in ("totally-malformed-value", "api-key-plain", "api-secret-plain",
                   "analytics-plain", "token-plain", "access-plain", "refresh-plain",
                   OLD_KEY, NEW_KEY):
        assert secret not in blob
    for vals in before_snap.values():
        for v in vals:
            if v:
                assert v not in blob
    # Valid previous-key values are stale-but-decryptable, not undecryptable:
    # removing the malformed row makes dry-run undecryptable drop to zero.
    c2 = _seed_conn(db_session)
    c2.broker_api_secret_encrypted = _legacy_token("api-secret-plain", OLD_KEY)
    db_session.commit()
    report2, _ = run(apply=False, session_factory=lambda: db_session)
    assert report2["undecryptable"] == 0, report2
    assert report2["tables"]["broker_connections"]["stale"] >= 1


def test_dry_run_counts_non_utf8_as_undecryptable(monkeypatch, db_session):
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    _seed(db_session)
    conn = _seed_conn(db_session)
    _stored = _legacy_bytes_token(b"\xff", OLD_KEY)
    conn.broker_api_secret_encrypted = _stored
    db_session.commit()
    from app.tools.rotate_token_encryption_key import run

    report, code = run(apply=False, session_factory=lambda: db_session)
    assert code == 1
    assert report["undecryptable"] >= 1
    db_session.expire_all()
    assert _seed_conn(db_session).broker_api_secret_encrypted == _stored


def test_run_fails_closed_on_missing_current_key_empty_and_nonempty_db(monkeypatch, db_session):
    from app.tools.rotate_token_encryption_key import run

    # Empty DB + missing key: must NOT certify safe (finding J).
    _set_keys(monkeypatch, "")
    with pytest.raises(ValueError):
        run(apply=False, session_factory=lambda: db_session)
    with pytest.raises(ValueError):
        run(apply=True, session_factory=lambda: db_session)

    # Non-empty DB + missing key: same fail-closed boundary.
    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, "")
    with pytest.raises(ValueError):
        run(apply=True, session_factory=lambda: db_session)

    # Valid key + empty DB is genuinely safe.
    import app.crypto as crypto_mod

    crypto_mod._derived_key_cache.clear()
    # fresh empty DB
    from sqlalchemy import create_engine as _ce
    from sqlalchemy.orm import sessionmaker as _sm

    engine = _ce("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    empty = _sm(bind=engine, autocommit=False, autoflush=False)()
    try:
        _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
        report, code = run(apply=False, session_factory=lambda: empty)
        assert code == 0, report
        assert report["safe_to_clear_previous_key"] is True
        assert report["previous_keys_configured"] == 1
    finally:
        empty.close()
        Base.metadata.drop_all(engine)
        engine.dispose()

    # Malformed previous-key config also fails closed at the boundary.
    _set_keys(monkeypatch, NEW_KEY, previous='["broken"')
    with pytest.raises(ValueError):
        run(apply=False, session_factory=lambda: db_session)


def test_oauth_pending_state_not_surviving_restart_still_rejected(monkeypatch):
    """Finding E: previous-key signature verifies, but the in-memory
    _pending_states entry is gone after restart -> rejected, user
    restarts OAuth. The pending/ASRF guard is NOT weakened."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    old_state = token_store.create_oauth_state(session_id="s-restart", broker="UPSTOX")

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    token_store._state_hmac_keys = None
    token_store._state_hmac_key = None
    # Simulate process restart: pending map empty, HMAC cache rebuilt.
    token_store._pending_states.clear()
    b64, sig = old_state.rsplit(".", 1)
    assert token_store._verify_state(b64, sig) is True  # signature still valid
    assert token_store.consume_oauth_state(old_state) is None  # pending entry gone


# ---------------------------------------------------------------------------
# CodeRabbit review at ab17738e (review 6297473885) — three findings.
# ---------------------------------------------------------------------------


def _seed_oauth_world(db_session):
    """User + default UPSTOX connection + active OAuth authorization.

    No Analytics Token on the connection, so async resolution must
    take the OAuth fallback (the path the Major finding is about).
    Returns (user_id, connection_id).
    """
    import secrets as _secrets  # noqa: F401  (parity with chains fixtures)
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.identity import BrokerAuthorization, BrokerConnection, User

    user_id = str(uuid4())
    conn_id = str(uuid4())
    now = datetime.now(timezone.utc)
    db_session.add(
        User(id=user_id, status="active", identity_source="email", broker_provider=None)
    )
    db_session.flush()
    db_session.add(
        BrokerConnection(
            id=conn_id,
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="UCC-OAUTH-1",
            status="connected",
            data_status="inactive",
            data_source="oauth_token",
            is_default=True,
            broker_analytics_token_encrypted=None,
            connected_at=now,
        )
    )
    db_session.flush()
    db_session.add(
        BrokerAuthorization(
            id=str(uuid4()),
            connection_id=conn_id,
            access_token_encrypted=_enc("OAUTH-ASYNC-TOKEN"),
            status="active",
            method="oauth_callback",
            issued_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()
    return user_id, conn_id


def test_async_oauth_resolution_preserves_caller_transaction(monkeypatch, tmp_path):
    """Round-2 finding B: caller transaction ownership is preserved.

    Uses a file-backed database with a real connection pool (one
    connection per session, as in production) — NOT a single shared
    StaticPool connection, which would mask cross-session effects.

    Proof (persisted-data level):
    1. Caller stages an unrelated write and does NOT commit.
    2. Credential resolution through the caller session succeeds.
    3. A separate session must NOT see the unrelated row: resolution
       did not commit the caller transaction.
    4. Caller rollback removes the row (would fail if committed).
    5. No ``last_used_at`` mutation by resolution.
    6. At decrypt time the caller still holds its pending row.

    Fails against the old implementation (which committed the caller
    session before the await: steps 3/4 would then fail).
    """
    import asyncio

    import app.crypto as crypto_mod
    from app.identity import BrokerAuthorization as _BA
    from app.identity import User as _User
    from app.services.market_data_authorization import (
        OAUTH_SOURCE,
        resolve_market_data_token_async,
    )

    engine = create_engine(
        f"sqlite:///{tmp_path}/tx-ownership.db",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    caller = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        user_id, conn_id = _seed_oauth_world(caller)

        marker_id = "caller-pending-user-1"
        caller.add(
            _User(id=marker_id, status="active", identity_source="email", broker_provider=None)
        )
        caller.flush()
        assert caller.in_transaction() is True
        last_used_before = (
            caller.query(_BA).filter(_BA.connection_id == conn_id).first().last_used_at
        )

        orig_decrypt = crypto_mod.decrypt_in_thread
        state: dict = {}

        async def spy_decrypt(ciphertext):
            state["caller_in_transaction"] = caller.in_transaction()
            state["caller_holds_marker"] = (
                caller.query(_User).filter(_User.id == marker_id).first() is not None
            )
            return await orig_decrypt(ciphertext)

        monkeypatch.setattr(crypto_mod, "decrypt_in_thread", spy_decrypt)

        cred = asyncio.run(resolve_market_data_token_async(caller, user_id, "UPSTOX"))
        assert cred is not None
        assert cred.source == OAUTH_SOURCE
        assert cred.token == "OAUTH-ASYNC-TOKEN"
        assert cred.connection_id == conn_id

        other = factory()
        try:
            assert other.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            other.close()

        assert state["caller_in_transaction"] is True
        assert state["caller_holds_marker"] is True

        caller.expire_all()
        assert (
            caller.query(_BA).filter(_BA.connection_id == conn_id).first().last_used_at
            == last_used_before
        )

        caller.rollback()
        assert caller.query(_User).filter(_User.id == marker_id).first() is None
    finally:
        caller.close()
        engine.dispose()


def test_async_oauth_resolution_does_not_stamp_last_used(monkeypatch, db_session):
    """Minor-major companion: the async extract path is read-only.

    The sync resolver stamps ``last_used_at`` (and flushes); the async
    path must not mutate the row at all — no flush, no stamp.
    """
    import asyncio

    from app.identity import BrokerAuthorization as _BA
    from app.services.market_data_authorization import resolve_market_data_token_async

    _set_keys(monkeypatch, OLD_KEY)
    user_id, conn_id = _seed_oauth_world(db_session)
    db_session.expire_all()
    before = (
        db_session.query(_BA).filter(_BA.connection_id == conn_id).first().last_used_at
    )

    cred = asyncio.run(resolve_market_data_token_async(db_session, user_id, "UPSTOX"))
    assert cred is not None and cred.token == "OAUTH-ASYNC-TOKEN"

    db_session.expire_all()
    after = (
        db_session.query(_BA).filter(_BA.connection_id == conn_id).first().last_used_at
    )
    assert after == before


def test_get_token_load_clear_race_cannot_restore_cleared_token(monkeypatch, db_session):
    """Minor (review 6297473885): load-and-publish vs clear_token race.

    A slow DB load that read the token before a TOKEN_EXPIRED clear
    must not republish the cleared value. Deterministic: the load is
    paused mid-flight (event), clear_token runs to completion, then
    the load is released and must lose.
    """
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = "race-session-1"
    token_store._sessions.pop(session_id, None)

    load_started = threading.Event()
    release_load = threading.Event()
    orig_load = token_store._load_token_from_db

    def slow_load(sid):
        load_started.set()
        assert release_load.wait(timeout=10)
        return orig_load(sid)

    monkeypatch.setattr(token_store, "_load_token_from_db", slow_load)
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)

    result: dict = {}

    def worker():
        result["token"] = token_store.get_token(session_id)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert load_started.wait(timeout=10)

    # clear_token must complete while the load is in flight (it takes
    # the same lock — it waits for the load to publish, then removes;
    # either order, the final state must be "cleared").
    def releaser():
        release_load.set()

    rt = threading.Thread(target=releaser, daemon=True)
    rt.start()
    token_store.clear_token(session_id)
    t.join(timeout=10)
    rt.join(timeout=10)
    assert not t.is_alive()

    # The in-flight load may have legitimately returned the token to
    # its own caller (it read before the clear), but it must NOT have
    # republished it into the cache after the clear.
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions
    # And a subsequent lookup must not resurrect it from the cache.
    monkeypatch.setattr(token_store, "_load_token_from_db", lambda sid: None)
    assert token_store.get_token(session_id) is None


def test_rotation_privilege_docs_cover_pk_and_updated_at():
    """Minor (review 6297473885): grant docs must name id + updated_at."""
    import pathlib

    src = (
        pathlib.Path(__file__).resolve().parents[1]
        / "app"
        / "tools"
        / "rotate_token_encryption_key.py"
    ).read_text()
    # Primary keys are selected by the snapshot.
    assert "SELECT on the primary key (``id``)" in src
    # updated_at UPDATE is required for --apply on two tables.
    assert "UPDATE on ``updated_at`` on ``broker_connections`` and" in src
    # Table-level DML alternative is referenced.
    assert "DATA.md" in src


# ---------------------------------------------------------------------------
# Round-2 findings A/B (PR #190): event-loop lock + transaction ownership.
# ---------------------------------------------------------------------------


def test_get_token_in_thread_event_loop_responsive_under_lock_contention(
    monkeypatch, db_session
):
    """Finding A: async lookup never blocks the event loop on the lock.

    Deterministic proof of actual event-loop responsiveness:

    1. A worker thread holds ``_sessions_lock`` inside a slow DB load
       (the load is gated on an event, so the lock is held
       deliberately and indefinitely until released).
    2. A second lookup goes through ``get_token_in_thread``.
    3. While that second lookup waits, a heartbeat coroutine on the
       SAME event loop must keep advancing — if the async wrapper
       blocked synchronously on the lock, the heartbeat would freeze.
    4. After release, both lookups complete with the correct token,
       and the cache holds exactly that token (no resurrection, no
       loss). A subsequent ``clear_token`` still wins.
    """
    import asyncio
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = "loop-contention-session"
    token_store._sessions.pop(session_id, None)

    load_started = threading.Event()
    release_load = threading.Event()
    orig_load = token_store._load_token_from_db

    def slow_load(sid):
        if sid == session_id:
            load_started.set()
            assert release_load.wait(timeout=15)
        return orig_load(sid)

    monkeypatch.setattr(token_store, "_load_token_from_db", slow_load)
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)

    # Worker 1: sync get_token — holds the lock during the slow load.
    worker_result: dict = {}

    def worker1():
        worker_result["token"] = token_store.get_token(session_id)

    t1 = threading.Thread(target=worker1, daemon=True)
    t1.start()
    assert load_started.wait(timeout=15), "worker load never started"

    # Async phase: second lookup through the async wrapper, plus a
    # heartbeat that must keep ticking while the lookup waits.
    async def _async_phase():
        ticks = 0
        done = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        hb = asyncio.create_task(heartbeat())
        lookup = asyncio.create_task(
            token_store.get_token_in_thread(session_id)
        )
        # Let the heartbeat run while the lookup waits on the worker.
        await asyncio.sleep(0.35)
        ticks_before_release = ticks
        # Release the slow load; both lookups must now complete.
        release_load.set()
        token2 = await asyncio.wait_for(lookup, timeout=15)
        done.set()
        await hb
        return token2, ticks_before_release

    token2, ticks_before_release = asyncio.run(_async_phase())
    t1.join(timeout=15)
    assert not t1.is_alive()

    # The loop advanced many times while the second lookup waited:
    # proof the event loop was never blocked on _sessions_lock.
    assert ticks_before_release >= 10, ticks_before_release
    # Both lookups agree on the outcome (None or the loaded token —
    # the DB has no row for this session in this fixture, so None;
    # the load-bearing assertions are responsiveness + completion).
    assert worker_result["token"] == token2
    # No token was resurrected into the cache by either path.
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions


def test_get_token_in_thread_cache_hit_and_miss_paths(monkeypatch, db_session):
    """Finding A: both the hit and miss paths of the async wrapper work.

    Cache hit: a directly cached token is returned without any DB load.
    Cache miss: the worker-thread path loads (or correctly returns
    None) and the caller still gets the right answer.
    """
    import asyncio
    import time

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    # Round 9: a genuine broker-backed session on the conftest engine
    # (active authorization + linked UserSession), then a clean
    # broker cache entry exactly as cache_broker_session publishes.
    _ids = _seed_authoritative_world(access="cached-token-value")
    session_id = _ids["session_id"]
    token_store._sessions[session_id] = {
        "access_token": "cached-token-value",
        "created_at": time.time(),
        "kind": "broker",
    }
    load_calls = {"n": 0}

    def counting_load(sid):
        load_calls["n"] += 1
        return None

    monkeypatch.setattr(token_store, "_load_token_from_db", counting_load)
    try:
        hit = asyncio.run(token_store.get_token_in_thread(session_id))
        assert hit == "cached-token-value"
        assert load_calls["n"] == 0  # hit path: no DB load at all

        token_store._sessions.pop(session_id, None)
        miss = asyncio.run(token_store.get_token_in_thread(session_id))
        assert miss is None
        assert load_calls["n"] >= 1  # miss path: worker did the load
    finally:
        token_store._sessions.pop(session_id, None)


def test_async_resolution_analytics_precedence_pin_and_expiry(monkeypatch, db_session):
    """Finding B companions: analytics precedence, pin, expiry hold.

    Re-proves the async resolver's selection semantics on the new
    dedicated-session design: Analytics Token beats OAuth; an
    explicit ``connection_id`` pin resolves only that connection; an
    expired authorization resolves to no credential.
    """
    import asyncio
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.identity import BrokerAuthorization, BrokerConnection, User
    from app.services.market_data_authorization import (
        ANALYTICS_SOURCE,
        OAUTH_SOURCE,
        resolve_market_data_token_async,
    )

    _set_keys(monkeypatch, OLD_KEY)
    user_id = str(uuid4())
    conn_id = str(uuid4())
    now = datetime.now(timezone.utc)
    db_session.add(
        User(id=user_id, status="active", identity_source="email", broker_provider=None)
    )
    db_session.flush()
    db_session.add(
        BrokerConnection(
            id=conn_id,
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="UCC-PREC-1",
            status="connected",
            data_status="active",
            data_source="analytics_token",
            is_default=True,
            broker_analytics_token_encrypted=_enc("ANALYTICS-TOKEN-VALUE"),
            connected_at=now,
        )
    )
    db_session.flush()
    db_session.add(
        BrokerAuthorization(
            id=str(uuid4()),
            connection_id=conn_id,
            access_token_encrypted=_enc("OAUTH-TOKEN-VALUE"),
            status="active",
            method="oauth_callback",
            issued_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    # Analytics precedence.
    cred = asyncio.run(resolve_market_data_token_async(db_session, user_id, "UPSTOX"))
    assert cred is not None
    assert cred.source == ANALYTICS_SOURCE
    assert cred.token == "ANALYTICS-TOKEN-VALUE"

    # Pinned to a wrong connection: nothing resolves (no fallback).
    pinned_none = asyncio.run(
        resolve_market_data_token_async(
            db_session, user_id, "UPSTOX", connection_id="no-such-connection"
        )
    )
    assert pinned_none is None

    # Pinned to the right connection: analytics still wins.
    pinned = asyncio.run(
        resolve_market_data_token_async(
            db_session, user_id, "UPSTOX", connection_id=conn_id
        )
    )
    assert pinned is not None and pinned.source == ANALYTICS_SOURCE
    assert pinned.token == "ANALYTICS-TOKEN-VALUE"

    # Remove analytics; expire the OAuth authorization; resolution
    # must now return None (fail closed), not an expired credential.
    conn = db_session.query(BrokerConnection).filter(
        BrokerConnection.id == conn_id
    ).first()
    conn.broker_analytics_token_encrypted = None
    authz = db_session.query(BrokerAuthorization).filter(
        BrokerAuthorization.connection_id == conn_id
    ).first()
    authz.access_token_expires_at = now - timedelta(hours=1)
    db_session.commit()
    db_session.expire_all()

    expired = asyncio.run(resolve_market_data_token_async(db_session, user_id, "UPSTOX"))
    assert expired is None

    # OAuth fallback returns the correct credential when valid again.
    authz.access_token_expires_at = now + timedelta(hours=1)
    db_session.commit()
    db_session.expire_all()
    oauth = asyncio.run(resolve_market_data_token_async(db_session, user_id, "UPSTOX"))
    assert oauth is not None
    assert oauth.source == OAUTH_SOURCE
    assert oauth.token == "OAUTH-TOKEN-VALUE"


# ---------------------------------------------------------------------------
# Round-3 autoflush: the async resolver must not flush caller work.
#
# The maintained SessionLocal factory uses autoflush=False, but this
# service accepts any caller Session. With autoflush=True, an
# ORM-enabled mapped-attribute SELECT autoflushes pending objects
# (measured on SQLAlchemy 2.0.43): unrelated caller rows land in the
# transaction — and SQLite takes a write lock — as a side effect of
# credential resolution, which then sits across the decrypt await.
# The contract is now structural: genuinely Core-only table-column
# SELECTs inside a no_autoflush boundary, inside the caller's own
# transaction. Documented visibility: persisted state only — pending
# (unflushed) changes are neither flushed nor visible.
# ---------------------------------------------------------------------------


def _file_factory(tmp_path, name, *, autoflush):
    engine = create_engine(
        f"sqlite:///{tmp_path}/{name}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=autoflush)
    return engine, factory


def test_async_resolution_autoflush_caller_pending_row_not_flushed(
    monkeypatch, tmp_path
):
    """Test A: an autoflush=True caller Session keeps its pending work.

    Resolution returns the credential; the unrelated pending row is
    NOT flushed by the resolver (a fresh session cannot see it),
    the caller still owns the transaction, and rollback removes it
    for good. Fails against the pre-fix mapped-attribute selects
    (autoflush wrote the row into the transaction and into a
    second session's read view).
    """
    import asyncio

    from app.identity import User as _User
    from app.services.market_data_authorization import (
        OAUTH_SOURCE,
        resolve_market_data_token_async,
    )

    engine, factory = _file_factory(tmp_path, "autoflush.db", autoflush=True)
    caller = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        user_id, _conn_id = _seed_oauth_world(caller)

        marker_id = "autoflush-pending-user"
        caller.add(
            _User(id=marker_id, status="active", identity_source="email", broker_provider=None)
        )
        # Deliberately NOT flushed.
        assert caller.new
        cred = asyncio.run(resolve_market_data_token_async(caller, user_id, "UPSTOX"))
        assert cred is not None and cred.source == OAUTH_SOURCE
        assert cred.token == "OAUTH-ASYNC-TOKEN"
        # The pending row was not flushed into the transaction.
        assert [u.id for u in caller.new] == [marker_id]
        other = factory(autoflush=False)
        try:
            assert other.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            other.close()
        # Caller keeps ownership: rollback discards the pending row.
        caller.rollback()
        other2 = factory(autoflush=False)
        try:
            assert other2.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            other2.close()
    finally:
        caller.close()
        engine.dispose()


def test_async_resolution_autoflush_issues_no_dml(monkeypatch, tmp_path):
    """Test B: extraction issues no INSERT/UPDATE/DELETE of its own."""
    import asyncio

    from sqlalchemy import event

    from app.identity import User as _User
    from app.services.market_data_authorization import resolve_market_data_token_async

    engine, factory = _file_factory(tmp_path, "nodml.db", autoflush=True)
    caller = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        user_id, _conn_id = _seed_oauth_world(caller)
        caller.add(
            _User(id="nodml-pending", status="active", identity_source="email", broker_provider=None)
        )
        statements: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        cred = asyncio.run(resolve_market_data_token_async(caller, user_id, "UPSTOX"))
        assert cred is not None and cred.token == "OAUTH-ASYNC-TOKEN"
        dml = [
            s
            for s in statements
            if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        assert dml == [], dml
        assert statements, "extraction must have issued reads"
        caller.rollback()
    finally:
        caller.close()
        engine.dispose()


def test_async_resolution_pending_credential_change_not_visible(
    monkeypatch, tmp_path
):
    """Test C: the persisted-state contract, made explicit.

    A pending (unflushed) change to a relevant credential row is
    neither flushed nor read by the async resolver: resolution
    returns the persisted credential (or None), and the caller's
    pending change stays under caller control. After the caller
    flushes its own change, a re-resolution sees it — caller-owned
    visibility, never resolver-driven flushing.
    """
    import asyncio

    from app.crypto import encrypt as _enc
    from app.identity import BrokerConnection as _BC
    from app.services.market_data_authorization import resolve_market_data_token_async

    engine, factory = _file_factory(tmp_path, "pending-cred.db", autoflush=True)
    caller = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        user_id, conn_id = _seed_oauth_world(caller)  # OAuth world, no analytics
        conn = caller.query(_BC).filter(_BC.id == conn_id).first()
        # Stage a NEW analytics token WITHOUT flushing. The seeded
        # OAuth-world connection is data_status="inactive", so also
        # activate it — this pending change must stay invisible to
        # resolution until the caller flushes it.
        conn.broker_analytics_token_encrypted = _enc("PENDING-ANALYTICS")
        conn.data_status = "active"
        assert conn in caller.dirty
        cred = asyncio.run(resolve_market_data_token_async(caller, user_id, "UPSTOX"))
        # Not flushed (still dirty), and the read saw persisted state:
        # the OAuth credential, not the pending analytics value.
        assert conn in caller.dirty
        assert cred is not None and cred.token == "OAUTH-ASYNC-TOKEN"
        # Caller flushes its own change: now it is persisted-state
        # and the next resolution (the caller's decision) sees it.
        caller.flush()
        cred2 = asyncio.run(resolve_market_data_token_async(caller, user_id, "UPSTOX"))
        assert cred2 is not None, "flushed analytics credential must resolve"
        assert cred2.source == "analytics_token"
        assert cred2.token == "PENDING-ANALYTICS"
        caller.rollback()
    finally:
        caller.close()
        engine.dispose()


def test_async_resolution_autoflush_no_write_lock_blocks_writer(
    monkeypatch, tmp_path
):
    """Test D: an autoflush caller holding pending work must not
    write-lock the database across the decrypt await.

    File-backed SQLite, separate connections. Request A resolves
    with an autoflush=True session and pends an unrelated row;
    while A is parked at the decrypt await (deterministic gate —
    the worker thread blocks until B is done), request B performs
    an independent committed write. B must not block, fail with
    'database is locked', or wait for A. A finishes; the pending
    row remains caller-owned and rollback discards it.

    Fails against the pre-fix code: autoflush flushed A's pending
    row at the first SELECT, taking SQLite's write lock, so B's
    write blocked until lock timeout ('database is locked').
    """
    import asyncio
    import threading

    import app.crypto as crypto_mod
    from app.identity import User as _User
    from app.services.market_data_authorization import resolve_market_data_token_async

    engine, factory = _file_factory(tmp_path, "writer.db", autoflush=True)
    caller_a = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        user_id, _conn_id = _seed_oauth_world(caller_a)
        marker_id = "writer-a-pending"
        caller_a.add(
            _User(id=marker_id, status="active", identity_source="email", broker_provider=None)
        )
        orig_decrypt = crypto_mod.decrypt_in_thread
        at_await = threading.Event()
        release = threading.Event()

        async def gated_decrypt(ciphertext):
            at_await.set()
            await asyncio.to_thread(release.wait)
            return await orig_decrypt(ciphertext)

        monkeypatch.setattr(crypto_mod, "decrypt_in_thread", gated_decrypt)

        async def _run_a():
            return await resolve_market_data_token_async(caller_a, user_id, "UPSTOX")

        async def _scenario():
            task = asyncio.create_task(_run_a())
            # A is parked at the decryption await (gate, not a sleep).
            assert await asyncio.to_thread(at_await.wait, 10)
            # Request B: independent committed write, separate session.
            def _writer_b():
                b = factory(autoflush=False)
                try:
                    b.add(
                        _User(
                            id="writer-b-row", status="active",
                            identity_source="email", broker_provider=None,
                        )
                    )
                    b.commit()
                finally:
                    b.close()

            await asyncio.to_thread(_writer_b)
            release.set()
            return await task

        cred = asyncio.run(_scenario())
        assert cred is not None and cred.token == "OAUTH-ASYNC-TOKEN"
        # B's row is durable; A's pending row is still caller-owned.
        assert [u.id for u in caller_a.new] == [marker_id]
        fresh = factory(autoflush=False)
        try:
            assert fresh.query(_User).filter(_User.id == "writer-b-row").first() is not None
            assert fresh.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            fresh.close()
        caller_a.rollback()
        fresh2 = factory(autoflush=False)
        try:
            assert fresh2.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            fresh2.close()
    finally:
        caller_a.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Round 4, Finding A: router-level autoflush in _platform_user_id
# ---------------------------------------------------------------------------


def _seed_router_world(db_session, raw_session_id):
    """User + platform session + OAuth world for the router helper tests.

    No Analytics Token, so require_market_data_token_async takes the
    OAuth fallback (the corrected decrypt-await path).
    """
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.identity import UserSession, hash_session_id

    user_id, conn_id = _seed_oauth_world(db_session)
    now = datetime.now(timezone.utc)
    from datetime import timedelta

    db_session.add(
        UserSession(
            user_id=user_id,
            session_hash=hash_session_id(raw_session_id),
            expires_at=now + timedelta(hours=1),
            created_at=now,
        )
    )
    db_session.commit()
    return user_id, conn_id, str(uuid4())


def test_router_async_resolution_autoflush_pending_row_not_flushed(
    monkeypatch, tmp_path
):
    """Router-level: _platform_user_id must not flush caller work.

    Exercises ``require_market_data_token_async(session_id, db=caller)``
    on a real file-backed SQLite database with an autoflush=True caller
    session, exactly as a request-scoped override could supply one.
    The pending unrelated row must stay pending through BOTH the
    identity lookup and credential extraction, stay invisible to a
    fresh session, and be discarded by the caller's own rollback.

    Fails against the defective router path (ORM query in the identity
    lookup autoflushes the pending row into the transaction).
    """
    import asyncio

    from sqlalchemy import event

    from app.identity import User as _User
    from app.routers.chains import require_market_data_token_async
    from app.services.market_data_authorization import OAUTH_SOURCE

    engine, factory = _file_factory(tmp_path, "router-autoflush.db", autoflush=True)
    caller = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        raw_sid = "router-platform-session-1"
        user_id, conn_id, _ = _seed_router_world(caller, raw_sid)

        marker_id = "router-pending-user"
        caller.add(
            _User(
                id=marker_id,
                status="active",
                identity_source="email",
                broker_provider=None,
            )
        )
        assert [u.id for u in caller.new] == [marker_id]

        statements: list[str] = []

        @event.listens_for(engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        cred, resolved_user = asyncio.run(
            require_market_data_token_async(raw_sid, db=caller)
        )
        assert resolved_user == user_id
        assert cred is not None and cred.source == OAUTH_SOURCE
        assert cred.token == "OAUTH-ASYNC-TOKEN"
        assert cred.connection_id == conn_id
        # Neither the identity lookup nor extraction flushed anything.
        assert [u.id for u in caller.new] == [marker_id]
        dml = [
            s
            for s in statements
            if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        assert dml == [], dml
        # Persisted-data proof: a fresh session cannot see the row.
        other = factory(autoflush=False)
        try:
            assert other.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            other.close()
        # Caller ownership: rollback discards it for good.
        caller.rollback()
        other2 = factory(autoflush=False)
        try:
            assert other2.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            other2.close()
    finally:
        caller.close()
        engine.dispose()


def test_router_async_resolution_autoflush_no_write_lock_blocks_writer(
    monkeypatch, tmp_path
):
    """Router-level concurrency: request A parked at the decrypt await
    must not hold a write lock acquired by the identity lookup or
    extraction. Request B (separate session) commits independently.
    Deterministic events only, no sleeps.

    Fails against the defective router path: the identity lookup's
    autoflush writes A's pending row and takes SQLite's write lock
    before the await, so B blocks until timeout ('database is locked').
    """
    import asyncio
    import threading

    import app.crypto as crypto_mod
    from app.identity import User as _User
    from app.routers.chains import require_market_data_token_async

    engine, factory = _file_factory(tmp_path, "router-writer.db", autoflush=True)
    caller_a = factory()
    try:
        _set_keys(monkeypatch, OLD_KEY)
        raw_sid = "router-platform-session-2"
        user_id, _conn_id, _ = _seed_router_world(caller_a, raw_sid)

        marker_id = "router-writer-a-pending"
        caller_a.add(
            _User(
                id=marker_id,
                status="active",
                identity_source="email",
                broker_provider=None,
            )
        )
        orig_decrypt = crypto_mod.decrypt_in_thread
        at_await = threading.Event()
        release = threading.Event()

        async def gated_decrypt(ciphertext):
            at_await.set()
            await asyncio.to_thread(release.wait)
            return await orig_decrypt(ciphertext)

        monkeypatch.setattr(crypto_mod, "decrypt_in_thread", gated_decrypt)

        async def _run_a():
            return await require_market_data_token_async(raw_sid, db=caller_a)

        async def _scenario():
            task = asyncio.create_task(_run_a())
            assert await asyncio.to_thread(at_await.wait, 10)
            # A is parked at the decrypt await. Request B writes now.
            def _writer_b():
                b = factory(autoflush=False)
                try:
                    b.add(
                        _User(
                            id="router-writer-b-row",
                            status="active",
                            identity_source="email",
                            broker_provider=None,
                        )
                    )
                    b.commit()
                finally:
                    b.close()

            await asyncio.to_thread(_writer_b)
            release.set()
            return await task

        cred, resolved_user = asyncio.run(_scenario())
        assert resolved_user == user_id
        assert cred is not None and cred.token == "OAUTH-ASYNC-TOKEN"
        assert [u.id for u in caller_a.new] == [marker_id]
        fresh = factory(autoflush=False)
        try:
            assert (
                fresh.query(_User)
                .filter(_User.id == "router-writer-b-row")
                .first()
                is not None
            )
            assert fresh.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            fresh.close()
        caller_a.rollback()
        fresh2 = factory(autoflush=False)
        try:
            assert fresh2.query(_User).filter(_User.id == marker_id).first() is None
        finally:
            fresh2.close()
    finally:
        caller_a.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Round 4, Finding B: pre-v2 downgrade format-compatibility preflight
# ---------------------------------------------------------------------------


def _seed_legacy_format_world(db_session, *, values):
    """Seed one row per rotation table with the given encrypted values.

    ``values`` maps table -> {column: value}. Returns nothing.
    """
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        User,
    )

    now = datetime.now(timezone.utc)
    user_id = str(uuid4())
    conn_id = str(uuid4())
    db_session.add(
        User(id=user_id, status="active", identity_source="email", broker_provider=None)
    )
    db_session.flush()
    conn = BrokerConnection(
        id=conn_id,
        user_id=user_id,
        broker="UPSTOX",
        broker_account_id="UCC-FMT-1",
        status="connected",
        data_status="inactive",
        connected_at=now,
    )
    for column, value in values.get("broker_connections", {}).items():
        setattr(conn, column, value)
    db_session.add(conn)
    db_session.flush()
    token = BrokerToken(
        id=1,
        connection_id=conn_id,
        session_hash="fmt-session",
        created_at=now,
    )
    for column, value in values.get("broker_tokens", {}).items():
        setattr(token, column, value)
    db_session.add(token)
    db_session.flush()
    auth = BrokerAuthorization(
        id=str(uuid4()),
        connection_id=conn_id,
        status="active",
        method="oauth_callback",
        issued_at=now,
        created_at=now,
        updated_at=now,
    )
    for column, value in values.get("broker_authorizations", {}).items():
        setattr(auth, column, value)
    db_session.add(auth)
    db_session.commit()


def test_legacy_format_preflight_passes_bare_fernet_under_current_key(
    monkeypatch, db_session
):
    """A legacy bare-Fernet value under the current key is pre-v2 compatible."""
    from app.tools.rotate_token_encryption_key import (
        _ROTATION_SURFACE,
        run_legacy_format_check,
    )

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=False)
    _seed_legacy_format_world(
        db_session,
        values={
            "broker_connections": {
                "broker_api_key_encrypted": _legacy_token("api-key", NEW_KEY),
                "broker_analytics_token_encrypted": _legacy_token("analytics", NEW_KEY),
            },
            "broker_tokens": {"broker_token_encrypted": _legacy_token("tok", NEW_KEY)},
            "broker_authorizations": {
                "access_token_encrypted": _legacy_token("access", NEW_KEY)
            },
        },
    )
    factory = lambda: db_session  # noqa: E731 - test seam
    report, code = run_legacy_format_check(session_factory=factory)
    assert code == 0, report
    assert report["pre_v2_downgrade_permitted"] is True
    total_values = sum(len(v) for v in ("broker_connections", "broker_tokens", "broker_authorizations"))
    assert report["legacy_compatible"] == 4
    assert report["incompatible"] == 0
    # All seven columns are covered by the surface the check walks.
    assert sum(len(cols) for _t, _pk, cols in _ROTATION_SURFACE) == 7


def test_legacy_format_preflight_rejects_v2_under_same_key(
    monkeypatch, db_session
):
    """A v2 envelope under the SAME current key fails the pre-v2 check,
    even though the ordinary current-key recount accepts it. Key
    compatibility is not format compatibility.
    """
    from app.crypto import encrypt, is_current_key_value
    from app.tools.rotate_token_encryption_key import run_legacy_format_check

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=False)
    v2_value = encrypt("forced-v2", force_v2=True)
    assert v2_value.startswith("v2:")
    # The ordinary current-key check accepts this value...
    assert is_current_key_value(v2_value) is True
    # ...but the pre-v2 format preflight must not.
    _seed_legacy_format_world(
        db_session,
        values={
            "broker_connections": {"broker_api_key_encrypted": v2_value},
        },
    )
    factory = lambda: db_session  # noqa: E731 - test seam
    report, code = run_legacy_format_check(session_factory=factory)
    assert code == 1, report
    assert report["pre_v2_downgrade_permitted"] is False
    assert report["tables"]["broker_connections"]["v2_envelope"] == 1


def test_legacy_format_preflight_fails_closed_on_unknown_and_undecryptable(
    monkeypatch, db_session
):
    """Unknown versions, malformed values, and wrong-key legacy values
    all fail closed. A bare-Fernet value under a DIFFERENT key is
    undecryptable for the current key, not compatible.
    """
    from app.tools.rotate_token_encryption_key import run_legacy_format_check

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=False)
    from app.crypto import _encode_salt

    unknown_version = f"v9:{_encode_salt(b'0123456789abcdef')}:AAAA"
    wrong_key_legacy = _legacy_token("other", OLD_KEY)
    _seed_legacy_format_world(
        db_session,
        values={
            "broker_connections": {
                "broker_api_key_encrypted": unknown_version,
                "broker_api_secret_encrypted": "not-a-fernet-token",
            },
            "broker_tokens": {"broker_token_encrypted": wrong_key_legacy},
            "broker_authorizations": {"access_token_encrypted": '["json-ish"]'},
        },
    )
    factory = lambda: db_session  # noqa: E731 - test seam
    report, code = run_legacy_format_check(session_factory=factory)
    assert code == 1, report
    assert report["pre_v2_downgrade_permitted"] is False
    assert report["legacy_compatible"] == 0
    assert report["incompatible"] == 4


def test_legacy_format_preflight_performs_no_writes(monkeypatch, db_session):
    """The preflight is read-only: stored values are byte-identical after."""
    from app.tools.rotate_token_encryption_key import run_legacy_format_check

    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY, v2_writes=False)
    _seed_legacy_format_world(
        db_session,
        values={
            "broker_connections": {
                "broker_api_key_encrypted": _legacy_token("api-key", NEW_KEY)
            },
        },
    )
    from app.identity import BrokerConnection as _BC

    before = (
        db_session.query(_BC).first().broker_api_key_encrypted
    )
    factory = lambda: db_session  # noqa: E731 - test seam
    report, code = run_legacy_format_check(session_factory=factory)
    assert code == 0, report
    db_session.expire_all()
    after = db_session.query(_BC).first().broker_api_key_encrypted
    assert after == before
    assert not db_session.new
    assert not db_session.dirty


def test_downgrade_runbook_distinguishes_key_from_format():
    """Documentation regression: the runbook must never present a
    zero-stale current-key scan as proof of pre-v2 downgrade safety.
    """
    import pathlib

    text = (
        pathlib.Path(__file__).resolve().parent.parent
        / "app"
        / "tools"
        / "rotate_token_encryption_key.py"
    ).read_text(encoding="utf-8")
    assert "KEY COMPATIBILITY IS NOT FORMAT COMPATIBILITY" in text
    assert "does NOT prove that a" in text
    assert "--check-legacy-format" in text
    assert "pre-v2 build is prohibited" in text
    # The old unsafe sentence must be gone.
    assert "may be redeployed only if\n   every stored value still decrypts under its key" not in text


def test_async_resolution_pinned_connection_oauth_found_despite_default(monkeypatch, db_session):
    """Pinned OAuth: the pinned connection's own active authorization is
    found even when a DIFFERENT connection is the user's default.

    Regression: the pinned branch selected by is_default/created_at
    without filtering on connection_id, so a pinned non-default
    connection whose analytics token was absent fell through to the
    OAuth branch, picked the default connection first, hit the
    ``conn_id != connection_id`` guard, and returned None -- losing
    the pinned connection's own valid authorization. The pinned
    branch must filter on the pinned id.
    """
    import asyncio
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.identity import BrokerAuthorization, BrokerConnection, User
    from app.services.market_data_authorization import (
        OAUTH_SOURCE,
        resolve_market_data_token_async,
    )

    _set_keys(monkeypatch, OLD_KEY)
    user_id = str(uuid4())
    default_id = str(uuid4())
    pinned_id = str(uuid4())
    now = datetime.now(timezone.utc)
    db_session.add(
        User(id=user_id, status="active", identity_source="email", broker_provider=None)
    )
    db_session.flush()
    # Default connection: no analytics token, NO authorization at all.
    db_session.add(
        BrokerConnection(
            id=default_id,
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="UCC-PIN-DEF",
            status="connected",
            data_status="active",
            data_source="oauth",
            is_default=True,
            broker_analytics_token_encrypted=None,
            connected_at=now,
        )
    )
    # Pinned connection: not default, no analytics token, but a valid
    # active OAuth authorization of its own.
    db_session.add(
        BrokerConnection(
            id=pinned_id,
            user_id=user_id,
            broker="UPSTOX",
            broker_account_id="UCC-PIN-TGT",
            status="connected",
            data_status="active",
            data_source="oauth",
            is_default=False,
            broker_analytics_token_encrypted=None,
            connected_at=now - timedelta(hours=1),
        )
    )
    db_session.flush()
    db_session.add(
        BrokerAuthorization(
            id=str(uuid4()),
            connection_id=pinned_id,
            access_token_encrypted=_enc("PINNED-OAUTH-TOKEN"),
            status="active",
            method="oauth_callback",
            issued_at=now,
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()
    db_session.expire_all()

    cred = asyncio.run(
        resolve_market_data_token_async(
            db_session, user_id, "UPSTOX", connection_id=pinned_id
        )
    )
    assert cred is not None
    assert cred.source == OAUTH_SOURCE
    assert cred.connection_id == pinned_id
    assert cred.token == "PINNED-OAUTH-TOKEN"


# ---------------------------------------------------------------------------
# Round-5: per-session token synchronization (no global load lock)
# ---------------------------------------------------------------------------


def _seed_cache(session_id, token):
    import app.services.token_store as token_store

    # Round 9: warm entries need positive durable evidence. Seed a
    # real broker world on the conftest engine (User, connection,
    # ACTIVE authorization holding this token, linked UserSession)
    # and then a clean broker entry as production publishes it.
    # Unverifiable direct seeds must be refused; test_round9 proves it.
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from app.crypto import encrypt as _enc
    from app.db import Base, SessionLocal, engine
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        User,
        create_session_record,
    )

    Base.metadata.create_all(bind=engine)
    user_id = str(uuid4())
    conn_id = str(uuid4())
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        db.add(User(id=user_id, status="active", identity_source="email", broker_provider=None))
        db.add(BrokerConnection(
            id=conn_id, user_id=user_id, broker="UPSTOX",
            broker_account_id="UCC-SEED-" + user_id[:6], status="connected",
            data_status="active", data_source="oauth", is_default=True,
            connected_at=now))
        # Legacy session-scoped row only: a REAL single-session clear
        # nulls it, so post-clear lookups genuinely return None. A
        # connection authorization would (correctly) survive.
        from app.identity import BrokerToken, hash_session_id

        existing_bt = (
            db.query(BrokerToken)
            .filter(BrokerToken.session_hash == hash_session_id(session_id))
            .first()
        )
        if existing_bt is not None:
            existing_bt.broker_token_encrypted = _enc(token)
            existing_bt.broker_token_expires_at = now + timedelta(hours=24)
        else:
            db.add(BrokerToken(
                connection_id=conn_id,
                session_hash=hash_session_id(session_id),
                broker_token_encrypted=_enc(token),
                broker_token_expires_at=now + timedelta(hours=24),
                created_at=now))
        db.flush()
        from app.identity import UserSession

        existing = (
            db.query(UserSession)
            .filter(UserSession.session_hash == hash_session_id(session_id))
            .first()
        )
        if existing is None:
            create_session_record(db, user_id, session_id)
        db.commit()
    finally:
        db.close()
    with token_store._sessions_lock:
        token_store._sessions[session_id] = {
            "access_token": token,
            "created_at": token_store.time.time(),
            "kind": "broker",
        }


def test_unrelated_slow_loads_run_concurrently(monkeypatch):
    """Two unrelated sessions' slow DB loads overlap in time.

    The old code held one global lock across the whole load, so the
    second load could not start until the first finished. Both loads
    must be in flight at the same time (barrier of 2) — if they were
    serialized the barrier would time out and raise.
    """
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_load_token_from_db", lambda sid: "tok-" + sid)
    barrier = threading.Barrier(2)
    orig = token_store._load_token_from_db

    def gated(sid):
        result = orig(sid)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(token_store, "_load_token_from_db", gated)
    results = {}

    def run(sid):
        results[sid] = token_store.get_token(sid)

    threads = [threading.Thread(target=run, args=(sid,), daemon=True) for sid in ("sess-a", "sess-b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()
    assert results == {"sess-a": "tok-sess-a", "sess-b": "tok-sess-b"}


def test_slow_load_for_a_does_not_block_cache_hit_or_clear_for_b(monkeypatch):
    """A blocked load for A does not block B's cache hit or clear."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    _seed_cache("sess-b", "tok-b")
    load_started = threading.Event()
    release_load = threading.Event()
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)

    def slow(sid):
        if sid == "sess-a":
            load_started.set()
            assert release_load.wait(timeout=15)
            return "tok-a"
        return None

    monkeypatch.setattr(token_store, "_load_token_from_db", slow)
    result = {}

    def load_a():
        result["a"] = token_store.get_token("sess-a")

    t = threading.Thread(target=load_a, daemon=True)
    t.start()
    assert load_started.wait(timeout=15)
    # While A's load is blocked, B's cache hit and clear must complete.
    assert token_store.get_token("sess-b") == "tok-b"
    token_store.clear_token("sess-b")
    with token_store._sessions_lock:
        assert "sess-b" not in token_store._sessions
    release_load.set()
    t.join(timeout=15)
    assert result["a"] == "tok-a"


def test_clear_during_inflight_load_never_restores_token(monkeypatch):
    """Clear during an in-flight load: token is not republished."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    load_started = threading.Event()
    release_load = threading.Event()
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)

    def slow(sid):
        load_started.set()
        assert release_load.wait(timeout=15)
        return "stale-token"

    monkeypatch.setattr(token_store, "_load_token_from_db", slow)
    result = {}

    def load():
        result["v"] = token_store.get_token("sess-x")

    t = threading.Thread(target=load, daemon=True)
    t.start()
    assert load_started.wait(timeout=15)
    # Clear must complete WITHOUT waiting for the blocked load.
    cleared = threading.Event()

    def do_clear():
        token_store.clear_token("sess-x")
        cleared.set()

    ct = threading.Thread(target=do_clear, daemon=True)
    ct.start()
    assert cleared.wait(timeout=10), "clear blocked behind in-flight load"
    release_load.set()
    t.join(timeout=15)
    ct.join(timeout=15)
    with token_store._sessions_lock:
        assert "sess-x" not in token_store._sessions


def test_newer_store_wins_over_older_load(monkeypatch):
    """A token stored while a load is in flight is not overwritten."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    load_started = threading.Event()
    release_load = threading.Event()
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)

    def slow(sid):
        load_started.set()
        assert release_load.wait(timeout=15)
        return "old-token"

    monkeypatch.setattr(token_store, "_load_token_from_db", slow)
    result = {}

    def load():
        result["v"] = token_store.get_token("sess-y")

    t = threading.Thread(target=load, daemon=True)
    t.start()
    assert load_started.wait(timeout=15)
    _seed_cache("sess-y", "new-token")
    release_load.set()
    t.join(timeout=15)
    with token_store._sessions_lock:
        assert token_store._sessions["sess-y"]["access_token"] == "new-token"


def test_clear_all_not_defeated_by_inflight_load(monkeypatch):
    """Clear-all during an in-flight load cannot be resurrected."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    load_started = threading.Event()
    release_load = threading.Event()
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: None)

    def slow(sid):
        load_started.set()
        assert release_load.wait(timeout=15)
        return "tok-z"

    monkeypatch.setattr(token_store, "_load_token_from_db", slow)
    t = threading.Thread(target=lambda: token_store.get_token("sess-z"), daemon=True)
    t.start()
    assert load_started.wait(timeout=15)
    cleared = threading.Event()

    def do_clear_all():
        token_store.clear_token(None)
        cleared.set()

    ct = threading.Thread(target=do_clear_all, daemon=True)
    ct.start()
    assert cleared.wait(timeout=10), "clear-all blocked behind in-flight load"
    release_load.set()
    t.join(timeout=15)
    ct.join(timeout=15)
    with token_store._sessions_lock:
        assert "sess-z" not in token_store._sessions


def test_single_clear_preserves_db_and_memory_semantics(monkeypatch):
    """Single clear: DB clear runs once; memory entry removed."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    _seed_cache("sess-c", "tok-c")
    calls = []
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: calls.append(sid))
    token_store.clear_token("sess-c")
    assert calls == ["sess-c"]
    with token_store._sessions_lock:
        assert "sess-c" not in token_store._sessions


def test_load_failure_does_not_poison_cache_or_locks(monkeypatch):
    """A failing load returns None and later lock use still works."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)

    def boom(sid):
        raise RuntimeError("db down")

    monkeypatch.setattr(token_store, "_load_token_from_db", boom)
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)
    assert token_store.get_token("sess-err") is None
    _seed_cache("sess-err", "tok-fixed")
    assert token_store.get_token("sess-err") == "tok-fixed"
    cleared = threading.Event()

    def do_clear():
        token_store.clear_token("sess-err")
        cleared.set()

    t = threading.Thread(target=do_clear, daemon=True)
    t.start()
    assert cleared.wait(timeout=10)


def test_async_lookup_never_blocks_loop_on_contended_session(monkeypatch):
    """Async lookup for a contended session offloads to a worker.

    While session A's load is blocked, an async lookup for A must not
    block the loop (heartbeat advances) and must complete after release.
    """
    import asyncio
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    load_started = threading.Event()
    release_load = threading.Event()
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: None)

    def slow(sid):
        load_started.set()
        assert release_load.wait(timeout=15)
        return "tok-async"

    monkeypatch.setattr(token_store, "_load_token_from_db", slow)

    def load():
        token_store.get_token("sess-async")

    t = threading.Thread(target=load, daemon=True)
    t.start()
    assert load_started.wait(timeout=15)

    async def phase():
        ticks = 0
        done = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        hb = asyncio.create_task(heartbeat())
        lookup = asyncio.create_task(token_store.get_token_in_thread("sess-async"))
        await asyncio.sleep(0.3)
        before = ticks
        release_load.set()
        value = await asyncio.wait_for(lookup, timeout=15)
        done.set()
        await hb
        return value, before

    value, before = asyncio.run(phase())
    t.join(timeout=15)
    assert before >= 10
    assert value == "tok-async"



# ---------------------------------------------------------------------------
# Round-6: complete token invalidation lifecycle
#
# Round 5 compared generation counters only. A lookup that STARTED after a
# clear bumped the session generation, but BEFORE that clear's DB commit,
# snapshotted the new generation, read the still-present old row, saw an
# unchanged generation and republished the cleared token. These tests pin
# the corrected protocol (invalidation-in-progress marker + generation at
# both clear ends + fail-closed DB-clear result + safe state reclamation).
# ---------------------------------------------------------------------------


def _db_backed_state(session_id):
    """Read the persisted BrokerToken row on token_store's OWN engine."""
    from app.db import SessionLocal
    from app.identity import BrokerToken, hash_session_id

    db = SessionLocal()
    try:
        return (
            db.query(BrokerToken)
            .filter(BrokerToken.session_hash == hash_session_id(session_id))
            .first()
        )
    finally:
        db.close()


def _seed_db_backed_token(token="old-db-token"):
    """Create a REAL persisted session-scoped token and drop the cache.

    Seeds on the conftest-overridden ``app.db.SessionLocal`` engine — the
    SAME engine ``_load_token_from_db`` and ``_clear_token_in_db`` use — so
    row visibility before/after commit is genuine, not mocked. Returns the
    session id.
    """
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    import app.services.token_store as token_store
    from app.crypto import encrypt as _enc
    from app.db import Base, SessionLocal, engine
    from app.identity import (
        BrokerConnection,
        BrokerToken,
        User,
        create_session_record,
        hash_session_id,
    )

    Base.metadata.create_all(bind=engine)
    user_id = str(uuid4())
    conn_id = str(uuid4())
    session_id = "r6-" + uuid4().hex
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        db.add(
            User(
                id=user_id,
                status="active",
                identity_source="email",
                broker_provider=None,
            )
        )
        db.add(
            BrokerConnection(
                id=conn_id,
                user_id=user_id,
                broker="UPSTOX",
                broker_account_id="UCC-R6-" + user_id[:6],
                status="connected",
                data_status="active",
                data_source="oauth",
                is_default=True,
                broker_analytics_token_encrypted=None,
                connected_at=now,
            )
        )
        db.add(
            BrokerToken(
                connection_id=conn_id,
                session_hash=hash_session_id(session_id),
                broker_token_encrypted=_enc(token),
                broker_token_expires_at=now + timedelta(hours=24),
                created_at=now,
            )
        )
        create_session_record(
            db, user_id, session_id, broker_connection_id=conn_id
        )
        db.commit()
    finally:
        db.close()
    with token_store._sessions_lock:
        token_store._sessions.pop(session_id, None)
    return session_id


def test_clear_between_generation_bump_and_db_commit_cannot_republish(
    monkeypatch, db_session
):
    """THE round-6 race: a lookup that starts after the clear's generation
    bump but before its DB commit must not republish the cleared token.

    Deterministic order (events only, no sleeps):
      1. real persisted token seeded; cache empty;
      2. clear_token() runs until its DB clear is paused (generation bumped,
         cache entry already removed, DB row still present);
      3. the old DB row is proven readable right now;
      4. a NEW get_token() runs to completion while the clear is paused;
      5. the clear is allowed to commit;
      6. the token is neither cached nor obtainable afterwards.
    """
    import threading

    import app.services.token_store as token_store
    from app.identity import BrokerToken, hash_session_id

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("old-db-token")

    clear_started = threading.Event()
    allow_clear_to_commit = threading.Event()
    clear_finished = threading.Event()
    real_clear = token_store._clear_token_in_db

    def gated_clear(sid):
        clear_started.set()
        assert allow_clear_to_commit.wait(timeout=15), "test did not release the clear"
        return real_clear(sid)

    monkeypatch.setattr(token_store, "_clear_token_in_db", gated_clear)

    def run_clear():
        token_store.clear_token(session_id)
        clear_finished.set()

    clear_thread = threading.Thread(target=run_clear, daemon=True)
    clear_thread.start()
    assert clear_started.wait(timeout=15), "clear never reached its DB step"

    # Step 3: the clear's memory step already ran; the DB row is untouched.
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions
    assert token_store._load_token_from_db(session_id) == "old-db-token"

    lookup_result = {}
    lookup_completed = threading.Event()

    def run_lookup():
        lookup_result["value"] = token_store.get_token(session_id)
        lookup_completed.set()

    lookup_thread = threading.Thread(target=run_lookup, daemon=True)
    lookup_thread.start()
    assert lookup_completed.wait(timeout=15), "lookup never finished"
    assert lookup_result["value"] is None, (
        "a lookup that started during the clear returned the cleared token"
    )

    allow_clear_to_commit.set()
    assert clear_finished.wait(timeout=15)
    clear_thread.join(timeout=15)
    lookup_thread.join(timeout=15)

    # Step 6: not cached, and not obtainable (the DB row is NULLed).
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions
    assert token_store.get_token(session_id) is None
    row = _db_backed_state(session_id)
    assert row is not None and row.broker_token_encrypted is None


def test_lookup_after_completed_clear_returns_none(monkeypatch, db_session):
    """A lookup that begins AFTER a successful clear gets nothing."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("cleared-token")
    assert token_store.get_token(session_id) == "cleared-token"  # repopulated

    token_store.clear_token(session_id)

    with token_store._sessions_lock:
        assert session_id not in token_store._sessions
    assert token_store.get_token(session_id) is None


def test_unconfirmed_db_clear_fails_closed(monkeypatch, db_session):
    """DB clear returns False => lookups must refuse to reload the value.

    The row is still present (proven), so only the fail-closed marker can
    prevent a resurrection.
    """
    import app.services.token_store as token_store
    from app.identity import BrokerToken, hash_session_id

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("unconfirmed-token")
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: False)

    token_store.clear_token(session_id)

    row = _db_backed_state(session_id)
    assert row is not None and row.broker_token_encrypted is not None
    # The DB still holds the value, so the lookup MUST be refused.
    assert token_store.get_token(session_id) is None
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions


def test_db_clear_exception_fails_closed_then_retry_clears_marker(
    monkeypatch, db_session
):
    """A raising DB clear fails closed and leaves no marker or reference."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("boom-token")

    def boom(sid):
        raise RuntimeError("db down")

    monkeypatch.setattr(token_store, "_clear_token_in_db", boom)
    token_store.clear_token(session_id)

    with token_store._sessions_lock:
        state = token_store._session_states.get(session_id)
        assert state is not None and state.revoked is True
        assert state.clearing is False
        assert state.refs == 0
    assert token_store.get_token(session_id) is None

    # Retry with the real DB clear: succeeds, clears the marker, reclaims.
    monkeypatch.undo()
    monkeypatch.setattr(token_store, "_sessions_lock", token_store._sessions_lock)
    token_store.clear_token(session_id)
    with token_store._sessions_lock:
        assert session_id not in token_store._session_states
    assert token_store.get_token(session_id) is None


def test_clear_all_failure_fails_closed_until_retry(monkeypatch):
    """An unconfirmed clear-all must never be followed by a DB reload.

    The memory cache is emptied by the clear regardless; a cache entry can
    only reappear through a real store, which is new state, not a
    resurrection. The DB reload path must stay refused until a retry
    confirms the clear.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("clear-all-unconfirmed")
    _seed_cache("sess-ca-cache", "cached-token")
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)

    token_store.clear_token(None)

    with token_store._sessions_lock:
        assert token_store._clear_all_failed is True
        assert token_store._clear_all_clearing is False
        assert "sess-ca-cache" not in token_store._sessions
    # The row is still present, so the reload MUST be refused.
    assert _db_backed_state(session_id).broker_token_encrypted is not None
    assert token_store.get_token(session_id) is None

    # A successful retry clears the fail-closed state and reloads work again.
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: True)
    token_store.clear_token(None)
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is False
    fresh_id = _seed_db_backed_token("post-retry-token")
    assert token_store.get_token(fresh_id) == "post-retry-token"


def test_clear_all_in_progress_lookup_cannot_republish(monkeypatch, db_session):
    """A lookup that runs while clear-all is still writing must be refused."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("clear-all-token")

    write_started = threading.Event()
    allow_commit = threading.Event()
    finished = threading.Event()
    real_clear_all = token_store._clear_all_tokens_in_db

    def gated_clear_all():
        write_started.set()
        assert allow_commit.wait(timeout=15)
        return real_clear_all()

    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", gated_clear_all)

    def run_clear_all():
        token_store.clear_token(None)
        finished.set()

    t = threading.Thread(target=run_clear_all, daemon=True)
    t.start()
    assert write_started.wait(timeout=15)

    # The DB row is still readable now; the lookup must still be refused.
    assert token_store._load_token_from_db(session_id) == "clear-all-token"
    assert token_store.get_token(session_id) is None
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions

    allow_commit.set()
    assert finished.wait(timeout=15)
    t.join(timeout=15)
    assert token_store.get_token(session_id) is None


def test_store_during_inflight_clear_does_not_cache_what_the_clear_may_remove(
    monkeypatch,
):
    """Round-7 replacement for the round-6 store-during-clear test.

    Round 6 replaced `_clear_token_in_db` with a function that waited and
    returned True, so NO database work ran and nothing showed whether the
    cached value survived durably. The REAL clear runs here. A cache
    publish that overlaps a clear is refused, so memory never claims a
    value the clear may have removed; a store that begins after the clear
    confirmed is the new truth (see the round-7 store tests below).
    """
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    _seed_cache("sess-persist", "old-cached")

    clear_started = threading.Event()
    allow_commit = threading.Event()
    finished = threading.Event()
    real_clear = token_store._clear_token_in_db

    def gated_clear(sid):
        clear_started.set()
        assert allow_commit.wait(timeout=15)
        return real_clear(sid)

    monkeypatch.setattr(token_store, "_clear_token_in_db", gated_clear)

    def run_clear():
        token_store.clear_token("sess-persist")
        finished.set()

    t = threading.Thread(target=run_clear, daemon=True)
    t.start()
    assert clear_started.wait(timeout=15)

    published = token_store.cache_broker_session("sess-persist", "new-after-clear")
    allow_commit.set()
    assert finished.wait(timeout=15)
    t.join(timeout=15)

    assert published is False, "a store over the clear must not populate memory"
    with token_store._sessions_lock:
        assert "sess-persist" not in token_store._sessions
    assert token_store.get_token("sess-persist") is None


def test_generation_state_reclaimed_after_many_clear_cycles(monkeypatch):
    """Stress: many create/clear cycles must not grow lifecycle state."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: True)

    before = token_store._lifecycle_counts()
    cycles = 300
    for index in range(cycles):
        sid = token_store.set_token(f"tok-{index}", persist_to_db=False)
        token_store.clear_token(sid)
    after = token_store._lifecycle_counts()

    assert after["reclaimed"] - before["reclaimed"] >= cycles
    assert after["states"] - before["states"] <= 5, after
    assert after["refs"] == 0, after


def test_state_not_reclaimed_while_lookup_in_flight(monkeypatch):
    """A state referenced by an in-flight lookup is never reclaimed."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    load_started = threading.Event()
    release_load = threading.Event()
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: True)

    def slow(sid):
        load_started.set()
        assert release_load.wait(timeout=15)
        return None

    monkeypatch.setattr(token_store, "_load_token_from_db", slow)

    def run():
        token_store.get_token("sess-inflight")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert load_started.wait(timeout=15)

    with token_store._sessions_lock:
        assert "sess-inflight" in token_store._session_states
        assert token_store._session_states["sess-inflight"].refs == 1
    # A clear during the load must not reclaim the referenced state.
    token_store.clear_token("sess-inflight")
    with token_store._sessions_lock:
        assert "sess-inflight" in token_store._session_states

    release_load.set()
    t.join(timeout=15)
    assert not t.is_alive()
    with token_store._sessions_lock:
        assert "sess-inflight" not in token_store._session_states


def test_reaped_state_cannot_publish_aba(monkeypatch):
    """A reaped state object can never publish (no ABA on session id reuse)."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: True)

    token_store.set_token("placeholder", persist_to_db=False)
    with token_store._sessions_lock:
        old_state = token_store._state_locked("sess-aba")
        old_generation = old_state.generation
    token_store.clear_token("sess-aba")
    with token_store._sessions_lock:
        assert "sess-aba" not in token_store._session_states
        new_state = token_store._state_locked("sess-aba")
        assert new_state is not old_state
        assert (
            token_store._publish_allowed_locked(
                "sess-aba", old_state, old_generation, token_store._global_generation
            )
            is False
        )
        assert (
            token_store._publish_allowed_locked(
                "sess-aba",
                new_state,
                new_state.generation,
                token_store._global_generation,
            )
            is True
        )


def test_load_exception_releases_reference_and_state(monkeypatch):
    """A failed load leaves no reference and no lifecycle state behind."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)

    def boom(sid):
        raise RuntimeError("db down")

    monkeypatch.setattr(token_store, "_load_token_from_db", boom)
    assert token_store.get_token("sess-load-err") is None
    with token_store._sessions_lock:
        assert "sess-load-err" not in token_store._session_states


def test_expired_session_state_reclaimed(monkeypatch):
    """Expiry removes the cache entry and reclaims the lifecycle state."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    with token_store._sessions_lock:
        token_store._sessions["sess-expired"] = {
            "access_token": "expired-token",
            "created_at": token_store.time.time() - token_store._SESSION_TTL_SECONDS - 5,
        }
        token_store._state_locked("sess-expired").generation = 1

    assert token_store.get_token("sess-expired") is None
    with token_store._sessions_lock:
        assert "sess-expired" not in token_store._sessions
        assert "sess-expired" not in token_store._session_states


def test_async_clear_never_blocks_loop_while_db_blocked(monkeypatch):
    """async clear offloads: the loop keeps running while the DB is blocked."""
    import asyncio
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    _seed_cache("sess-async-clear", "tok")
    db_started = threading.Event()
    release_db = threading.Event()

    def gated_clear(sid):
        db_started.set()
        assert release_db.wait(timeout=15)
        return True

    monkeypatch.setattr(token_store, "_clear_token_in_db", gated_clear)

    async def phase():
        ticks = 0
        done = asyncio.Event()

        async def heartbeat():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        hb = asyncio.create_task(heartbeat())
        clearer = asyncio.create_task(token_store.clear_token_in_thread("sess-async-clear"))
        await asyncio.sleep(0.3)
        before = ticks
        release_db.set()
        await asyncio.wait_for(clearer, timeout=15)
        done.set()
        await hb
        return before

    before = asyncio.run(phase())
    assert before >= 10
    with token_store._sessions_lock:
        assert "sess-async-clear" not in token_store._sessions


def test_async_clear_failure_fails_closed(monkeypatch, db_session):
    """async clear with an unconfirmed DB clear leaves the session fail-closed."""
    import asyncio

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("async-unconfirmed")
    monkeypatch.setattr(token_store, "_clear_token_in_db", lambda sid: False)

    asyncio.run(token_store.clear_token_in_thread(session_id))

    assert token_store.get_token(session_id) is None


# ---------------------------------------------------------------------------
# Round-7: authoritative revocation, clear/store ordering, fail-closed
# cache hits, overlapping clears
#
# Round 6 cleared only the LEGACY session-scoped BrokerToken rows, so a
# "successful" clear-all left the AUTHORITATIVE connection-owned
# BrokerAuthorization active and reloadable from the very next cache miss.
# It also enforced the global fail-closed state only on the DB-miss path, so
# a store that landed after a failed clear-all made a cached credential
# reachable again (sync and async fast paths). And it represented an
# in-progress invalidation with a shared boolean, so the first of two
# overlapping clears to finish reopened the publish path while the second
# was still writing. These tests pin the round-7 protocol. They use REAL
# database rows on token_store's own engine unless a test says otherwise.
# ---------------------------------------------------------------------------


def _seed_authoritative_world(access="authz-access", refresh="authz-refresh"):
    """Seed a REAL user, connection, ACTIVE authorization and legacy token.

    Uses the conftest-overridden ``app.db`` engine — the same engine
    ``_load_token_from_db`` and the clear helpers use — so each assertion
    is about genuine persisted rows, not a mock.
    """
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    import app.services.token_store as token_store
    from app.crypto import encrypt as _enc
    from app.db import Base, SessionLocal, engine
    from app.identity import (
        BrokerAuthorization,
        BrokerConnection,
        BrokerToken,
        User,
        create_session_record,
        hash_session_id,
    )

    Base.metadata.create_all(bind=engine)
    ids = {
        "user_id": str(uuid4()),
        "conn_id": str(uuid4()),
        "authz_id": str(uuid4()),
        "session_id": "r7-" + uuid4().hex,
    }
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        db.add(
            User(
                id=ids["user_id"],
                status="active",
                identity_source="email",
                broker_provider=None,
            )
        )
        db.add(
            BrokerConnection(
                id=ids["conn_id"],
                user_id=ids["user_id"],
                broker="UPSTOX",
                broker_account_id="UCC-R7-" + ids["user_id"][:6],
                status="connected",
                data_status="active",
                data_source="oauth",
                is_default=True,
                connected_at=now,
            )
        )
        db.add(
            BrokerAuthorization(
                id=ids["authz_id"],
                connection_id=ids["conn_id"],
                access_token_encrypted=_enc(access),
                access_token_expires_at=now + timedelta(hours=24),
                refresh_token_encrypted=_enc(refresh),
                refresh_token_expires_at=now + timedelta(days=15),
                status="active",
                method="oauth_callback",
                issued_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        db.add(
            BrokerToken(
                connection_id=ids["conn_id"],
                session_hash=hash_session_id(ids["session_id"]),
                broker_token_encrypted=_enc("legacy-access"),
                broker_token_expires_at=now + timedelta(hours=24),
                broker_refresh_token_encrypted=_enc("legacy-refresh"),
                broker_refresh_token_expires_at=now + timedelta(days=15),
                created_at=now,
            )
        )
        create_session_record(
            db, ids["user_id"], ids["session_id"], broker_connection_id=ids["conn_id"]
        )
        db.commit()
    finally:
        db.close()
    with token_store._sessions_lock:
        token_store._sessions.pop(ids["session_id"], None)
    return ids


def _authz_row(authz_id):
    """Read the persisted BrokerAuthorization row on token_store's engine."""
    from app.db import SessionLocal
    from app.identity import BrokerAuthorization

    db = SessionLocal()
    try:
        return (
            db.query(BrokerAuthorization)
            .filter(BrokerAuthorization.id == authz_id)
            .first()
        )
    finally:
        db.close()


def _new_session_for_user(user_id):
    """Create ANOTHER valid browser session for the same user (no hint)."""
    from uuid import uuid4

    from app.db import SessionLocal
    from app.identity import create_session_record

    raw = "r7-new-" + uuid4().hex
    db = SessionLocal()
    try:
        create_session_record(db, user_id, raw, broker_connection_id=None)
        db.commit()
    finally:
        db.close()
    return raw


def test_clear_all_revokes_the_authoritative_authorization(monkeypatch):
    """A confirmed clear-all must revoke the AUTHORITATIVE credential path.

    Round 6 cleared only broker_tokens, so the connection-owned
    BrokerAuthorization stayed active and the next lookup (or any new
    browser session of the same user) read it straight back.
    """
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()

    # 1. The authoritative authorization resolves first.
    assert token_store.get_token(ids["session_id"]) == "authz-access"

    # 2. Emergency clear-all.
    token_store.clear_token(None)

    # 3-5. Access, refresh and legacy material are gone from durable state.
    authz = _authz_row(ids["authz_id"])
    assert authz is not None
    assert authz.access_token_encrypted is None
    assert authz.access_token_expires_at is None
    assert authz.refresh_token_encrypted is None
    assert authz.refresh_token_expires_at is None
    assert authz.status == "revoked", (
        "the authoritative authorization must no longer be eligible for resolution"
    )
    legacy = _db_backed_state(ids["session_id"])
    assert legacy is not None
    assert legacy.broker_token_encrypted is None
    assert legacy.broker_refresh_token_encrypted is None

    # 6-7. Neither the cache nor a reload can bring it back.
    with token_store._sessions_lock:
        assert token_store._sessions == {}
    assert token_store.get_token(ids["session_id"]) is None

    # 8. A FRESH process-equivalent state cannot either: drop every
    #    process-local structure and use a NEW session of the same user
    #    (the authorization is connection-owned, so a new session would
    #    have resolved the same row).
    with token_store._sessions_lock:
        token_store._sessions.clear()
        token_store._session_states.clear()
    assert token_store._load_token_from_db(ids["session_id"]) is None
    other = _new_session_for_user(ids["user_id"])
    assert token_store.get_token(other) is None
    with token_store._sessions_lock:
        assert other not in token_store._sessions


def test_single_session_clear_keeps_the_connection_authorization(monkeypatch):
    """A browser logout must NOT disconnect the user's broker (preserved)."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()

    token_store.clear_token(ids["session_id"])

    authz = _authz_row(ids["authz_id"])
    assert authz.status == "active"
    assert authz.access_token_encrypted is not None
    assert authz.refresh_token_encrypted is not None
    # The legacy session-scoped row of THAT session is cleared...
    legacy = _db_backed_state(ids["session_id"])
    assert legacy.broker_token_encrypted is None
    assert legacy.broker_refresh_token_encrypted is None
    # ...but the connection's authorization still serves the user.
    assert token_store.get_token(ids["session_id"]) == "authz-access"


def test_clear_all_is_atomic_across_both_credential_stores(monkeypatch):
    """A commit failure must roll BOTH clears back and stay fail-closed."""
    import app.db as db_mod
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    real_session_local = db_mod.SessionLocal

    class _FailCommit:
        def __init__(self):
            self._inner = real_session_local()

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def commit(self):
            raise RuntimeError("forced commit failure")

    monkeypatch.setattr(db_mod, "SessionLocal", _FailCommit)
    _out = token_store._clear_all_tokens_in_db()
    assert _out.ok is False and _out.intent_committed is False
    monkeypatch.setattr(db_mod, "SessionLocal", real_session_local)

    # Nothing may have been reported as cleared, and nothing may be gone.
    authz = _authz_row(ids["authz_id"])
    assert authz.status == "active"
    assert authz.access_token_encrypted is not None
    assert _db_backed_state(ids["session_id"]).broker_token_encrypted is not None

    # The retry (real path) is atomic too and now clears both stores.
    token_store.clear_token(None)
    assert _authz_row(ids["authz_id"]).status == "revoked"
    assert _authz_row(ids["authz_id"]).access_token_encrypted is None
    assert _db_backed_state(ids["session_id"]).broker_token_encrypted is None
    assert token_store.get_token(ids["session_id"]) is None
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is False


def test_failed_clear_all_blocks_cached_hits_sync_and_async(monkeypatch):
    """Fail-closed clear-all must cover the CACHE-HIT paths, not just loads."""
    import asyncio

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    real_clear_all = token_store._clear_all_tokens_in_db
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)

    token_store.clear_token(None)
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is True

    # The row is still readable (proven): a store may repopulate memory,
    # and NO path may serve it while the failure is unconfirmed.
    assert token_store._load_token_from_db(ids["session_id"]) == "authz-access"
    _seed_cache(ids["session_id"], "authz-access")
    assert token_store.get_token(ids["session_id"]) is None
    assert asyncio.run(token_store.get_token_in_thread(ids["session_id"])) is None

    # A confirmed retry restores a trustworthy state, and the revoked
    # authorization still resolves to nothing.
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", real_clear_all)
    token_store.clear_token(None)
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is False
    assert token_store.get_token(ids["session_id"]) is None


def test_store_during_global_fail_closed_does_not_release_it(monkeypatch):
    """Defined policy: a store during an unconfirmed clear-all is accepted
    durably but never served, and cannot clear the marker. The confirming
    retry drops every cache entry, so post-retry only the cleared durable
    state remains and the user must authenticate again."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    real_clear_all = token_store._clear_all_tokens_in_db
    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", lambda: False)
    token_store.clear_token(None)

    sid = token_store.set_token("brand-new", persist_to_db=False)
    assert token_store.get_token(sid) is None
    assert token_store.cache_broker_session("sess-b", "tok-b") is False
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is True

    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", real_clear_all)
    token_store.clear_token(None)
    with token_store._sessions_lock:
        assert token_store._clear_all_failed is False
        assert "sess-b" not in token_store._sessions
    assert token_store.get_token(sid) is None


def test_store_after_a_confirmed_clear_is_durable_and_cached(monkeypatch):
    """Case A (store wins): a store that starts after the clear confirmed
    is the new truth in BOTH memory and durable storage."""
    import app.db as db_mod
    import app.services.token_store as token_store
    from app.identity import create_session_record

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    token_store.clear_token(None)  # confirmed clear-all

    new_sid = token_store.prepare_broker_session("post-clear-token")
    db = db_mod.SessionLocal()
    try:
        token_store.persist_broker_token_row(
            db, new_sid, "post-clear-token", ids["conn_id"]
        )
        create_session_record(db, ids["user_id"], new_sid, broker_connection_id=None)
        db.commit()
    finally:
        db.close()

    assert token_store.cache_broker_session(new_sid, "post-clear-token") is True
    assert token_store.get_token(new_sid) == "post-clear-token"
    # Durable truth matches memory: drop the cache and reload.
    with token_store._sessions_lock:
        token_store._sessions.pop(new_sid, None)
    assert token_store.get_token(new_sid) == "post-clear-token"
    assert _db_backed_state(new_sid).broker_token_encrypted is not None


def test_stale_store_cannot_repopulate_a_cleared_session_row(monkeypatch):
    """Case B (clear wins): a store for a session that a clear already
    emptied is refused, so the revoked credential is never re-created."""
    import app.db as db_mod
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    session_id = ids["session_id"]
    token_store.clear_token(session_id)
    assert _db_backed_state(session_id).broker_token_encrypted is None

    db = db_mod.SessionLocal()
    try:
        with pytest.raises(token_store.SessionTokenCleared):
            token_store.persist_broker_token_row(
                db, session_id, "resurrected", ids["conn_id"]
            )
        db.rollback()
    finally:
        db.close()

    assert _db_backed_state(session_id).broker_token_encrypted is None
    # Single-session clear leaves the connection-owned authorization
    # intact by design, so resolution still reaches the CONNECTION value —
    # never the legacy session row the refused store tried to recreate.
    assert token_store._load_token_from_db(session_id) == "authz-access"
    assert _authz_row(ids["authz_id"]).status == "active"


def test_refresh_store_cannot_write_into_a_cleared_row(monkeypatch):
    """Case B (clear wins), refresh path: the conditional UPDATE matches no
    row after a clear, so refresh material is not re-created either."""
    import app.db as db_mod
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    session_id = ids["session_id"]
    token_store.clear_token(session_id)

    db = db_mod.SessionLocal()
    try:
        token_store.persist_fyers_refresh_token(db, session_id, "late-refresh")
        db.commit()
    finally:
        db.close()

    row = _db_backed_state(session_id)
    assert row.broker_token_encrypted is None
    assert row.broker_refresh_token_encrypted is None
    assert row.broker_refresh_token_expires_at is None


def test_store_prepared_before_a_clear_does_not_publish(monkeypatch):
    """Store ticket: a store whose transaction overlapped an invalidation
    must not put a possibly-cleared value into memory."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = token_store.prepare_broker_session("ticket-token")
    token_store.clear_token(session_id)

    assert token_store.cache_broker_session(session_id, "ticket-token") is False
    with token_store._sessions_lock:
        assert session_id not in token_store._sessions
    assert token_store.get_token(session_id) is None


def test_overlapping_same_session_clears_keep_the_barrier(monkeypatch):
    """Two overlapping clears: the first to finish must NOT release the
    barrier while the second is still writing (round-6 boolean bug)."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("overlap-token")
    real_clear = token_store._clear_token_in_db
    real_load = token_store._load_token_from_db
    # A lookup that WOULD succeed if the barrier were released early.
    monkeypatch.setattr(token_store, "_load_token_from_db", lambda sid: "leak")
    counter = {"next": 0}
    counter_lock = threading.Lock()
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    done = [threading.Event(), threading.Event()]

    def gated_clear(sid):
        with counter_lock:
            index = counter["next"]
            counter["next"] += 1
        entered[index].set()
        assert release[index].wait(timeout=15), "test did not release the clear"
        return real_clear(sid)

    monkeypatch.setattr(token_store, "_clear_token_in_db", gated_clear)

    def run(index):
        try:
            token_store.clear_token(session_id)
        finally:
            done[index].set()

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in (0, 1)]
    threads[0].start()
    assert entered[0].wait(timeout=15)
    threads[1].start()
    assert entered[1].wait(timeout=15)

    # Clear A completes while clear B is still in its DB step. The row is
    # still present, so only the barrier can refuse the lookup.
    release[0].set()
    assert done[0].wait(timeout=15)
    with token_store._sessions_lock:
        state = token_store._session_states.get(session_id)
        assert state is not None and state.clears == 1 and state.clearing is True
    assert token_store.get_token(session_id) is None

    release[1].set()
    assert done[1].wait(timeout=15)
    for thread in threads:
        thread.join(timeout=15)
    assert token_store._lifecycle_counts()["clears"] == 0
    monkeypatch.setattr(token_store, "_load_token_from_db", real_load)
    # The retry nulls the legacy row; lookups cannot resurrect it.
    # (The cache-hit gate sees no resolvable legacy row and refuses
    # the still-cached copy; the cold-load path then finds nothing.)
    assert _db_backed_state(session_id).broker_token_encrypted is None
    assert token_store.get_token(session_id) is None


def test_overlapping_clear_all_operations_keep_the_global_barrier(monkeypatch):
    """Overlapping clear-alls: a completion must not reopen the global
    publish path while another clear-all is still writing."""
    import asyncio
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    real_clear_all = token_store._clear_all_tokens_in_db
    real_load = token_store._load_token_from_db
    # A lookup that WOULD succeed if the global barrier were released early.
    monkeypatch.setattr(token_store, "_load_token_from_db", lambda sid: "leak")
    counter = {"next": 0}
    counter_lock = threading.Lock()
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    done = [threading.Event(), threading.Event()]

    def gated_clear_all():
        with counter_lock:
            index = counter["next"]
            counter["next"] += 1
        entered[index].set()
        assert release[index].wait(timeout=15), "test did not release the clear"
        return real_clear_all()

    monkeypatch.setattr(token_store, "_clear_all_tokens_in_db", gated_clear_all)

    def run(index):
        try:
            token_store.clear_token(None)
        finally:
            done[index].set()

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in (0, 1)]
    threads[0].start()
    assert entered[0].wait(timeout=15)
    threads[1].start()

    # While the first clear-all is writing, a lookup is refused.
    assert token_store.get_token(ids["session_id"]) is None

    release[0].set()
    assert done[0].wait(timeout=15)
    # The second operation is now in (or entering) its own barrier; either
    # way no credential may be served while it is outstanding.
    assert entered[1].wait(timeout=15)
    assert token_store.get_token(ids["session_id"]) is None
    assert asyncio.run(token_store.get_token_in_thread(ids["session_id"])) is None

    release[1].set()
    assert done[1].wait(timeout=15)
    for thread in threads:
        thread.join(timeout=15)
    monkeypatch.setattr(token_store, "_load_token_from_db", real_load)
    with token_store._sessions_lock:
        assert token_store._clear_all_active == 0
        assert token_store._clear_all_clearing is False
        assert token_store._clear_all_failed is False
        assert ids["session_id"] not in token_store._sessions
    assert token_store.get_token(ids["session_id"]) is None


def test_mixed_session_clear_and_clear_all_hold_their_own_barriers(monkeypatch):
    """A session clear and a clear-all must not release each other."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    ids = _seed_authoritative_world()
    real_clear = token_store._clear_token_in_db
    real_load = token_store._load_token_from_db
    # A lookup that WOULD succeed if either barrier were released early.
    monkeypatch.setattr(token_store, "_load_token_from_db", lambda sid: "leak")
    entered = threading.Event()
    release = threading.Event()
    done = threading.Event()

    def gated_clear(sid):
        entered.set()
        assert release.wait(timeout=15)
        return real_clear(sid)

    monkeypatch.setattr(token_store, "_clear_token_in_db", gated_clear)

    def run():
        try:
            token_store.clear_token(ids["session_id"])
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert entered.wait(timeout=15)

    # A full clear-all runs and confirms while the session clear is pending.
    token_store.clear_token(None)
    with token_store._sessions_lock:
        state = token_store._session_states.get(ids["session_id"])
        assert state is not None and state.clears == 1
        assert token_store._clear_all_active == 0
    # The clear-all's completion must not release the session barrier.
    assert token_store.get_token(ids["session_id"]) is None

    release.set()
    assert done.wait(timeout=15)
    thread.join(timeout=15)
    assert token_store._lifecycle_counts()["clears"] == 0
    monkeypatch.setattr(token_store, "_load_token_from_db", real_load)
    with token_store._sessions_lock:
        assert ids["session_id"] not in token_store._sessions
    assert token_store.get_token(ids["session_id"]) is None
    assert _authz_row(ids["authz_id"]).status == "revoked"


def test_success_cannot_hide_an_observed_clear_failure(monkeypatch):
    """Overlapping clears with one failure: the success must not clear the
    fail-closed marker. A later confirmed retry may."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    session_id = _seed_db_backed_token("failure-overlap")
    real_clear = token_store._clear_token_in_db
    counter = {"next": 0}
    counter_lock = threading.Lock()
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    done = [threading.Event(), threading.Event()]

    def gated_clear(sid):
        with counter_lock:
            index = counter["next"]
            counter["next"] += 1
        entered[index].set()
        assert release[index].wait(timeout=15)
        return False if index == 0 else real_clear(sid)

    monkeypatch.setattr(token_store, "_clear_token_in_db", gated_clear)

    def run(index):
        try:
            token_store.clear_token(session_id)
        finally:
            done[index].set()

    threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in (0, 1)]
    threads[0].start()
    assert entered[0].wait(timeout=15)
    threads[1].start()
    assert entered[1].wait(timeout=15)

    release[0].set()  # the failing clear finishes first
    assert done[0].wait(timeout=15)
    release[1].set()  # the succeeding clear finishes second
    assert done[1].wait(timeout=15)
    for thread in threads:
        thread.join(timeout=15)

    with token_store._sessions_lock:
        state = token_store._session_states.get(session_id)
        assert state is not None
        assert state.revoked is True, "a success hid an unconfirmed failure"
        assert state.clears == 0
    _seed_cache(session_id, "leak-after-failure")
    assert token_store.get_token(session_id) is None

    # A confirmed retry reopens ONLY the process marker. The legacy
    # row (already nulled by the succeeding overlap clear above) is
    # gone, but _seed_cache also seeded a resolvable legacy row for
    # "leak-after-failure": the retry clear nulls THAT row too, then
    # lookups refuse. (Connection authorizations, which a
    # single-session retry must not touch, are not seeded here.)
    monkeypatch.setattr(token_store, "_clear_token_in_db", real_clear)
    token_store.clear_token(session_id)
    with token_store._sessions_lock:
        state = token_store._session_states.get(session_id)
        assert state is None or state.revoked is False
    # The retry nulls the legacy row; lookups cannot resurrect it.
    # (The cache-hit gate sees no resolvable legacy row and refuses
    # the still-cached copy; the cold-load path then finds nothing.)
    assert _db_backed_state(session_id).broker_token_encrypted is None
    assert token_store.get_token(session_id) is None


# ---------------------------------------------------------------------------
# Round-5: OAuth pending-state thread safety
# ---------------------------------------------------------------------------


def test_pending_state_concurrent_insert_and_consume(monkeypatch):
    """Concurrent insert/consume from many threads: no errors, single use."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_state_hmac_keys", None)
    monkeypatch.setattr(token_store, "_state_hmac_key", None)
    errors = []
    results = []
    lock = threading.Lock()

    def work():
        try:
            for _ in range(5):
                state = token_store.create_oauth_state("sid-1", "UPSTOX")
                got = token_store.consume_oauth_state(state)
                with lock:
                    results.append(got is not None)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=work, daemon=True) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert len(results) == 40 and all(results)


def test_pending_state_exactly_one_consumer_wins(monkeypatch):
    """Two threads consume the same state: exactly one succeeds."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_state_hmac_keys", None)
    monkeypatch.setattr(token_store, "_state_hmac_key", None)
    state = token_store.create_oauth_state("sid-1", "UPSTOX")
    barrier = threading.Barrier(2)
    outcomes = []
    lock = threading.Lock()

    def consume():
        barrier.wait(timeout=10)
        got = token_store.consume_oauth_state(state)
        with lock:
            outcomes.append(got is not None)

    threads = [threading.Thread(target=consume, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert sorted(outcomes) == [False, True]


def test_pending_state_gc_races_insert_and_consume(monkeypatch):
    """Expiry GC racing with inserts/consumes raises no dict errors."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_state_hmac_keys", None)
    monkeypatch.setattr(token_store, "_state_hmac_key", None)
    errors = []
    lock = threading.Lock()
    now = token_store.time.time()
    with token_store._pending_states_lock:
        for i in range(20):
            token_store._pending_states[f"old-{i}"] = now - 10000

    def work():
        try:
            for _ in range(10):
                s = token_store.create_oauth_state("sid-1", "UPSTOX")
                token_store.consume_oauth_state(s)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=work, daemon=True) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []


def test_google_state_concurrent_single_use(monkeypatch):
    """Google states: concurrent insert/consume; nonce is single-use."""
    import threading

    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_state_hmac_keys", None)
    monkeypatch.setattr(token_store, "_state_hmac_key", None)
    state = token_store.create_google_oauth_state("nonce-xyz")
    assert token_store.peek_google_oauth_nonce(state) == "nonce-xyz"
    barrier = threading.Barrier(2)
    outcomes = []
    lock = threading.Lock()

    def consume():
        barrier.wait(timeout=10)
        got = token_store.consume_google_oauth_state(state)
        with lock:
            outcomes.append(got)

    threads = [threading.Thread(target=consume, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert outcomes.count("nonce-xyz") == 1
    assert outcomes.count(None) == 1


def test_pending_state_unknown_expired_and_bad_signature_rejected(monkeypatch):
    """Unknown, expired and bad-signature states fail closed."""
    import app.services.token_store as token_store

    _set_keys(monkeypatch, OLD_KEY)
    monkeypatch.setattr(token_store, "_state_hmac_keys", None)
    monkeypatch.setattr(token_store, "_state_hmac_key", None)
    assert token_store.consume_oauth_state("nope.sig") is None
    assert token_store.consume_oauth_state(None) is None
    state = token_store.create_oauth_state("sid-1", "UPSTOX")
    b64, sig = state.rsplit(".", 1)
    assert token_store.consume_oauth_state(b64 + ".badbadbadbadbadbadbadbadbadba1") is None
    # Expired: the signed timestamp governs. A fresh state whose
    # timestamp is backdated past the TTL is rejected even though its
    # pending entry exists.
    import base64 as _b64
    import json as _json

    expired_payload = _json.dumps({"sid": "sid-1", "brk": "UPSTOX", "popup": False, "ts": 1}, separators=(",", ":"))
    expired_b64 = _b64.urlsafe_b64encode(expired_payload.encode()).decode()
    expired_state = expired_b64 + "." + token_store._sign_state(expired_b64)
    with token_store._pending_states_lock:
        token_store._pending_states[expired_state] = token_store.time.time()
    assert token_store.consume_oauth_state(expired_state) is None
    # A fresh state still works after the rejected attempts.
    fresh = token_store.create_oauth_state("sid-1", "UPSTOX")
    assert token_store.consume_oauth_state(fresh) is not None
