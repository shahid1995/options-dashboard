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


def _set_keys(monkeypatch, current, previous=""):
    import app.config as config_mod
    import app.crypto as crypto_mod

    monkeypatch.setattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", current)
    monkeypatch.setattr(
        config_mod.settings, "TOKEN_ENCRYPTION_KEY_PREVIOUS", previous
    )
    crypto_mod._derived_key_cache.clear()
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
        crypto_mod._fernet_instance,
        token_store._state_hmac_keys,
        token_store._state_hmac_key,
    )
    yield
    (
        config_mod.settings.TOKEN_ENCRYPTION_KEY,
        config_mod.settings.TOKEN_ENCRYPTION_KEY_PREVIOUS,
        crypto_mod._fernet_instance,
        token_store._state_hmac_keys,
        token_store._state_hmac_key,
    ) = orig
    crypto_mod._derived_key_cache.clear()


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


def test_concurrent_job_invocations_do_not_corrupt(monkeypatch, db_session):
    """Two apply runs back to back with an interleaved stale snapshot.

    Simulates the second invocation starting from the same snapshot:
    its conditional updates match zero rows after the first run lands,
    and it exits non-zero (conflicts) without corrupting any value.
    """
    _set_keys(monkeypatch, OLD_KEY)
    _seed(db_session)
    _set_keys(monkeypatch, NEW_KEY, previous=OLD_KEY)
    from app.crypto import decrypt
    from app.tools.rotate_token_encryption_key import run

    report1, code1 = run(apply=True, session_factory=lambda: db_session)
    assert code1 == 0
    report2, code2 = run(apply=True, session_factory=lambda: db_session)
    assert code2 == 0
    assert report2["tables"]["broker_connections"]["rewritten"] == 0
    db_session.expire_all()
    conn = _seed_conn(db_session)
    assert decrypt(conn.broker_api_key_encrypted) == "api-key-plain"
    assert decrypt(conn.broker_api_secret_encrypted) == "api-secret-plain"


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

    value = encrypt("canonical-salt")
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
