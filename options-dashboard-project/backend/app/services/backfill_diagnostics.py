"""Fail-closed diagnostics for backfill and ingestion boundaries.

Provider responses are untrusted even when the HTTP status is 200.  Malformed
field values (for example a sentinel-bearing string in ``strike_price``) can
raise conversion, validation, or persistence exceptions whose text embeds the
original payload.  This module converts any such exception into a fixed,
vetted ``(category, message)`` pair so raw exception text never reaches
``BackfillResult`` errors/metadata, ``IngestionLog``/``IngestionCheckpoint``
diagnostics, application logs, or CLI output.

Design rules:
  - Classification uses exception *types* and structured attributes
    (``UpstoxClientError.category``, ``UpstoxError.status_code``) only.
    Exception messages are never inspected, formatted, or logged here.
  - Every category maps to one fixed operator-readable message.  Safe context
    may identify the operation/stage or a vetted schema field name, but never
    provider-supplied values, instrument keys, response fragments, URLs, or
    SQL parameters.
  - Callers log the returned diagnostic string/metadata only; they never pass
    exception objects, ``exc_info=True``, or ``logger.exception`` on these
    paths.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.services.upstox import UpstoxError
from app.services.upstox_client import (
    ENTITLEMENT_ERROR_CODES,
    ErrorCategory,
    UpstoxClientError,
    UpstoxEntitlementError,
)

# ---------------------------------------------------------------------------
# Diagnostic categories
# ---------------------------------------------------------------------------
# Reuse the existing UpstoxClient ErrorCategory values where they apply and
# add only the backfill/ingestion-specific categories needed for local
# failures.  Do not introduce a competing provider taxonomy.

AUTH_EXPIRED = ErrorCategory.AUTH_EXPIRED.value
RATE_LIMIT = ErrorCategory.RATE_LIMIT.value
BAD_REQUEST = ErrorCategory.BAD_REQUEST.value
NOT_FOUND = ErrorCategory.NOT_FOUND.value
FORBIDDEN = ErrorCategory.FORBIDDEN.value
ENTITLEMENT_REQUIRED = ErrorCategory.ENTITLEMENT_REQUIRED.value
SERVER_ERROR = ErrorCategory.SERVER_ERROR.value
NETWORK = ErrorCategory.NETWORK.value
TIMEOUT = ErrorCategory.TIMEOUT.value
MALFORMED_RESPONSE = ErrorCategory.MALFORMED_RESPONSE.value
EMPTY_RESPONSE = ErrorCategory.EMPTY_RESPONSE.value
PROVIDER_DATA_INVALID = "PROVIDER_DATA_INVALID"
DATABASE_OPERATION_FAILED = "DATABASE_OPERATION_FAILED"
UNEXPECTED_BACKFILL_ERROR = "UNEXPECTED_BACKFILL_ERROR"

_CATEGORY_MESSAGES: dict[str, str] = {
    AUTH_EXPIRED: "Upstox authentication failed or expired",
    RATE_LIMIT: "Upstox rate limit reached",
    BAD_REQUEST: "Upstox rejected the request",
    NOT_FOUND: "Upstox resource was not found",
    FORBIDDEN: "Upstox authorization failed",
    ENTITLEMENT_REQUIRED: "Upstox plan entitlement required for this data",
    SERVER_ERROR: "Upstox server error",
    NETWORK: "Upstox network request failed",
    TIMEOUT: "Upstox request timed out",
    MALFORMED_RESPONSE: "Upstox returned an unexpected response",
    EMPTY_RESPONSE: "Upstox returned no data",
    ErrorCategory.UNKNOWN.value: "Upstox request failed",
    PROVIDER_DATA_INVALID: "Upstox returned malformed data",
    DATABASE_OPERATION_FAILED: "Database operation failed",
    UNEXPECTED_BACKFILL_ERROR: "Unexpected backfill error",
}

# Schema field names that may appear in ``PROVIDER_DATA_INVALID`` context.
# These are fixed model/API identifiers, never provider-supplied values.
_ALLOWED_FIELDS = frozenset({
    "strike_price",
    "tick_size",
    "lot_size",
    "minimum_lot",
    "freeze_quantity",
    "expiry",
    "instrument_key",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "open_interest",
    "timestamp",
    "payload",
})

_SAFE_STAGES = frozenset({
    "backfill",
    "daily ingestion",
    "contract metadata",
    "NIFTY candles",
    "option candles",
    "historical greeks",
    "historical GEX",
    "candle fetch",
})


def _normalise_stage(stage: str | None) -> str | None:
    if stage in _SAFE_STAGES:
        return stage
    return None


def _normalise_detail(detail: str | None) -> str | None:
    if detail in _ALLOWED_FIELDS:
        return detail
    return None


def fixed_message(category: str) -> str:
    """Return the fixed operator message for *category* (fail closed)."""
    return _CATEGORY_MESSAGES.get(category, _CATEGORY_MESSAGES[UNEXPECTED_BACKFILL_ERROR])


def safe_error_text(
    category: str,
    *,
    stage: str | None = None,
    detail: str | None = None,
) -> str:
    """Build a fixed, vetted diagnostic string for *category*."""
    if category not in _CATEGORY_MESSAGES:
        category = UNEXPECTED_BACKFILL_ERROR
    message = fixed_message(category)
    safe_detail = _normalise_detail(detail)
    if safe_detail:
        message = f"{message} (field: {safe_detail})"
    safe_stage = _normalise_stage(stage)
    if safe_stage:
        return f"{safe_stage}: [{category}] {message}"
    return f"[{category}] {message}"


@dataclass(frozen=True)
class SafeDiagnostic:
    """A vetted diagnostic that is safe to persist, log, or return."""

    category: str
    message: str
    text: str


class ProviderDataError(Exception):
    """Provider-supplied data failed validation before persistence.

    The exception carries only a fixed category, a vetted schema field name,
    and a static message.  It never embeds the offending value or chains the
    original conversion exception (no ``__cause__``/``__context__``).
    """

    def __init__(self, field: str = "payload"):
        safe_field = _normalise_detail(field) or "payload"
        self.category = PROVIDER_DATA_INVALID
        self.field = safe_field
        self.message = f"{fixed_message(PROVIDER_DATA_INVALID)} (field: {safe_field})"
        super().__init__(f"[{PROVIDER_DATA_INVALID}] {self.message}")


# ---------------------------------------------------------------------------
# Exception classification (type/attribute allowlist only)
# ---------------------------------------------------------------------------

def _classify_upstox_client_error(exc: UpstoxClientError) -> tuple[str, str | None]:
    category = exc.category
    category_value = category.value if isinstance(category, ErrorCategory) else str(category)
    if category_value not in _CATEGORY_MESSAGES:
        return ErrorCategory.UNKNOWN.value, None
    return category_value, None


def _classify_legacy_upstox_error(exc: UpstoxError) -> tuple[str, str | None]:
    status = exc.status_code
    if exc.is_network_error:
        return NETWORK, None
    if status == 401:
        return AUTH_EXPIRED, None
    if status == 403:
        return FORBIDDEN, None
    if status == 404:
        return NOT_FOUND, None
    if status == 429:
        return RATE_LIMIT, None
    if status in (400, 422):
        return BAD_REQUEST, None
    if status in (408, 504):
        return TIMEOUT, None
    if isinstance(status, int) and status >= 500:
        return SERVER_ERROR, None
    return ErrorCategory.UNKNOWN.value, None


def classify_exception(exc: BaseException) -> tuple[str, str | None]:
    """Map *exc* to ``(category, detail)`` using an explicit type allowlist.

    Exception messages are deliberately never inspected.  Unknown exception
    types fall back to ``UNEXPECTED_BACKFILL_ERROR``.
    """
    if isinstance(exc, ProviderDataError):
        return exc.category, exc.field
    if isinstance(exc, UpstoxEntitlementError):
        return ENTITLEMENT_REQUIRED, None
    if isinstance(exc, UpstoxClientError):
        return _classify_upstox_client_error(exc)
    if isinstance(exc, UpstoxError):
        return _classify_legacy_upstox_error(exc)
    if isinstance(exc, SQLAlchemyError):
        return DATABASE_OPERATION_FAILED, None
    # JSON decoding failures are malformed provider payloads, not ValueError
    # from local code.
    if isinstance(exc, json.JSONDecodeError):
        return MALFORMED_RESPONSE, None
    # Conversion/validation/shape errors while processing provider data (e.g.
    # numeric fields, timestamps, response envelopes).  The original message
    # is discarded; only the fixed category leaves this boundary.
    if isinstance(exc, (ValueError, TypeError, KeyError, IndexError, ArithmeticError)):
        return PROVIDER_DATA_INVALID, None
    return UNEXPECTED_BACKFILL_ERROR, None


def diagnose_exception(
    exc: BaseException,
    *,
    stage: str | None = None,
) -> SafeDiagnostic:
    """Return a fixed, vetted diagnostic for *exc*."""
    category, detail = classify_exception(exc)
    return SafeDiagnostic(
        category=category,
        message=fixed_message(category),
        text=safe_error_text(category, stage=stage, detail=detail),
    )


def malformed_candle_data_diagnostic(stage: str) -> SafeDiagnostic:
    """Return the fixed diagnostic for rejected provider candle rows."""
    return SafeDiagnostic(
        category=PROVIDER_DATA_INVALID,
        message=fixed_message(PROVIDER_DATA_INVALID),
        text=safe_error_text(PROVIDER_DATA_INVALID, stage=stage),
    )


def entitlement_error_code(exc: BaseException) -> str:
    """Return the vetted entitlement code (``UDAPI1149``) or generic label."""
    if isinstance(exc, UpstoxEntitlementError):
        code = getattr(exc, "error_code", None)
        if code in ENTITLEMENT_ERROR_CODES:
            return code
    return ENTITLEMENT_REQUIRED


def entitlement_error_text(
    exc: BaseException,
    *,
    stage: str | None = None,
    include_code: bool = True,
) -> str:
    """Build the fixed entitlement diagnostic without provider text."""
    message = fixed_message(ENTITLEMENT_REQUIRED)
    if include_code:
        message = f"{message} ({entitlement_error_code(exc)})"
    safe_stage = _normalise_stage(stage)
    if safe_stage:
        return f"{safe_stage}: [{ENTITLEMENT_REQUIRED}] {message}"
    return f"[{ENTITLEMENT_REQUIRED}] {message}"


def category_from_diagnostic(text: Any) -> str | None:
    """Recover a known category from our own fixed, already-sanitized text."""
    if not isinstance(text, str):
        return None
    # Only recognise categories in canonical ``[CATEGORY]`` form.  This is
    # used on strings produced by this module, never on raw exception text.
    for category in _CATEGORY_MESSAGES:
        if f"[{category}]" in text[:160]:
            return category
    return None


def category_from_errors(errors: list[Any]) -> str | None:
    """Return the first stable category found in already-sanitized errors."""
    for message in errors or ():
        category = category_from_diagnostic(message)
        if category:
            return category
    return None


def log_failure(
    logger: logging.Logger,
    *,
    event: str,
    stage: str,
    diagnostic: SafeDiagnostic,
    level: int = logging.WARNING,
) -> None:
    """Emit a sanitized failure log record (no exception objects/tracebacks)."""
    safe_stage = _normalise_stage(stage) or "backfill"
    # ``diagnostic.text`` is already a fixed, vetted string (optionally
    # stage-prefixed); the stage/category only add structured context.
    logger.log(
        level,
        "%s",
        diagnostic.text,
        extra={
            "event": event,
            "stage": safe_stage,
            "error_category": diagnostic.category,
        },
    )
