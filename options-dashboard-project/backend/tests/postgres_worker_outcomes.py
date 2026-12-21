"""Side-effect-free worker outcome helpers for PostgreSQL concurrency tests.

This module never reads ``TEST_DATABASE_URL``, validates a database target,
creates SQLAlchemy engines, opens connections, or modifies environment
variables.  It exists so guard unit tests can import the shared worker
outcome logic without importing the guarded integration test module.
"""

WORKER_CLOSED = "closed"
WORKER_DUPLICATE = "duplicate"
WORKER_ERROR = "error"


def _worker_result(role: str, price: float) -> dict:
    """Return a fail-closed worker outcome record.

    A worker starts in the error state and moves to ``closed`` or
    ``duplicate`` only after the production call returns or raises the
    expected domain error.  Worker threads never assert; every assertion runs
    in the main pytest thread so an assertion failure cannot be caught and
    reported as an ordinary worker exception.
    """
    return {
        "role": role,
        "status": WORKER_ERROR,
        "price": price,
        "trade": None,
        "error": None,
    }


def _assert_worker_outcomes(winner_result, loser_result) -> None:
    """Evaluate both worker outcomes in the main test thread."""
    assert winner_result is not None, "winner thread did not report an outcome"
    assert loser_result is not None, "loser thread did not report an outcome"

    for result in (winner_result, loser_result):
        assert result["status"] != WORKER_ERROR, (
            f"unexpected {result['role']} failure: {result['error']}"
        )

    assert winner_result["status"] == WORKER_CLOSED, (
        f"winner did not close the leg: {winner_result!r}"
    )
    assert loser_result["status"] == WORKER_DUPLICATE, (
        "loser did not receive the expected duplicate-close rejection: "
        f"{loser_result!r}"
    )
    assert "Leg already closed" in (loser_result["error"] or ""), (
        f"loser rejection did not report an already-closed leg: {loser_result!r}"
    )
