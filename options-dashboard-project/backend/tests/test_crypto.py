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


class TestVersionedEnvelope:
    """Phase SonarCloud remediation: per-message random salt + backward compat."""

    def test_encrypt_returns_versioned_envelope_with_random_salt(self):
        import base64
        import app.crypto as crypto_mod

        a = encrypt("same-secret")
        b = encrypt("same-secret")
        assert a.startswith(crypto_mod.ENVELOPE_PREFIX)
        assert b.startswith(crypto_mod.ENVELOPE_PREFIX)
        # Different salts per encryption operation (S6505 / python:S2053).
        salt_a = a[len(crypto_mod.ENVELOPE_PREFIX):].split(":", 1)[0]
        salt_b = b[len(crypto_mod.ENVELOPE_PREFIX):].split(":", 1)[0]
        assert salt_a != salt_b
        assert len(base64.urlsafe_b64decode(salt_a)) == crypto_mod._SALT_BYTES
        # Both decrypt to the original plaintext.
        assert decrypt(a) == decrypt(b) == "same-secret"

    def test_round_trip_over_many_salts(self):
        for i in range(10):
            value = f"credential-{i}"
            assert decrypt(encrypt(value)) == value

    def test_legacy_fixed_salt_ciphertext_still_decrypts(self):
        """A historical bare Fernet token (fixed-salt v1) must remain readable."""
        import app.crypto as crypto_mod

        legacy = crypto_mod.get_fernet().encrypt(b"legacy-broker-secret").decode("utf-8")
        assert not legacy.startswith(crypto_mod.ENVELOPE_PREFIX)
        assert decrypt(legacy) == "legacy-broker-secret"

    def test_previous_key_decrypts_envelope_after_rotation(self):
        """Rotation: ciphertext under an old key stays readable via previous keys."""
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = getattr(config_mod.settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
        try:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "old-key-value"
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = ""
            under_old = encrypt("rotate-me")

            # Rotate: new current key, old key retired into previous keys.
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "new-key-value"
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = "old-key-value"
            assert decrypt(under_old) == "rotate-me"

            # A fresh write uses the new key and still round-trips.
            under_new = encrypt("rotate-me")
            assert decrypt(under_new) == "rotate-me"
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = orig_prev

    def test_previous_key_decrypts_legacy_token_after_rotation(self):
        """Rotation compatibility also covers historical fixed-salt tokens."""
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = getattr(config_mod.settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
        try:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "old-key-value"
            legacy = (
                crypto_mod._cached_fernet("old-key-value", crypto_mod._FIXED_SALT)
                .encrypt(b"legacy-rotated")
                .decode("utf-8")
            )

            config_mod.settings.TOKEN_ENCRYPTION_KEY = "new-key-value"
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = "old-key-value"
            assert decrypt(legacy) == "legacy-rotated"
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = orig_prev

    def test_unknown_key_fails_envelope_with_invalid_token(self):
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = getattr(config_mod.settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
        try:
            envelope = encrypt("bound-to-key")
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "different-key"
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = ""
            with pytest.raises(InvalidToken):
                decrypt(envelope)
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = orig_prev

    def test_malformed_envelopes_raise_invalid_token(self):
        import app.crypto as crypto_mod

        prefix = crypto_mod.ENVELOPE_PREFIX
        bad_envelopes = [
            prefix,                                    # no body
            f"{prefix}nosaltseparator",                # missing separator
            f"{prefix}:onlysalt",                      # missing token
            f"{prefix}not-base64!@@:{prefix}x",        # unnamed salt
            f"{prefix}AAAA:not-a-fernet-token",        # wrong salt length + bad token
            f"{prefix}c2FsdHNhbHRzYWx0c2FsdA:junk",     # 16-byte salt, bad token
        ]
        for bad in bad_envelopes:
            with pytest.raises(InvalidToken):
                decrypt(bad)

    def test_decrypt_requires_configured_key(self):
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        try:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = ""
            with pytest.raises(ValueError, match="TOKEN_ENCRYPTION_KEY must be set"):
                decrypt("snenc:v2:AAAA:token")
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key

class TestPreviousKeyRepresentation:
    """Preserve exact previous-key values across rotation (PR #233 review A).

    Contact: the legacy comma-separated form trimmed and split on commas, so a
    retired key containing a comma or meaningful surrounding whitespace could
    not decrypt its own ciphertext after rotation. The JSON array form keeps
    each element verbatim.
    """

    def _set_keys(self, config_mod, current, previous):
        config_mod.settings.TOKEN_ENCRYPTION_KEY = current
        config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = previous

    def _mint_v2(self, key):
        import app.crypto as crypto_mod
        salt = b"\x01" * 16
        token = crypto_mod._cached_fernet(key, salt).encrypt(b"secret-v2").decode("utf-8")
        import base64
        return f"{crypto_mod.ENVELOPE_PREFIX}{base64.urlsafe_b64encode(salt).decode()}:{token}"

    def _mint_legacy(self, key):
        import app.crypto as crypto_mod
        return crypto_mod._cached_fernet(key, crypto_mod._FIXED_SALT).encrypt(b"secret-v1").decode("utf-8")

    def test_json_array_round_trip_and_rotation_comma_key(self):
        import app.config as config_mod
        import app.crypto as crypto_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS
        try:
            old_key = "old,key"
            envelope = self._mint_v2(old_key)
            legacy = self._mint_legacy(old_key)

            # Rotate: new current key, retired old key listed in a JSON array.
            self._set_keys(config_mod, "new-key", '["old,key"]')
            assert crypto_mod.decrypt(envelope) == "secret-v2"
            assert crypto_mod.decrypt(legacy) == "secret-v1"
        finally:
            self._set_keys(config_mod, orig_key, orig_prev)

    def test_json_array_preserves_surrounding_whitespace_keys(self):
        import app.config as config_mod
        import app.crypto as crypto_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS
        try:
            old_key = " old-key "
            envelope = self._mint_v2(old_key)

            self._set_keys(config_mod, "new-key", '[" old-key "]')
            assert crypto_mod.decrypt(envelope) == "secret-v2"
        finally:
            self._set_keys(config_mod, orig_key, orig_prev)

    def test_legacy_comma_separated_form_still_works(self):
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS
        try:
            envelope = self._mint_v2("plain-old")
            self._set_keys(config_mod, "new-key", "plain-old, older-key")
            assert crypto_mod.decrypt(envelope) == "secret-v2"
        finally:
            self._set_keys(config_mod, orig_key, orig_prev)

    def test_comma_separated_form_cannot_preserve_comma_or_padding(self):
        """Documented limitation: legacy form trims; JSON form keeps exact."""
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS
        try:
            envelope = self._mint_v2("old,key")
            self._set_keys(config_mod, "new-key", "old,key")  # legacy form splits on the comma
            with pytest.raises(InvalidToken):
                crypto_mod.decrypt(envelope)
        finally:
            self._set_keys(config_mod, orig_key, orig_prev)

    def test_malformed_configuration_fails_closed(self):
        from app.crypto import CryptoConfigurationError
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS
        try:
            self._set_keys(config_mod, "new-key", "")
            # Malformed explicitly selected JSON fails closed
            for bad in ['json:[', 'json:["ok", 123]', 'json:[""]', 'json:{"k":"v"}']:
                config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = bad
                with pytest.raises(CryptoConfigurationError):
                    crypto_mod._previous_keys()
            # Empty entries in legacy comma-separated lists fail closed
            for bad in ["a,,b", "a,"]:
                config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = bad
                with pytest.raises(CryptoConfigurationError):
                    crypto_mod._previous_keys()
            # Legacy keys beginning with { or [ are preserved (no error)
            for legacy in ['{old-key', '[old-key']:
                config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = legacy
                assert crypto_mod._previous_keys() == [legacy]
        finally:
            self._set_keys(config_mod, orig_key, orig_prev)

    def test_empty_configuration_means_no_previous_keys(self):
        import app.crypto as crypto_mod
        import app.config as config_mod

        orig_prev = config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS
        try:
            for empty in ("", "   ", None):
                config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = empty
                assert crypto_mod._previous_keys() == []
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = orig_prev


class TestFernetCacheIsolation:
    """Decrypt LRU cache isolation (PR #233 review).

    encrypt() derives a one-off Fernet from a fresh random salt, so it must NOT
    insert into the bounded decrypt cache (otherwise bulk encryption would
    evict hot decryption entries and make reads pay PBKDF2 again). Decrypt
    entries are keyed by (key, salt), so independent per-message salts and
    rotation keys never collide. Behaviour (envelope format, PBKDF2 cost,
    salts) is unchanged; these tests only observe _cached_fernet.cache_info().
    """

    @staticmethod
    def _salt_b64(envelope):
        import app.crypto as crypto_mod

        assert envelope.startswith(crypto_mod.ENVELOPE_PREFIX)
        return envelope[len(crypto_mod.ENVELOPE_PREFIX):].split(":", 1)[0]

    def test_encrypt_never_touches_the_decrypt_cache(self, monkeypatch):
        import app.crypto as crypto_mod

        crypto_mod._cached_fernet.cache_clear()
        real_cached = crypto_mod._cached_fernet
        calls = []

        def spy(key, salt):
            calls.append((key, salt))
            return real_cached(key, salt)

        monkeypatch.setattr(crypto_mod, "_cached_fernet", spy)
        try:
            first = encrypt("secret-one")
            second = encrypt("secret-two")
            assert calls == []
            info = real_cached.cache_info()
            assert info.misses == 0 and info.currsize == 0
            assert first != second
        finally:
            real_cached.cache_clear()

    def test_burst_of_encryptions_does_not_evict_hot_decrypt_entries(
        self, monkeypatch
    ):
        import base64

        import app.crypto as crypto_mod
        import app.config as config_mod

        # Speed up PBKDF2 so a real >maxsize burst is fast. The cache key is
        # (key, salt), so the iteration count does not change cache behaviour.
        monkeypatch.setattr(crypto_mod, "_PBKDF2_ITERATIONS", 1_000)
        key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        crypto_mod._cached_fernet.cache_clear()
        try:
            hot_envelope = encrypt("hot-secret")
            assert decrypt(hot_envelope) == "hot-secret"  # populates the cache
            before = crypto_mod._cached_fernet.cache_info()
            assert (before.currsize, before.misses) == (1, 1)
            salt = base64.urlsafe_b64decode(self._salt_b64(hot_envelope))
            hot_fernet = crypto_mod._cached_fernet(key, salt)

            # Burst far larger than the cache's maxsize (64).
            for i in range(150):
                burst = encrypt(f"bulk-secret-{i}")
                assert burst.startswith(crypto_mod.ENVELOPE_PREFIX)

            after = crypto_mod._cached_fernet.cache_info()
            # No inserts from encrypt(), so nothing was evicted and no new
            # derivation was paid for by the read path.
            assert after.maxsize == 64
            assert after.currsize == before.currsize == 1
            assert after.misses == before.misses
            assert crypto_mod._cached_fernet(key, salt) is hot_fernet
            assert decrypt(hot_envelope) == "hot-secret"
        finally:
            crypto_mod._cached_fernet.cache_clear()

    def test_independent_salts_create_independent_cache_entries(self, monkeypatch):
        import base64

        import app.crypto as crypto_mod
        import app.config as config_mod

        monkeypatch.setattr(crypto_mod, "_PBKDF2_ITERATIONS", 1_000)
        key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        crypto_mod._cached_fernet.cache_clear()
        try:
            a = encrypt("same-plaintext")
            b = encrypt("same-plaintext")
            salt_a_b64, salt_b_b64 = self._salt_b64(a), self._salt_b64(b)
            assert salt_a_b64 != salt_b_b64  # fresh salt per message

            assert decrypt(a) == "same-plaintext"
            assert decrypt(b) == "same-plaintext"
            info = crypto_mod._cached_fernet.cache_info()
            assert (info.misses, info.currsize) == (2, 2)

            # Same salt under two different keys are distinct cache entries.
            salt_a = base64.urlsafe_b64decode(salt_a_b64)
            f_current = crypto_mod._cached_fernet(key, salt_a)
            f_other = crypto_mod._cached_fernet("another-key", salt_a)
            assert f_current is not f_other
            assert crypto_mod._cached_fernet.cache_info().currsize == 3

            # Repeated decryptions are cache hits (no new derivation).
            misses_before = crypto_mod._cached_fernet.cache_info().misses
            hits_before = crypto_mod._cached_fernet.cache_info().hits
            assert decrypt(a) == "same-plaintext"
            assert decrypt(b) == "same-plaintext"
            after = crypto_mod._cached_fernet.cache_info()
            assert after.misses == misses_before
            assert after.hits == hits_before + 2
        finally:
            crypto_mod._cached_fernet.cache_clear()

    def test_legacy_token_decrypt_uses_fixed_salt_cache_entry(self, monkeypatch):
        import app.crypto as crypto_mod
        import app.config as config_mod

        monkeypatch.setattr(crypto_mod, "_PBKDF2_ITERATIONS", 1_000)
        key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        crypto_mod._cached_fernet.cache_clear()
        try:
            legacy = (
                crypto_mod._cached_fernet(key, crypto_mod._FIXED_SALT)
                .encrypt(b"legacy-secret")
                .decode("utf-8")
            )
            assert not legacy.startswith(crypto_mod.ENVELOPE_PREFIX)
            info = crypto_mod._cached_fernet.cache_info()
            assert (info.misses, info.currsize) == (1, 1)

            # decrypt() of the legacy token hits the same fixed-salt entry.
            assert decrypt(legacy) == "legacy-secret"
            assert crypto_mod._cached_fernet.cache_info().misses == 1
            assert crypto_mod._cached_fernet.cache_info().currsize == 1
        finally:
            crypto_mod._cached_fernet.cache_clear()

    def test_rotation_tries_current_then_previous_key_and_caches_each(
        self, monkeypatch
    ):
        import base64

        import app.crypto as crypto_mod
        import app.config as config_mod

        monkeypatch.setattr(crypto_mod, "_PBKDF2_ITERATIONS", 1_000)
        orig_key = config_mod.settings.TOKEN_ENCRYPTION_KEY
        orig_prev = getattr(config_mod.settings, "TOKEN_ENCRYPTION_PREVIOUS_KEYS", "")
        crypto_mod._cached_fernet.cache_clear()
        try:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = "old-rotation-key"
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = ""
            under_old = encrypt("rotate-me")

            config_mod.settings.TOKEN_ENCRYPTION_KEY = "new-rotation-key"
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = "old-rotation-key"

            assert decrypt(under_old) == "rotate-me"
            # Current key (miss) and previous key (miss) are cached separately
            # under the envelope's own salt.
            info = crypto_mod._cached_fernet.cache_info()
            assert (info.misses, info.currsize) == (2, 2)
            salt = base64.urlsafe_b64decode(self._salt_b64(under_old))
            assert (
                crypto_mod._cached_fernet("new-rotation-key", salt)
                is not crypto_mod._cached_fernet("old-rotation-key", salt)
            )

            # Second read: current key is a cached failure, previous key is a
            # cached success -> no new derivation.
            hits_before = crypto_mod._cached_fernet.cache_info().hits
            assert decrypt(under_old) == "rotate-me"
            after = crypto_mod._cached_fernet.cache_info()
            assert after.misses == info.misses
            assert after.hits == hits_before + 2
            assert after.currsize == 2

            # New writes use the new key only.
            fresh = encrypt("after-rotation")
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = ""
            assert decrypt(fresh) == "after-rotation"
        finally:
            config_mod.settings.TOKEN_ENCRYPTION_KEY = orig_key
            config_mod.settings.TOKEN_ENCRYPTION_PREVIOUS_KEYS = orig_prev
            crypto_mod._cached_fernet.cache_clear()
