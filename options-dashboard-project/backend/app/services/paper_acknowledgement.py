"""Paper-execution user acknowledgement tokens (advisory risk/manual entry).

The backend is the sole authority on which warnings apply to a paper trade.
A short-lived HMAC-signed token is issued by the assess endpoint and echoed
back on execution.  The token binds the user, the client order id, the
request fingerprint and the assessment actually presented, so an
acknowledgement for one order cannot authorize a materially different one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from app.config import settings


_ACK_TTL_SECONDS = 600


def _key() -> bytes:
    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise ValueError("TOKEN_ENCRYPTION_KEY must be set for acknowledgement signing.")
    return hashlib.sha256(key.encode("utf-8")).digest()


def request_fingerprint(request) -> str:
    """Stable hash of the material execution request fields."""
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
    msg = base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True).encode()).decode().rstrip("=")
    sig = hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}.{sig}"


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
    if not token or not isinstance(token, str) or "." not in token:
        return False
    msg, sig = token.rsplit(".", 1)
    try:
        expected = hmac.new(_key(), msg.encode(), hashlib.sha256).hexdigest()
    except Exception:
        return False
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        pad = "=" * (-len(msg) % 4)
        payload = json.loads(base64.urlsafe_b64decode((msg + pad).encode()))
    except Exception:
        return False
    if int(payload.get("exp", 0)) < int(time.time()):
        return False
    if payload.get("u") != user_id:
        return False
    if payload.get("c") != getattr(request, "client_order_id", None):
        return False
    if payload.get("rf") != request_fingerprint(request):
        return False
    if payload.get("origin") != origin:
        return False
    if payload.get("candidate_id") != candidate_id:
        return False
    if payload.get("risk_status") != risk_status:
        return False
    if sorted(payload.get("warnings") or []) != sorted(warnings):
        return False
    if require_acknowledged and not bool(payload.get("acknowledged")):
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
    if origin == "candidate" and candidate_risk_status and candidate_risk_status != "PASS":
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
