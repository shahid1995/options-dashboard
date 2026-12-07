"""Issue #160 — AMO expiry normalization parity contract.

The frontend reimplements the backend's expiry normalization to compute the AMO
idempotency signature (`frontend/lib/portfolio.js`). That mirror is only safe if
it agrees with the real backend, so `tests/fixtures/amo_expiry_parity.json` is
generated from the backend under the project's runtime and consumed by BOTH
suites: this file checks the backend side, and
`frontend/lib/portfolio.test.js` checks that the signature uses the same value.

Two backend facts are pinned here:

* `_iso_or_none` decides whether the AMO is QUEUED at all. It parses the RAW
  value, so a rejected form's expected value is ``None`` (never a silent skip).
* `_material_leg` decides the stored/material identity that the signature
  mirrors. It falls back to the STRIPPED text, so surrounding whitespace makes
  the parser refuse the spelling while the leg still keeps a stable identity.
  For a padded calendar spelling that identity happens to equal the canonical
  date; for a padded WEEK spelling it does not (``"2026-W01-5"``, not
  2026-01-02). Both directions are pinned — trimming before parsing would sign
  the week spelling as a date the backend never derives from it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.paper_amo import _iso_or_none, _material_leg

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "amo_expiry_parity.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
CASES = FIXTURE["cases"]
WHITESPACE_CASES = FIXTURE["whitespace_cases"]

CASES_IDS = [repr(case["input"]) for case in CASES]
WHITESPACE_IDS = [repr(case["input"]) for case in WHITESPACE_CASES]


def _leg(expiration_date: str) -> dict:
    """A complete AMO leg so `_material_leg` sees every persisted field."""
    return {
        "symbol": "NIFTY",
        "expiration_date": expiration_date,
        "strike_price": 24350.0,
        "option_type": "call",
        "action": "buy",
        "quantity": 1,
        "lot_size": 65,
        "limit_price": 40.5,
    }


def material(expiration_date: str) -> str:
    """The leg's expiry exactly as `_material_leg` normalizes it."""
    return _material_leg(_leg(expiration_date))[1]


@pytest.mark.parametrize("case", CASES, ids=CASES_IDS)
def test_fixture_matches_backend_parser(case):
    assert _iso_or_none(case["input"]) == case["expected"]


@pytest.mark.parametrize("case", CASES, ids=CASES_IDS)
def test_fixture_matches_backend_material_identity(case):
    assert material(case["input"]) == case["material"]


@pytest.mark.parametrize("case", WHITESPACE_CASES, ids=WHITESPACE_IDS)
def test_padded_input_matches_backend_contract(case):
    # Surrounding whitespace is refused at queue time, yet the leg keeps the
    # stripped text as its material identity — the value the signature mirrors.
    assert _iso_or_none(case["input"]) is None
    assert material(case["input"]) == case["material"]
    assert case["material"] == case["input"].strip()


def test_fixture_covers_both_outcomes():
    # A fixture that silently accepted (or rejected) everything would pass while
    # pinning nothing, so require real coverage of both outcomes.
    expected = [case["expected"] for case in CASES]
    assert any(value is not None for value in expected)
    assert any(value is None for value in expected)
    assert WHITESPACE_CASES


def test_padded_week_spelling_does_not_become_a_calendar_date():
    """Regression: the signature used to trim BEFORE parsing.

    ``" 2026-W01-5 "`` is refused by the parser and is material as its stripped
    text, so the signature must not treat it as 2026-01-02 (the date a trimmed
    parse yields). The frontend parity test asserts the same value.
    """
    assert _iso_or_none(" 2026-W01-5 ") is None
    assert material(" 2026-W01-5 ") == "2026-W01-5"
    assert material(" 2026-W01-5 ") != _iso_or_none("2026-W01-5")
