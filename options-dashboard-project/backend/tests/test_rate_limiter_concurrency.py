"""Concurrency regression for the process-global SessionRateLimiter.

FastAPI runs sync route handlers (including resend-verification) in its
threadpool, so concurrent requests for the same key can enter ``check`` at
the same time. The read-filter-check-append sequence must be serialized or
both callers can observe spare capacity and exceed the configured limit.
"""

from __future__ import annotations

import threading
import time

from fastapi import HTTPException

from app.services.rate_limiter import RateLimitRule, SessionRateLimiter


def test_check_serializes_concurrent_requests_and_enforces_limit():
    limiter = SessionRateLimiter(
        {"/auth/account/resend-verification": RateLimitRule(max_requests=3, window_seconds=60)}
    )
    # Hold the limiter's mutex so every worker queues before its first check;
    # once released, exactly max_requests calls may pass and the rest get 429.
    limiter._lock.acquire()
    outcomes: list[object] = []

    def worker():
        try:
            limiter.check(
                None,
                "/auth/account/resend-verification",
                client_id="acct-resend:race@example.com",
            )
            outcomes.append("ok")
        except HTTPException as exc:
            outcomes.append(exc.status_code)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(12)]
    try:
        for t in threads:
            t.start()
        time.sleep(0.2)
        assert outcomes == [], "no caller may complete while the limiter mutex is held"
    finally:
        limiter._lock.release()

    for t in threads:
        t.join(5)
        assert not t.is_alive()

    assert sorted(outcomes, key=str) == [429] * 9 + ["ok"] * 3


def test_rate_limit_rejection_releases_lock_for_later_checks():
    limiter = SessionRateLimiter(
        {"/auth/account/resend-verification": RateLimitRule(max_requests=1, window_seconds=60)}
    )
    limiter.check(None, "/auth/account/resend-verification", client_id="acct-resend:k")
    for _ in range(3):
        try:
            limiter.check(None, "/auth/account/resend-verification", client_id="acct-resend:k")
        except HTTPException as exc:
            assert exc.status_code == 429
        else:  # pragma: no cover - would mean the limit was exceeded
            raise AssertionError("limit was exceeded")
    # A different key is unaffected by the exhausted one.
    limiter.check(None, "/auth/account/resend-verification", client_id="acct-resend:other")
    # Cleanup also takes the mutex and must not deadlock after rejections.
    assert limiter.cleanup(max_age_seconds=600) >= 0
