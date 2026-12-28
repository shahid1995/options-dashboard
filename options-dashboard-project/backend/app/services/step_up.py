"""Single-use, purpose/user/session-bound step-up re-authentication proofs.

Priority D: sensitive account-security actions require a fresh step-up proof.
Only the SHA-256 hash of the raw proof is stored; the raw value is returned
once in a JSON body/header and must never be placed in URLs or logs.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.identity import StepUpProof, hash_session_id

STEP_UP_TTL_MAX_SECONDS = 300

STEP_UP_PURPOSES = frozenset(
    {
        "mfa_enroll",
        "mfa_enable",
        "mfa_disable",
        "mfa_recovery_regenerate",
        "broker_credentials",
        "broker_reconnect",
        "analytics_token",
    }
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _hash_proof(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _resolve_ttl(ttl_seconds: int | None) -> int:
    from app.config import settings

    configured = (
        ttl_seconds
        if ttl_seconds is not None
        else getattr(settings, "STEP_UP_TTL_SECONDS", STEP_UP_TTL_MAX_SECONDS)
    )
    try:
        ttl = int(configured)
    except (TypeError, ValueError):
        ttl = STEP_UP_TTL_MAX_SECONDS
    # Server-side clamp: never issue a proof valid for more than 5 minutes.
    return max(1, min(ttl, STEP_UP_TTL_MAX_SECONDS))


def issue_step_up_proof(
    db: Session,
    *,
    user_id: str,
    session_id: str,
    purpose: str,
    ttl_seconds: int | None = None,
) -> tuple[str, int]:
    """Issue a fresh proof bound to user/session/purpose; return (raw, ttl)."""
    if purpose not in STEP_UP_PURPOSES:
        raise ValueError("Unsupported step-up purpose")
    if not user_id or not session_id:
        raise ValueError("Step-up proof requires user_id and session_id")
    ttl = _resolve_ttl(ttl_seconds)
    now = _utcnow()
    raw_token = secrets.token_urlsafe(32)
    db.add(
        StepUpProof(
            token_hash=_hash_proof(raw_token),
            user_id=user_id,
            session_hash=hash_session_id(session_id),
            purpose=purpose,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
    )
    db.flush()
    return raw_token, ttl


def consume_step_up_proof(
    db: Session,
    raw_token: str | None,
    *,
    user_id: str,
    session_id: str | None,
    purpose: str,
) -> bool:
    """Atomically consume a proof matching exact user/session/purpose."""
    if not raw_token or not isinstance(raw_token, str):
        return False
    if not user_id or not session_id:
        return False
    if purpose not in STEP_UP_PURPOSES:
        return False
    now = _utcnow()
    result = db.execute(
        update(StepUpProof)
        .where(
            StepUpProof.token_hash == _hash_proof(raw_token),
            StepUpProof.user_id == user_id,
            StepUpProof.session_hash == hash_session_id(session_id),
            StepUpProof.purpose == purpose,
            StepUpProof.used_at.is_(None),
            StepUpProof.expires_at > now,
        )
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def require_step_up(
    db: Session,
    raw_token: str | None,
    *,
    user_id: str,
    session_id: str | None,
    purpose: str,
) -> None:
    """Consume a step-up proof or raise a generic 403."""
    if not consume_step_up_proof(
        db, raw_token, user_id=user_id, session_id=session_id, purpose=purpose
    ):
        raise HTTPException(
            status_code=403,
            detail="Step-up re-authentication required",
        )
    # Burn the single-use proof immediately so a later validation failure in
    # the protected action can never make it replayable.
    db.commit()


def require_step_up_any(
    db: Session,
    raw_token: str | None,
    *,
    user_id: str,
    session_id: str | None,
    purposes: tuple[str, ...],
) -> bool:
    """Consume a proof whose purpose is one of a narrow allowed set.

    Used only where a single action legitimately maps to two explicit
    purposes (e.g. broker connect start: initial credentials vs reconnect).
    Unrelated purposes still fail.
    """
    if (
        not raw_token
        or not isinstance(raw_token, str)
        or not user_id
        or not session_id
        or not any(p in STEP_UP_PURPOSES for p in purposes)
    ):
        raise HTTPException(
            status_code=403,
            detail="Step-up re-authentication required",
        )
    allowed = tuple(p for p in purposes if p in STEP_UP_PURPOSES)
    now = _utcnow()
    result = db.execute(
        update(StepUpProof)
        .where(
            StepUpProof.token_hash == _hash_proof(raw_token),
            StepUpProof.user_id == user_id,
            StepUpProof.session_hash == hash_session_id(session_id),
            StepUpProof.purpose.in_(allowed),
            StepUpProof.used_at.is_(None),
            StepUpProof.expires_at > now,
        )
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise HTTPException(
            status_code=403,
            detail="Step-up re-authentication required",
        )
    db.commit()
    return True


def pick_step_up_token(
    body_token: str | None, header_token: str | None
) -> str | None:
    """Prefer the header value, else the JSON body value (never URL query)."""
    if header_token and isinstance(header_token, str):
        return header_token
    if body_token and isinstance(body_token, str):
        return body_token
    return None
