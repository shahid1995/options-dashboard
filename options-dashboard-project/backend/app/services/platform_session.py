"""Platform session token detection — shared across all broker-calling routes.

Platform sessions (email/password, Google) store the session identifier
as the "access_token" in the in-memory token store.  This identifier
starts with a known prefix and must NEVER be passed to a broker adapter
as a real access token.

This module provides a single authoritative check used by:

- chains.py: require_market_data_token(), call_upstox(), chain_ws()
- live_gex.py: _fetch_chain()
- gex.py: trigger_capture()
- broker_profile.py: get_broker_profile_summary() (Phase P fix)
"""

# Prefixes used by auth.py for platform-only session tokens.
# Broker access tokens (from Upstox OAuth) are opaque strings that
# never start with these prefixes.
#
# ``account:`` is issued by ``account_security.issue_account_session`` (the
# password-reset/account-session flow). It is a platform session identifier
# stored in the same in-memory token store as the ``email:``/``google:``
# sessions, so it MUST be recognised here: every caller of this check uses it
# as a negative guard ("send this value to the broker only if it is NOT a
# platform session"), and an unrecognised platform prefix would be shipped to
# the broker as if it were a legacy OAuth token.
PLATFORM_TOKEN_PREFIXES = ("email:", "google:", "account:")


def is_platform_session_token(token: str | None) -> bool:
    """Return True if *token* is a platform session identifier, not a broker token.

    Platform session tokens are created by:
    - POST /auth/login-email  →  "email:<user_id>:<random>"
    - POST /auth/google        →  "google:<user_id>:<random>"
    - account_security.issue_account_session →  "account:<user_id>:<random>"

    Broker tokens from Upstox OAuth are base64-encoded strings that
    never start with ``email:``, ``google:`` or ``account:``.
    """
    if not isinstance(token, str):
        return False
    return any(token.startswith(prefix) for prefix in PLATFORM_TOKEN_PREFIXES)
