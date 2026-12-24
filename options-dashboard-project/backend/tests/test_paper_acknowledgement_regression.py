"""Regression coverage for the user-decides paper acknowledgement contract.

Covers the saved-template end-to-end flow, explicit affirmative consent,
no-warning server-authoritative behaviour, canonical Day-32/Day-33 warning
parity, audit integrity, and acknowledgement-token hardening.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import (
    Leg,
    PaperAccount,
    PaperOrder,
    PaperTransaction,
    Position,
    StrategyExecution,
    StrategyLegExposure,
    Trade,
)
from app.schemas import ExecutionLegIn, ExecutionRequestIn
from tests.test_day34_paper_risk import (
    _blocking_evaluation,
    _counts,
    _headers,
    _prices_for,
    _request_legs,
    _short_call_opp,
    client,
    db_session,
    logged_in,
)
from tests.test_template_execution_integration import _MockLeg, _MockResult
from app.services import paper_acknowledgement as ackmod
from app.services.paper_acknowledgement import (
    SigningUnavailableError,
    canonical_warnings,
    issue_acknowledgement,
    request_fingerprint,
    verify_acknowledgement,
)
from app.services.paper_execution import PaperExecutionError, execute_strategy

from tests.test_day33_central_risk import (
    EXPIRY,
    NIFTY,
    REF,
    _candidate_from_evaluation,
    _evaluation,
    _opportunity,
    _policy,
    _ranked,
)
from app.central_risk.engine import assess_candidate_risk
from app.quant.scenarios import PositionDirection

LOT = 50


async def _fake_market_data(db, u):
    return SimpleNamespace(token="tok", source=None)


def _manual_payload(client_order_id="manual-ack-0001", *, strike=20000.0,
                    order_id=None, symbol="NIFTY"):
    return {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "strategy_tag": "Custom",
        "starting_capital": 500000,
        "legs": [{
            "symbol": symbol,
            "expiration_date": EXPIRY,
            "strike_price": strike,
            "option_type": "call",
            "action": "buy",
            "quantity": 1,
            "lot_size": LOT,
        }],
    }


def _assess(client, headers, payload):
    r = client.post("/paper/executions/assess", headers=headers, json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def _acknowledge(client, headers, payload, token, *, acknowledged=True):
    body = {**payload, "assessment_token": token, "acknowledged": acknowledged}
    return client.post("/paper/executions/acknowledge", headers=headers, json=body)


def _register(client, headers, payload, token):
    a = _assess(client, headers, payload)
    r = _acknowledge(client, headers, payload, a["assessment_token"])
    assert r.status_code == 200, r.text
    return r.json()["acknowledgement_token"], a


# ---------------------------------------------------------------------------
# Manual acknowledgement API contract (Finding B)
# ---------------------------------------------------------------------------


class TestAcknowledgementContract:
    def test_true_acknowledgement_succeeds_without_mutating_trade(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-ack-true-0001")
        assessment = _assess(client, headers, payload)
        assert assessment["warnings"] == canonical_warnings(origin="manual")
        assert assessment["acknowledgement_required"] is True
        assert assessment["acknowledgement_token"] is None
        assert assessment["day32_status"] == "UNAVAILABLE"

        before = _counts(db_session)
        r = _acknowledge(client, headers, payload, assessment["assessment_token"])
        assert r.status_code == 200, r.text
        assert r.json()["acknowledgement_token"]
        # Acknowledgement alone never creates trade/execution rows.
        assert _counts(db_session) == before

    @pytest.mark.parametrize("ack_value", [False, "yes", 1, None])
    def test_false_or_invalid_acknowledgement_rejected(
            self, client, logged_in, ack_value):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-ack-bad-0001")
        assessment = _assess(client, headers, payload)
        r = _acknowledge(client, headers, payload,
                         assessment["assessment_token"], acknowledged=ack_value)
        assert r.status_code == 422, r.text

    def test_missing_acknowledgement_field_rejected(self, client, logged_in):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-ack-missing-0001")
        assessment = _assess(client, headers, payload)
        body = {**payload, "assessment_token": assessment["assessment_token"]}
        r = client.post("/paper/executions/acknowledge", headers=headers, json=body)
        assert r.status_code == 422

    def test_malformed_bodies_return_4xx_not_500(self, client, logged_in):
        headers = _headers(logged_in)
        bad_bodies = [
            {},
            {"assessment_token": "x"},
            {"assessment_token": "x", "acknowledged": True, "legs": "not-a-list"},
            {"client_order_id": "123", "symbol": "", "legs": [], "acknowledged": True,
             "assessment_token": "abcdefgh"},
            {"client_order_id": "manual-bad-0002", "symbol": "NIFTY",
             "legs": [{"bad": 1}], "acknowledged": True,
             "assessment_token": "abcdefgh"},
        ]
        for body in bad_bodies:
            r = client.post("/paper/executions/acknowledge", headers=headers, json=body)
            assert 400 <= r.status_code < 500, (body, r.status_code, r.text)

    def test_invalid_altered_expired_wrong_user_tokens_rejected(
            self, client, logged_in, db_session, monkeypatch):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-ack-token-0001")
        assessment = _assess(client, headers, payload)
        token = assessment["assessment_token"]

        # Garbage / altered signature (schema requires >= 8 chars).
        for bad in ["garbagegarbage", token + "x",
                    token.split(".")[0] + ".deadbeef"]:
            r = _acknowledge(client, headers, payload, bad)
            assert r.status_code == 409, (bad, r.text)
        r = _acknowledge(client, headers, payload, "short")
        assert r.status_code == 422

        # Wrong user: another identity cannot use user A's token.
        from tests.test_helpers import create_test_identity
        other_sid, _ = create_test_identity(db_session, "tok-ack-other-user")
        before = _counts(db_session)
        r = _acknowledge(client, _headers(other_sid), payload, token)
        assert r.status_code == 409
        assert _counts(db_session) == before

        # Expired token.
        future = ackmod.time.time() + ackmod._ACK_TTL_SECONDS + 60
        with patch("app.services.paper_acknowledgement.time.time", return_value=future):
            r = _acknowledge(client, headers, payload, token)
        assert r.status_code == 409

    def test_changed_request_cannot_use_old_token(self, client, logged_in):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-ack-change-0001", strike=20000.0)
        assessment = _assess(client, headers, payload)
        changed = _manual_payload("manual-ack-change-0001", strike=20100.0)
        r = _acknowledge(client, headers, changed, assessment["assessment_token"])
        assert r.status_code == 409

    def test_ack_token_only_authorizes_matching_request(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-ack-match-0001", strike=20000.0)
        ack_token, _ = _register(client, headers, payload, None)

        # Changed leg field with the acknowledged token -> rejected pre-write.
        changed = _manual_payload("manual-ack-match-0001", strike=20100.0)
        changed["acknowledgement_token"] = ack_token
        before = _counts(db_session)
        with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
             patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
             patch("app.routers.paper.require_market_data_credential_async",
                   side_effect=_fake_market_data):
            mp.return_value = {("NIFTY", EXPIRY, 20100.0, "call"): 100.0}
            r = client.post("/paper/executions", headers=headers, json=changed)
        assert r.status_code == 409
        assert "MANUAL_ACKNOWLEDGEMENT_REQUIRED" in r.json()["detail"]
        assert _counts(db_session) == before

        # Changed client_order_id -> rejected.
        changed_id = dict(payload, client_order_id="manual-ack-match-0002",
                          acknowledgement_token=ack_token)
        with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
             patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
             patch("app.routers.paper.require_market_data_credential_async",
                   side_effect=_fake_market_data):
            mp.return_value = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}
            r = client.post("/paper/executions", headers=headers, json=changed_id)
        assert r.status_code == 409
        assert _counts(db_session) == before

    def test_unacknowledged_assessment_token_cannot_pass_execution_gate(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-unack-0001")
        assessment = _assess(client, headers, payload)
        # Submit the assessment token directly as execution token.
        body = dict(payload, acknowledgement_token=assessment["assessment_token"])
        before = _counts(db_session)
        with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
             patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
             patch("app.routers.paper.require_market_data_credential_async",
                   side_effect=_fake_market_data):
            mp.return_value = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}
            r = client.post("/paper/executions", headers=headers, json=body)
        assert r.status_code == 409
        assert "MANUAL_ACKNOWLEDGEMENT_REQUIRED" in r.json()["detail"]
        assert _counts(db_session) == before

    def test_missing_signing_config_returns_controlled_error(
            self, client, logged_in, db_session, monkeypatch):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-nosign-0001")
        assessment = _assess(client, headers, payload)
        ack = _acknowledge(client, headers, payload,
                           assessment["assessment_token"])
        assert ack.status_code == 200, ack.text
        ack_token = ack.json()["acknowledgement_token"]
        before = _counts(db_session)
        monkeypatch.setattr(ackmod.settings, "TOKEN_ENCRYPTION_KEY", "")

        # Assessment returns the controlled configuration error.
        r = client.post("/paper/executions/assess", headers=headers, json=payload)
        assert r.status_code == 503
        assert "ACKNOWLEDGEMENT_SIGNING_UNAVAILABLE" in r.json()["detail"]

        # Acknowledgement verifies the token first; missing config must not be
        # collapsed into the ordinary 409 invalid-token response.
        r = _acknowledge(client, headers, payload,
                         assessment["assessment_token"])
        assert r.status_code == 503
        assert "ACKNOWLEDGEMENT_SIGNING_UNAVAILABLE" in r.json()["detail"]

        # Execution requires an acknowledged token; missing config returns the
        # same controlled 503 before any mutation.
        body = dict(payload, acknowledgement_token=ack_token)
        with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
             patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
             patch("app.routers.paper.require_market_data_credential_async",
                   side_effect=_fake_market_data):
            mp.return_value = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}
            r = client.post("/paper/executions", headers=headers, json=body)
        assert r.status_code == 503
        assert "ACKNOWLEDGEMENT_SIGNING_UNAVAILABLE" in r.json()["detail"]
        assert _counts(db_session) == before

        # Verification itself distinguishes unavailable config from a bad token.
        req = ExecutionRequestIn(**payload)
        with pytest.raises(SigningUnavailableError):
            verify_acknowledgement(
                "x.y", user_id="u", request=req,
                origin="manual", candidate_id=None, risk_status="MISSING",
                warnings=canonical_warnings(origin="manual"),
                require_acknowledged=True,
            )
        with pytest.raises(SigningUnavailableError):
            issue_acknowledgement(
                user_id="u", request=req,
                origin="manual", candidate_id=None, risk_status="MISSING",
                warnings=[], acknowledged=True,
            )


# ---------------------------------------------------------------------------
# Saved-template end-to-end flow (Finding A)
# ---------------------------------------------------------------------------


def _mock_resolution(tid=None, name=None, strike=25000.0, expiry=EXPIRY):
    return _MockResult(
        legs=[_MockLeg(resolved_strike=strike, resolved_expiry=expiry)],
        template_id=tid, template_name=name,
    )


def _create_template(client, session_id, name="Ack Template"):
    r = client.post(
        "/paper/templates",
        headers=_headers(session_id),
        json={"name": name, "symbol": "NIFTY", "legs": [{
            "action": "buy", "option_type": "call", "strike": 25000.0,
            "expiry": EXPIRY, "quantity": 1, "lot_size": LOT,
            "position": 0,
        }]},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _preview(client, session_id, tid, strike=25000.0, name="Ack Template"):
    with patch("app.services.template_resolution.resolve_legs",
               new_callable=AsyncMock) as mock:
        mock.return_value = _mock_resolution(tid, name, strike=strike)
        r = client.post(
            f"/paper/templates/{tid}/execute/preview",
            headers=_headers(session_id),
        )
    assert r.status_code == 200, r.text
    return r.json()


def _assess_order_from_preview(preview, client_order_id, starting_capital=500000):
    return {
        "client_order_id": client_order_id,
        "symbol": preview["symbol"],
        "strategy_tag": preview["template_name"] or "Template",
        "strategy_id": str(preview["template_id"]),
        "starting_capital": starting_capital,
        "legs": [{
            "symbol": leg["symbol"],
            "expiration_date": leg["expiration_date"],
            "strike_price": leg["strike_price"],
            "option_type": leg["option_type"],
            "action": leg["action"],
            "quantity": leg["quantity"],
            "lot_size": leg["lot_size"],
        } for leg in preview["legs"]],
    }


def _execute_template(client, session_id, tid, client_order_id, *,
                      token=None, confirmed=None, strike=25000.0,
                      name="Ack Template", expiry=EXPIRY, price=100.0):
    body = {
        "client_order_id": client_order_id,
        "starting_capital": 500000,
        "confirmed_strikes": (confirmed or {}).get("strikes", {0: strike}),
        "confirmed_expiries": (confirmed or {}).get("expiries", {0: expiry}),
    }
    if token is not None:
        body["acknowledgement_token"] = token
    with patch("app.services.template_resolution.resolve_legs",
               new_callable=AsyncMock) as mock_resolve, \
         patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mock_prices, \
         patch("app.routers.paper.require_market_open", new_callable=AsyncMock):
        mock_resolve.return_value = _mock_resolution(tid, name, strike=strike, expiry=expiry)
        mock_prices.return_value = {("NIFTY", expiry, strike, "call"): price}
        return client.post(
            f"/paper/templates/{tid}/execute",
            headers=_headers(session_id),
            json=body,
        )


class TestTemplateAcknowledgementFlow:
    def test_preview_assess_acknowledge_execute_and_replay(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        tid = _create_template(client, logged_in)
        before = _counts(db_session)

        preview = _preview(client, logged_in, tid)
        assert preview["template_id"] == tid
        assert preview["template_name"] == "Ack Template"
        assert _counts(db_session) == before  # preview is read-only

        cid = "tpl-ack-e2e-0001"
        order = _assess_order_from_preview(preview, cid)
        assessment = _assess(client, headers, order)
        assert assessment["origin"] == "manual"
        assert assessment["acknowledgement_required"] is True
        assert assessment["warnings"] == canonical_warnings(origin="manual")

        ack = _acknowledge(client, headers, order, assessment["assessment_token"])
        assert ack.status_code == 200, ack.text
        token = ack.json()["acknowledgement_token"]
        assert _counts(db_session) == before  # ack itself writes nothing

        resp = _execute_template(client, logged_in, tid, cid, token=token)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "FILLED"
        assert body["duplicated"] is False

        after = _counts(db_session)
        for key in ("executions", "orders", "positions", "transactions",
                    "trades", "journal_legs", "exposures"):
            assert after[key] == before[key] + 1, (key, after, before)

        execution = db_session.query(StrategyExecution).one()
        assert execution.strategy_id == str(tid)
        assert execution.strategy_tag == "Ack Template"
        meta = json.loads(execution.execution_metadata)
        assert meta["origin"] == "manual"
        assert meta["acknowledged"] is True
        assert meta["acknowledgement_verified"] is True
        assert meta["acknowledgement_required"] is True
        assert meta["day32_status"] == "UNAVAILABLE"
        assert "candidate_id" not in meta
        assert "opportunity_id" not in meta

        # Replay: same idempotency key returns original execution, no new rows.
        replay = _execute_template(client, logged_in, tid, cid, token=token)
        assert replay.status_code == 200, replay.text
        assert replay.json()["execution_id"] == body["execution_id"]
        assert replay.json()["duplicated"] is True
        assert _counts(db_session) == after

    def test_changed_leg_field_after_assessment_invalidates_token(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        tid = _create_template(client, logged_in)
        preview = _preview(client, logged_in, tid)
        cid = "tpl-ack-changed-leg-0001"
        order = _assess_order_from_preview(preview, cid)
        token, _ = _register(client, headers, order, None)

        before = _counts(db_session)
        # Server now resolves a different strike (one step, passes TOCTOU
        # validation) but the acknowledged token is fingerprint-bound to 25000.
        resp = _execute_template(client, logged_in, tid, cid, token=token,
                                 confirmed={"strikes": {0: 25050.0},
                                            "expiries": {0: EXPIRY}},
                                 strike=25050.0, price=110.0)
        assert resp.status_code == 409
        assert "MANUAL_ACKNOWLEDGEMENT_REQUIRED" in resp.json()["detail"]
        assert _counts(db_session) == before

    def test_changed_template_identity_invalidates_token(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        tid = _create_template(client, logged_in, "Original Name")
        preview = _preview(client, logged_in, tid, name="Original Name")
        cid = "tpl-ack-changed-id-0001"
        order = _assess_order_from_preview(preview, cid)
        token, _ = _register(client, headers, order, None)

        # Rename the template after acknowledgement: authoritative execution
        # identity (strategy_tag) changes, so the old token must not work.
        upd = client.put(f"/paper/templates/{tid}", headers=headers,
                         json={"name": "Renamed After Ack"})
        assert upd.status_code == 200, upd.text
        before = _counts(db_session)
        resp = _execute_template(client, logged_in, tid, cid, token=token,
                                 name="Renamed After Ack")
        assert resp.status_code == 409
        assert _counts(db_session) == before

        # Token for template A cannot authorize template B.
        tid_b = _create_template(client, logged_in, "Other Template")
        resp_b = _execute_template(client, logged_in, tid_b, cid, token=token,
                                   name="Other Template")
        assert resp_b.status_code == 409
        assert _counts(db_session) == before

    def test_template_execution_missing_signing_config_returns_503(
            self, client, logged_in, db_session, monkeypatch):
        headers = _headers(logged_in)
        tid = _create_template(client, logged_in)
        preview = _preview(client, logged_in, tid)
        cid = "tpl-nosign-0001"
        order = _assess_order_from_preview(preview, cid)
        token, _ = _register(client, headers, order, None)
        before = _counts(db_session)
        monkeypatch.setattr(ackmod.settings, "TOKEN_ENCRYPTION_KEY", "")
        resp = _execute_template(client, logged_in, tid, cid, token=token)
        assert resp.status_code == 503
        assert "ACKNOWLEDGEMENT_SIGNING_UNAVAILABLE" in resp.json()["detail"]
        assert _counts(db_session) == before

    def test_unacknowledged_template_execution_fails_pre_write(
            self, client, logged_in, db_session):
        tid = _create_template(client, logged_in)
        before = _counts(db_session)
        resp = _execute_template(client, logged_in, tid, "tpl-noack-0001")
        assert resp.status_code == 409
        assert "MANUAL_ACKNOWLEDGEMENT_REQUIRED" in resp.json()["detail"]
        assert _counts(db_session) == before

    def test_cross_user_template_and_token_rejected(
            self, client, logged_in, db_session):
        from tests.test_helpers import create_test_identity
        headers_a = _headers(logged_in)
        tid = _create_template(client, logged_in, "Owner A Template")
        preview = _preview(client, logged_in, tid, name="Owner A Template")
        order = _assess_order_from_preview(preview, "tpl-cross-0001")
        token_a, _ = _register(client, headers_a, order, None)

        other_sid, _ = create_test_identity(db_session, "tok-ack-cross-user")
        headers_b = _headers(other_sid)
        before = _counts(db_session)

        # User B cannot execute user A's template.
        resp = _execute_template(client, other_sid, tid, "tpl-cross-0001", token=token_a,
                                 name="Owner A Template")
        assert resp.status_code == 404
        assert _counts(db_session) == before

        # User B cannot reuse user A's acknowledged token on their own template.
        tid_b = _create_template(client, other_sid, "Owner B Template")
        order_b = _assess_order_from_preview(
            _preview(client, other_sid, tid_b, name="Owner B Template"),
            "tpl-cross-0001",
        )
        order_b["strategy_tag"] = "Owner A Template"
        order_b["strategy_id"] = str(tid)
        ack_b = _acknowledge(client, headers_b, order_b, token_a)
        assert ack_b.status_code in (409, 422)
        resp_b = _execute_template(client, other_sid, tid_b, "tpl-cross-0001",
                                   token=token_a, name="Owner B Template")
        assert resp_b.status_code == 409
        assert _counts(db_session) == before


# ---------------------------------------------------------------------------
# Canonical warnings and Day-32/Day-33 parity (Finding D)
# ---------------------------------------------------------------------------


class TestCanonicalWarnings:
    def test_day32_unavailable_not_mislabeled(self):
        w = canonical_warnings(origin="manual",
                               day32_result={"status": "UNAVAILABLE"})
        assert len(w) == 1
        assert "Day-32 assessment unavailable" in w[0]
        assert "not eligible" not in w[0].lower()

    def test_day32_ineligible_single_and_multiple_findings(self):
        one = canonical_warnings(origin="manual", day32_result={
            "status": "INELIGIBLE", "eligible": False,
            "findings": ["liquidity below floor"],
        })
        assert one == ["Day-32 gate not eligible: liquidity below floor"]
        multi = canonical_warnings(origin="manual", day32_result={
            "status": "INELIGIBLE", "eligible": False,
            "findings": ["liquidity below floor", "stale data"],
        })
        assert multi == [
            "Day-32 gate not eligible: liquidity below floor",
            "Day-32 gate not eligible: stale data",
        ]
        assert "INELIGIBLE" in canonical_warnings(
            origin="manual", day32_result={"status": "INELIGIBLE", "findings": []}
        )[0] or "not eligible" in canonical_warnings(
            origin="manual", day32_result={"status": "INELIGIBLE", "findings": []}
        )[0]

    def test_day32_eligible_and_candidate_statuses(self):
        generic = canonical_warnings(origin="manual",
                                     day32_result={"status": "ELIGIBLE"})
        assert generic and "Day-32 assessment unavailable" not in generic[0]
        assert canonical_warnings(
            origin="candidate", candidate_risk_status="PASS") == []
        warned = canonical_warnings(
            origin="candidate", candidate_risk_status="BLOCKED",
            candidate_risk_detail="unbounded loss")
        assert warned == ["Central risk BLOCKED: unbounded loss"]

    def test_changed_warning_set_invalidates_token(self):
        req = ExecutionRequestIn(**_manual_payload("warn-parity-0001"))
        w1 = canonical_warnings(
            origin="manual",
            day32_result={"status": "INELIGIBLE", "findings": ["finding A"]})
        w2 = canonical_warnings(
            origin="manual",
            day32_result={"status": "INELIGIBLE", "findings": ["finding B"]})
        token = issue_acknowledgement(
            user_id="u1", request=req, origin="manual", candidate_id=None,
            risk_status="MISSING", warnings=w1, acknowledged=True)
        assert verify_acknowledgement(
            token, user_id="u1", request=req, origin="manual",
            candidate_id=None, risk_status="MISSING", warnings=w1,
            require_acknowledged=True) is True
        assert verify_acknowledgement(
            token, user_id="u1", request=req, origin="manual",
            candidate_id=None, risk_status="MISSING", warnings=w2,
            require_acknowledged=True) is False

    def test_service_day32_findings_preserved_and_bound(self, db_session):
        d32 = {"status": "INELIGIBLE", "eligible": False,
               "findings": ["finding one", "finding two"]}
        req = ExecutionRequestIn(**_manual_payload("service-d32-0001"))
        prices = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}

        # No token -> rejected with zero rows.
        before = _counts(db_session)
        with pytest.raises(PaperExecutionError) as exc:
            execute_strategy("user-d32", req, db_session, prices,
                             day32_result=d32)
        assert exc.value.code == "MANUAL_ACKNOWLEDGEMENT_REQUIRED"
        assert _counts(db_session) == before

        # Token bound to different findings -> rejected.
        wrong_warnings = canonical_warnings(origin="manual", day32_result={
            "status": "INELIGIBLE", "findings": ["other"]})
        wrong_token = issue_acknowledgement(
            user_id="user-d32", request=req, origin="manual", candidate_id=None,
            risk_status="MISSING", warnings=wrong_warnings, acknowledged=True)
        with pytest.raises(PaperExecutionError):
            execute_strategy("user-d32", req, db_session, prices,
                             day32_result=d32, acknowledgement_token=wrong_token)
        assert _counts(db_session) == before

        # Token bound to the exact canonical Day-32 warnings -> succeeds.
        warnings = canonical_warnings(origin="manual", day32_result=d32)
        token = issue_acknowledgement(
            user_id="user-d32", request=req, origin="manual", candidate_id=None,
            risk_status="MISSING", warnings=warnings, acknowledged=True)
        out = execute_strategy("user-d32", req, db_session, prices,
                               day32_result=d32, acknowledgement_token=token)
        assert out.status == "FILLED"
        execution = db_session.query(StrategyExecution).one()
        meta = json.loads(execution.execution_metadata)
        assert meta["day32_status"] == "INELIGIBLE"
        assert meta["day32_findings"] == ["finding one", "finding two"]
        assert meta["warnings"] == warnings
        assert meta["acknowledged"] is True


# ---------------------------------------------------------------------------
# Audit integrity and advisory-vs-integrity separation (Finding E)
# ---------------------------------------------------------------------------


def _candidate_request(order_id, evaluation, candidate):
    legs = []
    for leg in evaluation.legs:
        legs.append(ExecutionLegIn(
            symbol=NIFTY, expiration_date=leg.expiry, strike_price=leg.strike,
            option_type=leg.option_type.value.lower(),
            action="buy" if leg.direction is PositionDirection.LONG else "sell",
            quantity=int(leg.quantity), lot_size=LOT,
        ))
    return ExecutionRequestIn(
        client_order_id=order_id, symbol=NIFTY,
        strategy_id=candidate.strategy_id, legs=legs,
    )


def _blocking_candidate():
    opp = _short_call_opp()
    ev = _blocking_evaluation(opp)
    candidate = _candidate_from_evaluation(ev, opp=opp)
    return opp, ev, candidate


class TestAuditAndRiskPolicy:
    def test_manual_success_audit_marks_real_acknowledgement(
            self, client, logged_in, db_session):
        headers = _headers(logged_in)
        payload = _manual_payload("manual-audit-0001")
        token, _ = _register(client, headers, payload, None)
        body = dict(payload, acknowledgement_token=token)
        with patch("app.routers.paper.resolve_market_prices", new_callable=AsyncMock) as mp, \
             patch("app.routers.paper.require_market_open", new_callable=AsyncMock), \
             patch("app.routers.paper.require_market_data_credential_async",
                   side_effect=_fake_market_data):
            mp.return_value = {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}
            r = client.post("/paper/executions", headers=headers, json=body)
        assert r.status_code == 200, r.text
        meta = json.loads(db_session.query(StrategyExecution).one().execution_metadata)
        assert meta["origin"] == "manual"
        assert meta["acknowledged"] is True
        assert meta["acknowledgement_verified"] is True
        assert meta["acknowledgement_required"] is True
        assert meta["day33_status"] == "MISSING"
        assert "candidate_id" not in meta and "opportunity_id" not in meta

    def test_automated_manual_bypass_not_mislabeled_acknowledged(self, db_session):
        req = ExecutionRequestIn(**_manual_payload("manual-auto-0001"))
        out = execute_strategy("user-auto", req, db_session,
                               {("NIFTY", EXPIRY, 20000.0, "call"): 100.0}, automated=True)
        assert out.status == "FILLED"
        meta = json.loads(db_session.query(StrategyExecution).one().execution_metadata)
        assert meta["automated"] is True
        assert meta["acknowledged"] is False
        assert meta["acknowledgement_verified"] is False

    def test_candidate_pass_no_ack_required_and_not_marked_acknowledged(self, db_session):
        from app.services.paper_risk import execute_gated_paper_entry, PAPER_ENTRY_POLICY
        opp = _opportunity("opp-ack-pass")
        ev = _evaluation(opportunity=opp)
        ranked = _ranked(opportunity=opp)
        req = _candidate_request("cand-pass-0001", ev,
                                 _candidate_from_evaluation(ev))
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in req.legs}
        # Even if an unacknowledged assessment token is supplied, PASS does not
        # treat token presence as consent.
        token_presence = issue_acknowledgement(
            user_id="user-pass", request=req, origin="candidate",
            candidate_id=None, risk_status="PASS", warnings=[],
            acknowledged=False)
        out = execute_gated_paper_entry(
            "user-pass", db_session, client_order_id="cand-pass-0001",
            symbol=NIFTY, legs=req.legs, starting_capital=500000.0,
            opportunity=opp, ranked_strikes=ranked, evaluation=ev,
            prices=prices, acknowledgement_token=token_presence,
            policy=PAPER_ENTRY_POLICY, reference_timestamp=REF)
        assert out.status == "FILLED"
        meta = json.loads(db_session.query(StrategyExecution).one().execution_metadata)
        assert meta["origin"] == "candidate"
        assert meta["risk_status"] == "PASS"
        assert meta["acknowledgement_required"] is False
        assert meta["acknowledged"] is False
        assert meta["acknowledgement_verified"] is False

    def test_candidate_non_pass_proceeds_with_explicit_ack(
            self, db_session):
        opp, ev, candidate = _blocking_candidate()
        policy = _policy(version="test-ack-block", allow_unbounded_loss=False)
        decision = assess_candidate_risk(candidate, policy, reference_timestamp=REF)
        assert decision.status.value != "PASS"
        detail = "; ".join(r.message for r in decision.blocking_reasons)
        if not detail:
            detail = "; ".join(i.message for i in decision.issues)
        warnings = canonical_warnings(
            origin="candidate", candidate_risk_status=decision.status.value,
            candidate_risk_detail=detail)
        req = _candidate_request("cand-block-0001", ev, candidate)
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in req.legs}

        # Without acknowledgement -> rejected pre-write.
        before = _counts(db_session)
        with pytest.raises(PaperExecutionError) as exc:
            execute_strategy("user-block", req, db_session, prices,
                             risk_candidate=candidate, risk_policy=policy,
                             reference_timestamp=REF)
        assert exc.value.code == "RISK_ACKNOWLEDGEMENT_REQUIRED"
        assert _counts(db_session) == before

        token = issue_acknowledgement(
            user_id="user-block", request=req, origin="candidate",
            candidate_id=candidate.candidate_id,
            risk_status=decision.status.value, warnings=warnings,
            acknowledged=True)
        out = execute_strategy("user-block", req, db_session, prices,
                               risk_candidate=candidate, risk_policy=policy,
                               reference_timestamp=REF,
                               acknowledgement_token=token)
        assert out.status == "FILLED"
        meta = json.loads(db_session.query(StrategyExecution).one().execution_metadata)
        assert meta["origin"] == "candidate"
        assert meta["risk_status"] == decision.status.value
        assert meta["candidate_id"] == candidate.candidate_id
        assert meta["opportunity_id"] == opp.opportunity_id
        assert meta["acknowledged"] is True
        assert meta["acknowledgement_verified"] is True
        assert meta["warnings"] == warnings

    def test_integrity_failure_cannot_be_overridden_by_ack(self, db_session):
        opp, ev, candidate = _blocking_candidate()
        policy = _policy(version="test-ack-mismatch", allow_unbounded_loss=False)
        decision = assess_candidate_risk(candidate, policy, reference_timestamp=REF)
        detail = "; ".join(r.message for r in decision.blocking_reasons) or \
            "; ".join(i.message for i in decision.issues)
        req = _candidate_request("cand-mismatch-0001", ev, candidate)
        # Change a material leg so it no longer matches the candidate.
        bad_legs = list(req.legs)
        bad_legs[0] = bad_legs[0].model_copy(update={"quantity": 2})
        bad_req = req.model_copy(update={"legs": bad_legs})
        tokens = [
            issue_acknowledgement(
                user_id="user-mismatch", request=r, origin="candidate",
                candidate_id=candidate.candidate_id,
                risk_status=decision.status.value,
                warnings=canonical_warnings(
                    origin="candidate",
                    candidate_risk_status=decision.status.value,
                    candidate_risk_detail=detail),
                acknowledged=True)
            for r in (req, bad_req)
        ]
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in bad_req.legs}
        before = _counts(db_session)
        for token in tokens:
            with pytest.raises(PaperExecutionError) as exc:
                execute_strategy("user-mismatch", bad_req, db_session, prices,
                                 risk_candidate=candidate, risk_policy=policy,
                                 reference_timestamp=REF,
                                 acknowledgement_token=token)
            assert exc.value.code == "CANDIDATE_LEG_MISMATCH"
        assert _counts(db_session) == before


# ---------------------------------------------------------------------------
# Token verifier hardening (Finding F)
# ---------------------------------------------------------------------------


def _sign_raw_payload(payload_obj) -> str:
    msg = base64.urlsafe_b64encode(
        json.dumps(payload_obj).encode()).decode().rstrip("=")
    sig = hmac.new(ackmod._key(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}.{sig}"


class TestVerificationHardening:
    def _req(self):
        return ExecutionRequestIn(**_manual_payload("verify-hard-0001"))

    def test_malformed_tokens_return_false_without_raising(self):
        req = self._req()
        warnings = canonical_warnings(origin="manual")
        malformed = [
            None, "", "no-dot", "a.b", "x.y.z", ".sig", "msg.",
            _sign_raw_payload(["not", "an", "object"]),
            _sign_raw_payload({"exp": "soon"}),
            _sign_raw_payload({"u": "u", "c": req.client_order_id, "rf": "x",
                               "origin": "manual", "risk_status": "MISSING",
                               "warnings": "not-a-list", "acknowledged": True,
                               "exp": 9999999999}),
            _sign_raw_payload({"u": "u", "c": req.client_order_id, "rf": "x",
                               "origin": "manual", "risk_status": "MISSING",
                               "warnings": [], "acknowledged": "yes",
                               "exp": 9999999999}),
            _sign_raw_payload({"u": "u", "c": req.client_order_id, "rf": "x",
                               "origin": "manual", "risk_status": "MISSING",
                               "warnings": [], "acknowledged": True}),
            _sign_raw_payload({"exp": True}),
        ]
        for token in malformed:
            assert verify_acknowledgement(
                token, user_id="u", request=req, origin="manual",
                candidate_id=None, risk_status="MISSING", warnings=warnings,
                require_acknowledged=True) is False

    def test_wrong_bindings_rejected(self):
        req = self._req()
        warnings = canonical_warnings(origin="manual")
        token = issue_acknowledgement(
            user_id="u1", request=req, origin="manual", candidate_id=None,
            risk_status="MISSING", warnings=warnings, acknowledged=True)
        base = dict(user_id="u1", request=req, origin="manual",
                    candidate_id=None, risk_status="MISSING", warnings=warnings,
                    require_acknowledged=True)
        assert verify_acknowledgement(token, **base) is True
        for key, bad in [
            ("user_id", "u2"),
            ("origin", "candidate"),
            ("candidate_id", "cand-1"),
            ("risk_status", "PASS"),
            ("warnings", ["different"]),
            ("require_acknowledged", True),
        ]:
            if key == "require_acknowledged":
                continue
            kw = dict(base)
            kw[key] = bad
            assert verify_acknowledgement(token, **kw) is False, key
        changed = req.model_copy(update={"client_order_id": "verify-hard-0002"})
        kw = dict(base, request=changed)
        assert verify_acknowledgement(token, **kw) is False

    def test_fingerprint_excludes_token_fields(self):
        req = self._req()
        with_token = req.model_copy(update={"acknowledgement_token": "abc.def"})
        assert request_fingerprint(req) == request_fingerprint(with_token)


# ---------------------------------------------------------------------------
# Central Risk INVALID is a hard domain-integrity rejection
# ---------------------------------------------------------------------------


def _valid_checked_ack_token(user_id, req, candidate, decision):
    """Build a real acknowledged token and prove verification accepts it."""
    detail = "; ".join(r.message for r in decision.blocking_reasons) or \
        "; ".join(i.message for i in decision.issues)
    warnings = canonical_warnings(
        origin="candidate", candidate_risk_status=decision.status.value,
        candidate_risk_detail=detail)
    token = issue_acknowledgement(
        user_id=user_id, request=req, origin="candidate",
        candidate_id=candidate.candidate_id,
        risk_status=decision.status.value, warnings=warnings,
        acknowledged=True)
    assert verify_acknowledgement(
        token, user_id=user_id, request=req, origin="candidate",
        candidate_id=candidate.candidate_id,
        risk_status=decision.status.value, warnings=warnings,
        require_acknowledged=True) is True
    return token


class TestRiskInvalidHardRejection:
    def _assert_rejected_pre_write(self, db_session, req, candidate, policy,
                                   user_id, expected_code):
        from app.central_risk.contracts import CentralRiskStatus
        decision = assess_candidate_risk(
            candidate, policy, reference_timestamp=REF)
        assert decision.status is CentralRiskStatus.INVALID
        token = _valid_checked_ack_token(user_id, req, candidate, decision)
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in req.legs}
        before = _counts(db_session)
        with pytest.raises(PaperExecutionError) as exc:
            execute_strategy(
                user_id, req, db_session, prices,
                risk_candidate=candidate, risk_policy=policy,
                reference_timestamp=REF,
                acknowledgement_token=token)
        assert exc.value.code == "RISK_INVALID"
        assert expected_code in exc.value.message
        assert _counts(db_session) == before
        assert db_session.query(StrategyExecution).count() == 0

    def test_invalid_lifecycle_cannot_be_overridden(self, db_session):
        from app.central_risk.contracts import CentralRiskIssueCode
        from app.strategy_lifecycle.contracts import StrategyLifecycleState
        opp = _opportunity("opp-inv-lifecycle")
        ev = _evaluation(opportunity=opp)
        candidate = _candidate_from_evaluation(
            ev, lifecycle=StrategyLifecycleState.BLOCKED)
        req = _candidate_request("cand-inv-life-0001", ev, candidate)
        policy = _policy(version="test-inv-lifecycle")
        self._assert_rejected_pre_write(
            db_session, req, candidate, policy, "user-inv-life",
            CentralRiskIssueCode.NOT_ELIGIBLE_CANDIDATE.value)

    def test_structurally_invalid_legs_cannot_be_overridden(self, db_session):
        from app.central_risk.contracts import CentralRiskIssueCode
        from tests.test_day33_central_risk import _leg
        ev = _evaluation(opportunity=_opportunity("opp-inv-struct"))
        bad_legs = (_leg(quantity=0.0),)
        candidate = _candidate_from_evaluation(ev, legs=bad_legs)
        # Service-level exact matching request with the same zero-quantity leg
        # (the HTTP schema rejects zero quantity before this point).
        bad_req_leg = ExecutionLegIn.model_construct(
            symbol=NIFTY, expiration_date=EXPIRY, strike_price=20000.0,
            option_type="call", action="buy", quantity=0, lot_size=LOT)
        req = ExecutionRequestIn.model_construct(
            client_order_id="cand-inv-struct-0001", symbol=NIFTY,
            strategy_tag="Custom", strategy_id=candidate.strategy_id,
            starting_capital=500000, legs=[bad_req_leg],
            acknowledgement_token=None)
        policy = _policy(version="test-inv-structure")
        self._assert_rejected_pre_write(
            db_session, req, candidate, policy, "user-inv-struct",
            CentralRiskIssueCode.STRUCTURAL_INVALID.value)

    def test_invalid_day31_evaluation_cannot_be_overridden(self, db_session):
        from app.central_risk.contracts import CentralRiskIssueCode
        ev = _evaluation(status_hint="invalid",
                         opportunity=_opportunity("opp-inv-day31"))
        candidate = _candidate_from_evaluation(ev)
        req = _candidate_request("cand-inv-day31-0001", ev, candidate)
        policy = _policy(version="test-inv-day31")
        self._assert_rejected_pre_write(
            db_session, req, candidate, policy, "user-inv-day31",
            CentralRiskIssueCode.INVALID_EVALUATION.value)

    def test_gated_invalid_day31_evaluation_cannot_be_overridden(self, db_session):
        from app.services.paper_risk import execute_gated_paper_entry
        opp = _opportunity("opp-inv-gated")
        ev = _evaluation(status_hint="invalid", opportunity=opp)
        ranked = _ranked(opportunity=opp)
        legs = _request_legs(ev)
        req = ExecutionRequestIn(
            client_order_id="cand-inv-gated-0001", symbol=NIFTY,
            strategy_id=ev.strategy_id, strategy_tag=ev.strategy_id,
            starting_capital=500000.0, legs=legs)
        # A token bound to the IDs the manual fallback would present. The
        # invalid gate must reject before that fallback is reachable.
        day32 = {"status": "INELIGIBLE", "eligible": False,
                 "findings": ["Day-31 Strategy Evaluation is INVALID"]}
        warnings = canonical_warnings(origin="manual", day32_result=day32)
        token = issue_acknowledgement(
            user_id="user-inv-gated", request=req, origin="manual",
            candidate_id=None, risk_status="MISSING", warnings=warnings,
            acknowledged=True)
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in legs}
        before = _counts(db_session)
        with pytest.raises(PaperExecutionError) as exc:
            execute_gated_paper_entry(
                "user-inv-gated", db_session, client_order_id="cand-inv-gated-0001",
                symbol=NIFTY, legs=legs, starting_capital=500000.0,
                opportunity=opp, ranked_strikes=ranked, evaluation=ev,
                prices=prices, acknowledgement_token=token)
        assert exc.value.code == "RISK_INVALID"
        assert "INVALID_EVALUATION" in exc.value.message
        assert _counts(db_session) == before
        assert db_session.query(StrategyExecution).count() == 0

    def test_advisory_partial_with_valid_ack_proceeds(self, db_session):
        ev = _evaluation(status_hint="partial",
                         opportunity=_opportunity("opp-ack-partial"))
        candidate = _candidate_from_evaluation(ev)
        req = _candidate_request("cand-ack-partial-0001", ev, candidate)
        policy = _policy(version="test-ack-partial",
                         maximum_standalone_loss=None,
                         maximum_scenario_loss=None)
        decision = assess_candidate_risk(
            candidate, policy, reference_timestamp=REF)
        assert decision.status.value == "PARTIAL"
        token = _valid_checked_ack_token(
            "user-ack-partial", req, candidate, decision)
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in req.legs}
        out = execute_strategy(
            "user-ack-partial", req, db_session, prices,
            risk_candidate=candidate, risk_policy=policy,
            reference_timestamp=REF, acknowledgement_token=token)
        assert out.status == "FILLED"
        meta = json.loads(
            db_session.query(StrategyExecution).one().execution_metadata)
        assert meta["risk_status"] == "PARTIAL"
        assert meta["acknowledged"] is True
        assert meta["acknowledgement_verified"] is True

    def test_advisory_unavailable_with_valid_ack_proceeds(self, db_session):
        ev = _evaluation(status_hint="unavailable",
                         opportunity=_opportunity("opp-ack-unav"))
        candidate = _candidate_from_evaluation(ev)
        req = _candidate_request("cand-ack-unav-0001", ev, candidate)
        policy = _policy(version="test-ack-unav")
        decision = assess_candidate_risk(
            candidate, policy, reference_timestamp=REF)
        assert decision.status.value == "UNAVAILABLE"
        token = _valid_checked_ack_token(
            "user-ack-unav", req, candidate, decision)
        prices = {(leg.symbol.upper(), leg.expiration_date, leg.strike_price, leg.option_type): 100.0
                  for leg in req.legs}
        out = execute_strategy(
            "user-ack-unav", req, db_session, prices,
            risk_candidate=candidate, risk_policy=policy,
            reference_timestamp=REF, acknowledgement_token=token)
        assert out.status == "FILLED"
        meta = json.loads(
            db_session.query(StrategyExecution).one().execution_metadata)
        assert meta["risk_status"] == "UNAVAILABLE"
        assert meta["acknowledged"] is True
        assert meta["acknowledgement_verified"] is True
