"""Validity check for a user's Upstox read-only Analytics Token.

Storage presence is not proof that Upstox accepts a token.  This service
makes one read-only market-data request using the existing raw Upstox client
(an Analytics Token is allowed to call option-contract endpoints) and
classifies the result without ever logging or returning the token.

Classification:
  - ``valid``       — Upstox accepted the token.
  - ``invalid``     — Upstox rejected it (HTTP 401/403).
  - ``unavailable`` — the check could not be completed (network/upstream).

Callers must fail closed on ``invalid`` and must not present an unverified
token as connected.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.brokers.adapters.upstox.mapper import UPSTOX_INSTRUMENT_KEYS
from app.services import upstox

VALID = "valid"
INVALID = "invalid"
UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class AnalyticsTokenValidation:
    status: str
    message: str | None = None


async def validate_upstox_analytics_token(token: str) -> AnalyticsTokenValidation:
    """Validate an Upstox Analytics Token with a read-only market-data call."""
    if not token:
        return AnalyticsTokenValidation(INVALID, "Analytics Token is empty.")

    try:
        await upstox.get_option_contracts(token, UPSTOX_INSTRUMENT_KEYS["NIFTY"])
    except upstox.UpstoxError as exc:
        if exc.status_code in (401, 403):
            return AnalyticsTokenValidation(
                INVALID,
                "Upstox rejected this Analytics Token as invalid or expired.",
            )
        return AnalyticsTokenValidation(
            UNAVAILABLE,
            "Could not verify the Analytics Token with Upstox. Try again.",
        )
    except Exception:  # pylint: disable=broad-exception-caught  # validation boundary: any transport failure is unavailable, never valid
        return AnalyticsTokenValidation(
            UNAVAILABLE,
            "Could not verify the Analytics Token with Upstox. Try again.",
        )
    return AnalyticsTokenValidation(VALID)
