"""Canonical broker error taxonomy (Phase 6.5.0.2).

Application/domain code catches :class:`BrokerError` — a stable,
broker-neutral error with a :class:`BrokerErrorCode`. Provider-specific
exceptions (e.g. UpstoxError) are mapped to this taxonomy INSIDE each
adapter and never escape the adapter boundary.

The canonical code is the stable contract. ``status_code`` and
``metadata`` carry safe upstream diagnostic detail (the broker's HTTP
status, a structured error body without credentials) so useful information
is never destroyed, while secrets are never included.
"""

from __future__ import annotations

from enum import Enum


class BrokerErrorCode(str, Enum):
    """Stable application-level broker error taxonomy.

    ``UPSTREAM_ERROR`` is the honest fallback for a provider failure that
    does not map to a specific taxonomy entry — never guessed into a
    more specific code.
    """

    AUTH_REQUIRED = "AUTH_REQUIRED"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    RATE_LIMITED = "RATE_LIMITED"
    NETWORK_ERROR = "NETWORK_ERROR"
    MAINTENANCE = "MAINTENANCE"
    INVALID_INSTRUMENT = "INVALID_INSTRUMENT"
    INVALID_QUANTITY = "INVALID_QUANTITY"
    INVALID_PRICE = "INVALID_PRICE"
    ORDER_REJECTED = "ORDER_REJECTED"
    ORDER_NOT_FOUND = "ORDER_NOT_FOUND"
    ORDER_ALREADY_FINAL = "ORDER_ALREADY_FINAL"
    ACCOUNT_RESTRICTED = "ACCOUNT_RESTRICTED"
    SEGMENT_DISABLED = "SEGMENT_DISABLED"
    STATIC_IP_REQUIRED = "STATIC_IP_REQUIRED"
    CAPABILITY_UNSUPPORTED = "CAPABILITY_UNSUPPORTED"
    BROKER_UNKNOWN = "BROKER_UNKNOWN"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"

    # Codes that mean the caller's broker session is unusable and should be
    # re-authenticated. Routers use this to clear the stored session token.
    SESSION_CODES = frozenset({AUTH_REQUIRED, TOKEN_EXPIRED})


class BrokerError(Exception):
    """A structured, broker-neutral broker failure.

    Attributes:
        code: stable :class:`BrokerErrorCode`.
        message: human-readable, safe message (never a stack trace, never a
            credential, never an internal error string).
        status_code: the upstream HTTP status when one exists (safe metadata).
        metadata: extra safe structured detail (e.g. broker error-body keys);
            must never contain credentials.
    """

    def __init__(
        self,
        code: BrokerErrorCode | str,
        message: str,
        status_code: int | None = None,
        metadata: dict | None = None,
    ):
        self.code = BrokerErrorCode(code)
        self.message = message
        self.status_code = status_code
        self.metadata = dict(metadata or {})
        super().__init__(f"{self.code.value}: {message}")

    def __repr__(self) -> str:  # never include credentials/metadata in repr
        return f"BrokerError(code={self.code.value!r}, message={self.message!r})"


def is_session_code(code: BrokerErrorCode | str) -> bool:
    """True when the code means the broker session must be re-established."""
    return BrokerErrorCode(code) in BrokerErrorCode.SESSION_CODES


# Vetted, user-facing messages keyed by the canonical code. API routes and
# other user-visible surfaces MUST derive text from the canonical code through
# user_message_for(); they must never forward BrokerError.message, an
# UpstoxError message, a provider response body or transport exception text.
_SAFE_USER_MESSAGES = {
    BrokerErrorCode.AUTH_REQUIRED: "Broker login required. Please authenticate with your broker.",
    BrokerErrorCode.TOKEN_EXPIRED: "Broker session expired. Please log in again.",
    BrokerErrorCode.RATE_LIMITED: "Broker rate limit reached. Please try again shortly.",
    BrokerErrorCode.NETWORK_ERROR: "Could not reach the broker. Please try again.",
    BrokerErrorCode.MAINTENANCE: (
        "Broker is temporarily unavailable for scheduled maintenance. "
        "Please try again later."
    ),
    BrokerErrorCode.INVALID_INSTRUMENT: "Invalid instrument.",
    BrokerErrorCode.INVALID_QUANTITY: "Invalid quantity.",
    BrokerErrorCode.INVALID_PRICE: "Invalid price.",
    BrokerErrorCode.ORDER_REJECTED: "Order was rejected by the broker.",
    BrokerErrorCode.ORDER_NOT_FOUND: "Order not found.",
    BrokerErrorCode.ORDER_ALREADY_FINAL: "Order is already in a final state.",
    BrokerErrorCode.ACCOUNT_RESTRICTED: "Broker account is restricted.",
    BrokerErrorCode.SEGMENT_DISABLED: "This segment is disabled for the broker account.",
    BrokerErrorCode.STATIC_IP_REQUIRED: (
        "A registered static IP is required for this broker account."
    ),
    BrokerErrorCode.CAPABILITY_UNSUPPORTED: (
        "This operation is not supported by the broker."
    ),
    BrokerErrorCode.BROKER_UNKNOWN: "Unknown broker.",
    BrokerErrorCode.UPSTREAM_ERROR: "Broker request failed. Please try again later.",
}
_DEFAULT_SAFE_USER_MESSAGE = "Broker request failed. Please try again later."


def user_message_for(error_or_code: BrokerError | BrokerErrorCode | str) -> str:
    """Return a vetted user-facing message derived from the canonical code."""
    raw = error_or_code.code if isinstance(error_or_code, BrokerError) else error_or_code
    try:
        code = raw if isinstance(raw, BrokerErrorCode) else BrokerErrorCode(raw)
    except ValueError:
        return _DEFAULT_SAFE_USER_MESSAGE
    return _SAFE_USER_MESSAGES.get(code, _DEFAULT_SAFE_USER_MESSAGE)
