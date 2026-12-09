"""Tests for Phase 10.2B-1 encryption module (app.crypto).

Verifies Fernet encrypt/decrypt round-trip, key derivation,
error handling, and process-lifetime caching.
"""

import pytest
from cryptography.fernet import InvalidToken

from app.crypto import encrypt, decrypt, get_fernet


class TestFernetKeyDerivation:
    """Verify get_fernet() derives a valid Fernet instance."""

    def test_returns_fernet_instance(self):
        """get_fernet() must return a Fernet object."""
        from cryptography.fernet import Fernet
        assert isinstance(get_fernet(), Fernet)

    def test_caches_instance(self):
        """get_fernet() must return the same instance on repeated calls."""
        a = get_fernet()
        b = get_fernet()
        assert a is b

    def test_missing_key_raises(self):
        """get_fernet() must raise ValueError when TOKEN_ENCRYPTION_KEY is empty."""
        import app.crypto as crypto_mod
        import app.config as config_mod

        # Save original
        orig_key = getattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", "")
        orig_fernet = crypto_mod._fernet_instance
        try:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = ""
            crypto_mod._fernet_instance = None  # Reset cache
            with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY must be set"):
                get_fernet()
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            crypto_mod._fernet_instance = orig_fernet


class TestEncryptDecrypt:
    """Verify encrypt/decrypt round-trip."""

    def test_round_trip(self):
        """Encrypted value must decrypt to original plaintext."""
        plaintext = "sk-test-api-key-12345"
        encrypted = encrypt(plaintext)
        assert decrypt(encrypted) == plaintext

    def test_empty_string(self):
        """Empty strings must encrypt/decrypt correctly."""
        assert decrypt(encrypt("")) == ""

    def test_unicode(self):
        """Unicode strings must encrypt/decrypt correctly."""
        plaintext = "user@example.com — test"
        assert decrypt(encrypt(plaintext)) == plaintext

    def test_long_string(self):
        """Long strings (e.g. JWTs) must encrypt/decrypt correctly."""
        plaintext = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9." + "x" * 500
        assert decrypt(encrypt(plaintext)) == plaintext

    def test_produces_different_ciphertext(self):
        """Same plaintext must produce different ciphertext (random IV)."""
        plaintext = "same-key"
        a = encrypt(plaintext)
        b = encrypt(plaintext)
        assert a != b  # Fernet uses random IV
        # But both must decrypt to the same value
        assert decrypt(a) == decrypt(b) == plaintext

    def test_decrypt_wrong_key_raises(self):
        """Decrypting with a different key must raise InvalidToken."""
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = getattr(config_mod.settings, "TOKEN_ENCRYPTION_KEY", "")
        orig_fernet = crypto_mod._fernet_instance
        try:
            # Encrypt with current key
            encrypted = encrypt("secret-value")

            # Switch to different key
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "completely-different-key-xyz"
            crypto_mod._fernet_instance = None  # Reset cache

            with pytest.raises(InvalidToken):
                decrypt(encrypted)
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            crypto_mod._fernet_instance = orig_fernet

    def test_decrypt_corrupted_data_raises(self):
        """Decrypting corrupted ciphertext must raise InvalidToken."""
        with pytest.raises(InvalidToken):
            decrypt("not-a-valid-fernet-token")

    def test_decrypt_empty_string_raises(self):
        """Decrypting empty string must raise InvalidToken."""
        with pytest.raises(InvalidToken):
            decrypt("")


class TestCredentialEncryption:
    """Verify encryption works for realistic broker credential values."""

    def test_upstox_api_key(self):
        """Upstox API key format must encrypt/decrypt correctly."""
        key = "615b1297-d443-3b39-ba19-1927fbcdddc7"
        assert decrypt(encrypt(key)) == key

    def test_upstox_api_secret(self):
        """Upstox API secret format must encrypt/decrypt correctly."""
        secret = "abc123def456ghi789"
        assert decrypt(encrypt(secret)) == secret

    def test_fyers_app_id(self):
        """FYERS App ID format must encrypt/decrypt correctly."""
        app_id = "SPXXXXE7-100"
        assert decrypt(encrypt(app_id)) == app_id

    def test_fyers_secret_id(self):
        """FYERS Secret ID format must encrypt/decrypt correctly."""
        secret = "a1b2c3d4e5f6g7h8i9j0"
        assert decrypt(encrypt(secret)) == secret

    def test_analytics_token(self):
        """Upstox Analytics Token (long JWT-like string) must work."""
        token = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9." + "x" * 200
        assert decrypt(encrypt(token)) == token

    def test_access_token(self):
        """OAuth access token must encrypt/decrypt correctly."""
        token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.test"
        assert decrypt(encrypt(token)) == token

    def test_refresh_token(self):
        """FYERS refresh token must encrypt/decrypt correctly."""
        token = "eyJhbGciOiJIUzI1NiJ9.refresh_token_data_here"
        assert decrypt(encrypt(token)) == token


class TestVersionedCiphertextEnvelope:
    """Priority-A S2053 remediation: per-ciphertext salts, legacy compatibility.

    The legacy fixture below is built from the exact legacy algorithm (fixed
    salt, 480k PBKDF2 iterations, bare Fernet token) *independently* of
    app.crypto, so it proves stored production ciphertexts still decrypt.
    """

    LEGACY_SALT = b"strike-nova-10.2b-credential-encryption-v1"

    def _legacy_token(self, plaintext: str) -> str:
        import base64

        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

        from app.config import settings

        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self.LEGACY_SALT,
            iterations=480_000,
        )
        key = base64.urlsafe_b64encode(
            kdf.derive(settings.TOKEN_ENCRYPTION_KEY.encode("utf-8"))
        )
        return Fernet(key).encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def test_legacy_ciphertext_still_decrypts(self):
        legacy = self._legacy_token("legacy-broker-secret")
        assert not legacy.startswith("v2:")
        assert decrypt(legacy) == "legacy-broker-secret"

    def test_new_encryption_uses_the_versioned_envelope(self):
        token = encrypt("new-secret")
        version, salt, ciphertext = token.split(":", 2)
        assert version == "v2"
        assert salt and ciphertext

    def test_same_plaintext_gets_independent_salts_and_ciphertexts(self):
        a = encrypt("same-plaintext")
        b = encrypt("same-plaintext")
        assert a != b
        assert a.split(":")[1] != b.split(":")[1]
        assert decrypt(a) == decrypt(b) == "same-plaintext"

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda parts: ["v2", parts[1], parts[2][:-4] + "AAAA"],
            lambda parts: ["v2", "AAAA", parts[2]],
            lambda parts: ["v2", parts[1]],
            lambda parts: ["v3", parts[1], parts[2]],
            lambda parts: ["v2", parts[1], ""],
        ],
    )
    def test_tampered_or_malformed_envelopes_fail_closed(self, mutate):
        parts = encrypt("tamper-target").split(":", 2)
        with pytest.raises(InvalidToken):
            decrypt(":".join(mutate(parts)))

    def test_unsupported_version_is_rejected_before_derivation(self):
        with pytest.raises(InvalidToken, match="unsupported"):
            decrypt("v99:AAAA:BBBB")

    def test_a_wrong_key_decrypts_neither_format(self):
        import app.crypto as crypto_mod
        import app.config as config_mod

        legacy = self._legacy_token("legacy-value")
        current = encrypt("current-value")
        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_fernet = crypto_mod._fernet_instance
        try:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "a-totally-different-key"
            crypto_mod._fernet_instance = None
            with pytest.raises(InvalidToken):
                decrypt(legacy)
            with pytest.raises(InvalidToken):
                decrypt(current)
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            crypto_mod._fernet_instance = orig_fernet

    def test_no_secret_material_leaks_into_errors_or_repr(self):
        token = encrypt("super-secret-plaintext")
        salt = token.split(":")[1]
        assert "super-secret-plaintext" not in repr(token)
        try:
            decrypt("v2:" + salt + ":not-a-token")
        except InvalidToken as exc:
            message = str(exc)
            assert "super-secret-plaintext" not in message
            assert salt not in message
            assert "super-secret-plaintext" not in repr(exc)

    def test_decrypt_does_not_rewrite_or_re_encrypt_legacy_rows(self):
        legacy = self._legacy_token("in-place")
        assert decrypt(legacy) == "in-place"
        # The stored value is untouched: no implicit re-encryption/rotation.
        assert decrypt(legacy) == "in-place"
        assert not legacy.startswith("v2:")


class TestDerivationCacheThreadSafety:
    """Review 4810123889: the bounded v2 derivation cache was mutated without
    any lock while ``encrypt`` (a fresh salt per call) reaches it from
    threaded request handlers."""

    def test_every_cache_mutation_happens_under_the_lock(self, monkeypatch):
        import threading

        import app.crypto as crypto_mod

        unlocked = []

        class _GuardedCache(crypto_mod.OrderedDict):
            def __setitem__(self, key, value):
                if not crypto_mod._derived_key_lock.locked():
                    unlocked.append("setitem")
                super().__setitem__(key, value)

            def move_to_end(self, key, last=True):
                if not crypto_mod._derived_key_lock.locked():
                    unlocked.append("move_to_end")
                super().move_to_end(key, last)

            def popitem(self, last=True):
                if not crypto_mod._derived_key_lock.locked():
                    unlocked.append("popitem")
                return super().popitem(last)

        monkeypatch.setattr(crypto_mod, "_derived_key_cache", _GuardedCache())

        failures = []
        mismatches = []

        def worker():
            try:
                for _ in range(2):
                    token = encrypt("thread-safe-cache")
                    # No ``assert`` inside this guarded block: the ``except``
                    # below catches ``AssertionError`` too, so a failed
                    # round-trip would be recorded as a generic failure and
                    # never reported as the assertion it is (python:S5779).
                    # Record the mismatch and assert it outside the thread.
                    if decrypt(token) != "thread-safe-cache":
                        mismatches.append(token)
            except Exception as exc:  # pragma: no cover - reported below
                failures.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert failures == []
        assert mismatches == []
        assert unlocked == []
        assert len(crypto_mod._derived_key_cache) <= crypto_mod._MAX_DERIVED_KEYS


# ---------------------------------------------------------------------------
# Review 4853428050 — PBKDF2 must not block the event loop
# ---------------------------------------------------------------------------

def test_decrypt_in_thread_runs_derivation_off_event_loop_thread(monkeypatch):
    import asyncio
    import threading

    from app import crypto

    main_thread = threading.get_ident()
    seen = {}

    real_derive = crypto._derive_fernet

    def recording_derive(secret, salt):
        seen["ident"] = threading.get_ident()
        return real_derive(secret, salt)

    ciphertext = crypto.encrypt("event-loop-probe")
    # Cold cache for the decrypt: only the decrypt's derivation counts.
    crypto._derived_key_cache.clear()
    monkeypatch.setattr(crypto, "_derive_fernet", recording_derive)

    async def probe():
        return await crypto.decrypt_in_thread(ciphertext)

    result = asyncio.run(probe())
    assert result == "event-loop-probe"
    assert seen["ident"] != main_thread


def test_async_chain_handlers_offload_credential_resolution():
    """The async chains handlers await the offloaded resolver; the sync
    resolver must not be called directly on the event loop."""
    import inspect

    from app.routers import chains as chains_mod
    from app.api.v1 import chains as chains_v1

    for fn in (chains_mod.list_expiries, chains_mod.get_chain):
        assert inspect.iscoroutinefunction(fn)
        assert "require_market_data_token_async" in inspect.getsource(fn)
    for fn in (chains_v1.list_expiries, chains_v1.get_chain):
        assert inspect.iscoroutinefunction(fn)
        assert "require_market_data_token_async" in inspect.getsource(fn)
