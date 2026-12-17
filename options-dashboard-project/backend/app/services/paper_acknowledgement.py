"""Paper-execution user acknowledgement tokens (advisory risk/manual entry).

The backend is the sole authority on which warnings apply to a paper trade.
A short-lived HMAC-signed token is issued by the assess endpoint and echoed
back on execution.  The token binds the user, the client order id, the
request fingerprint and the assessment actually presented, so an
acknowledgement for one order cannot authorize a materially different one.

An assessment token (``acknowledged=False``) is never execution consent.
Only ``POST /paper/executions/acknowledge`` with an explicit affirmative
``acknowledged: true`` field issues an acknowledged token.  A backend cannot
prove that a human read a dialog; it records the caller's affirmative
consent action.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from app.config import settings


_ACK_TTL_SECONDS = 600


class SigningUnavailableError(RuntimeError):
    """Raised when acknowledgement signing is not configured."""


def _key() -> bytes:
    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise SigningUnavailableError(
            "TOKEN_ENCRYPTION_KEY must be set for acknowledgement signing."
        )
    return hashlib.sha256(key.encode("utf-8")).digest()


def request_fingerprint(request) -> str:
    """Stable hash of the material execution request fields.

    Token fields (``assessment_token``, ``acknowledgement_token``) are never
    material business fields and are not part of the fingerprint.
    """
    legs = []
    for leg in getattr(request, "legs", []) or []:
        legs.append({
            "symbol": getattr(leg, "symbol", None),
            "expiration_date": getattr(leg, "expiration_date", None),
            "strike_price": getattr(leg, "strike_price", None),
            "option_type": getattr(leg, "option_type", None),
            "action": getattr(leg, "action", None),
            "quantity": getattr(leg, "quantity", None),
            "lot_size": getattr(leg, "lot_size", None),
        })
    payload = {
        "symbol": str(getattr(request, "symbol", "")).upper(),
        "client_order_id": getattr(request, "client_order_id", None),
        "strategy_id": getattr(request, "strategy_id", None),
        "strategy_tag": getattr(request, "strategy_tag", None),
        "starting_capital": getattr(request, "starting_capital", None),
        "legs": legs,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def issue_acknowledgement(
    *,
    user_id: str,
    request,
    origin: str,
    candidate_id: str | None,
    risk_status: str,
    warnings: list[str],
    acknowledged: bool = False,
) -> str:
    """Sign a token. Raises :class:`SigningUnavailableError` if unconfigured."""
    now = int(time.time())
    payload = {
        "u": user_id,
        "c": getattr(request, "client_order_id", None),
        "rf": request_fingerprint(request),
        "origin": origin,
        "candidate_id": candidate_id,
        "risk_status": risk_status,
        "warnings": sorted(warnings),
        "acknowledged": bool(acknowledged),
        "iat": now,
        "exp": now + _ACK_TTL_SECONDS,
    }
    msg = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True).encode()
    ).decode().rstrip("=")
    sig = hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}.{sig}"


def _valid_str(value) -> bool:
    return isinstance(value, str) and value != ""


def verify_acknowledgement(
    token: str | None,
    *,
    user_id: str,
    request,
    origin: str,
    candidate_id: str | None,
    risk_status: str,
    warnings: list[str],
    require_acknowledged: bool = False,
) -> bool:
    """Return ``True`` only for a valid, matching token.

    Malformed payloads, bad types, missing claims and expired tokens return
    ``False``. Missing or unusable signing configuration raises
    :class:`SigningUnavailableError` so callers can report a server
    configuration failure instead of a misleading bad-client-token error.
    """
    key = _key()
    if not token or not isinstance(token, str):
        return False
    if token.count(".") != 1:
        return False
    msg, sig = token.rsplit(".", 1)
    if not msg or not sig:
        return False
    expected = hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        pad = "=" * (-len(msg) % 4)
        payload = json.loads(base64.urlsafe_b64decode((msg + pad).encode()))
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False

    # Validate claim types before comparing any value.
    required_str = ("u", "c", "rf", "origin", "risk_status")
    if any(not _valid_str(payload.get(k)) for k in required_str):
        return False
    if "candidate_id" not in payload:
        return False
    if payload.get("candidate_id") is not None and not _valid_str(
        payload.get("candidate_id")
    ):
        return False
    if not isinstance(payload.get("warnings"), list) or not all(
        isinstance(w, str) for w in payload["warnings"]
    ):
        return False
    if not isinstance(payload.get("acknowledged"), bool):
        return False
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return False
    if exp < int(time.time()):
        return False

    if payload["u"] != user_id:
        return False
    if payload["c"] != getattr(request, "client_order_id", None):
        return False
    if payload["rf"] != request_fingerprint(request):
        return False
    if payload["origin"] != origin:
        return False
    if payload["candidate_id"] != candidate_id:
        return False
    if payload["risk_status"] != risk_status:
        return False
    if sorted(payload["warnings"]) != sorted(warnings):
        return False
    if require_acknowledged and payload["acknowledged"] is not True:
        return False
    return True


def canonical_warnings(
    *,
    origin: str = "manual",
    day32_result=None,
    candidate_risk_status: str | None = None,
    candidate_risk_detail: str | None = None,
) -> list[str]:
    """Shared warning contract used by assess, acknowledge and execute."""
    if origin == "candidate":
        if candidate_risk_status == "PASS":
            return []
        if candidate_risk_status:
            detail = candidate_risk_detail or ""
            return [f"Central risk {candidate_risk_status}: {detail}".strip()]
    d32 = day32_result or {}
    status = d32.get("status", "UNAVAILABLE")
    if status == "INELIGIBLE":
        findings = d32.get("findings") or []
        if findings:
            return [f"Day-32 gate not eligible: {f}" for f in findings]
        return ["Day-32 gate not eligible."]
    if status == "UNAVAILABLE":
        return [
            "Manual/custom strategy: no genuine Strategy Candidate from the "
            "approved intelligence chain (Opportunity -> Day-32 Gate -> "
            "Day-33 Central Risk). Day-32 assessment unavailable."
        ]
    return [
        "Manual/custom strategy: no genuine Strategy Candidate from the "
        "approved intelligence chain (Opportunity -> Day-32 Gate -> "
        "Day-33 Central Risk). Intelligence assessments are unavailable."
    ]
