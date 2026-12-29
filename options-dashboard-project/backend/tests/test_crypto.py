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
