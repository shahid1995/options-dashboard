from __future__ import annotations

import httpx

from app.services.upstox import _error_details


def test_entry_message_with_top_level_error_code():
    response = httpx.Response(
        403,
        json={
            "errors": [{"message": "Upstox Plus plan required"}],
            "errorCode": "UDAPI1149",
        },
    )
    message, code = _error_details(response)
    assert message == "Upstox Plus plan required"
    assert code == "UDAPI1149"


def test_entry_message_with_top_level_error_code_snake():
    response = httpx.Response(
        403,
        json={
            "errors": [{"message": "Forbidden"}],
            "error_code": "E42",
        },
    )
    message, code = _error_details(response)
    assert message == "Forbidden"
    assert code == "E42"


def test_entry_own_code_takes_precedence():
    response = httpx.Response(
        403,
        json={
            "errors": [{"message": "Forbidden", "code": "ENTRY"}],
            "errorCode": "TOP",
        },
    )
    message, code = _error_details(response)
    assert message == "Forbidden"
    assert code == "ENTRY"


def test_no_entry_top_level_code():
    response = httpx.Response(403, json={"errorCode": "TOP"})
    message, code = _error_details(response)
    assert code == "TOP"


def test_malformed_non_dict():
    response = httpx.Response(403, json=["bad"])
    message, code = _error_details(response)
    assert code is None
    response2 = httpx.Response(403, text="not json")
    message2, code2 = _error_details(response2)
    assert code2 is None
    assert "not json" in message2 or message2