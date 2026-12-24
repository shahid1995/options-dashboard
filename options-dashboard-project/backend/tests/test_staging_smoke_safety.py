"""Local regression tests for the staging smoke safety guards.

These tests run WITHOUT ``STAGING_SMOKE=1`` and never touch the network.
They prove that the live staging smoke suite:

* refuses to mutate a broker-smoke account unless it is a dedicated
  disposable account in a pristine state (no broker authorization, no stored
  BYOB credentials, no pre-existing token or connection row);
* never treats the general verified-account variables as broker-smoke
  identities;
* refuses fabricated/reserved registration recipients and skips live
  registration-email tests when no authorised recipient is configured.

The local in-memory-sender auth tests (``test_auth_account_flows.py`` etc.)
remain the primary registration/verification evidence.
"""

from pathlib import Path

import pytest

from tests.staging_smoke import conftest as smoke_conftest
from tests.staging_smoke.safety import (
    BrokerSmokeSafetyError,
    RegistrationRecipientError,
    validate_broker_login_probe,
    validate_broker_start_state,
    validate_disposable_broker_identity,
    validate_no_existing_token,
    validate_registration_recipient,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
STAGING_SMOKE_DIR = BACKEND_DIR / "tests" / "staging_smoke"


# ---------------------------------------------------------------------------
# Broker identity guard
# ---------------------------------------------------------------------------
def _clean_me(email="disposable-a@staging-mail.test-real.example.org"):
    # Deliberately uses a non-reserved domain shape; the identity guard does
    # not care about domains, only about account state fields.
    return {
        "email": email,
        "status": "active",
        "identity_source": "email",
        "broker_provider": None,
    }


def _clean_status():
    return {"has_analytics_token": False, "broker": "UPSTOX"}


def test_clean_disposable_identity_is_accepted():
    validate_disposable_broker_identity(
        _clean_me("disposable@staging-mail.invalid-not-reserved.example"), "disposable@staging-mail.invalid-not-reserved.example"
    )


def test_identity_guard_rejects_broker_provider_stamp():
    me = _clean_me()
    me["broker_provider"] = "UPSTOX"
    with pytest.raises(BrokerSmokeSafetyError, match="broker_provider"):
        validate_disposable_broker_identity(me, me["email"])


def test_identity_guard_rejects_non_active_account():
    me = _clean_me()
    me["status"] = "pending_verification"
    with pytest.raises(BrokerSmokeSafetyError, match="status"):
        validate_disposable_broker_identity(me, me["email"])


def test_identity_guard_rejects_non_email_identity_source():
    me = _clean_me()
    me["identity_source"] = "google"
    with pytest.raises(BrokerSmokeSafetyError, match="identity_source"):
        validate_disposable_broker_identity(me, me["email"])


def test_identity_guard_rejects_email_mismatch():
    with pytest.raises(BrokerSmokeSafetyError, match="does not match"):
        validate_disposable_broker_identity(_clean_me("someone-else@real-domain.com"), "disposable@real-domain.com")


def test_identity_guard_rejects_missing_expected_email():
    with pytest.raises(BrokerSmokeSafetyError, match="does not match"):
        validate_disposable_broker_identity(_clean_me(), "")


def test_identity_guard_rejects_non_json_body():
    with pytest.raises(BrokerSmokeSafetyError, match="JSON object"):
        validate_disposable_broker_identity("not-a-dict", "a@b.com")


# ---------------------------------------------------------------------------
# Broker token / connection / BYOB-credentials preflight guards
# ---------------------------------------------------------------------------
def test_clean_start_state_is_accepted():
    validate_broker_start_state(
        _clean_status(), 400, {"detail": "No UPSTOX credentials found. Store your broker API key/secret"}
    )


def test_start_state_rejects_existing_analytics_token():
    status = {"has_analytics_token": True, "broker": "UPSTOX"}
    with pytest.raises(BrokerSmokeSafetyError, match="Analytics Token"):
        validate_broker_start_state(status, 400, {"detail": "No credentials found"})


def test_start_state_rejects_existing_connection_row_without_token():
    # A real OAuth connection (or an earlier run's leftover data-only row)
    # exposes connection_id even when it has no token. Refuse at module start.
    status = {"has_analytics_token": False, "connection_id": "conn-123", "broker": "UPSTOX"}
    with pytest.raises(BrokerSmokeSafetyError, match="connection row"):
        validate_broker_start_state(status, 400, {"detail": "No credentials found"})


def test_start_state_rejects_non_json_status():
    with pytest.raises(BrokerSmokeSafetyError, match="JSON object"):
        validate_broker_start_state(["not", "a", "dict"], 400, {"detail": "No credentials found"})


@pytest.mark.parametrize(
    "status_code, body",
    [
        (302, {"detail": "redirect"}),
        (200, {"ok": True}),
        (400, {"detail": "Something else went wrong"}),
        (400, {"detail": "Broker login required"}),
        (500, {"detail": "No credentials found"}),
    ],
)
def test_start_state_rejects_unsafe_login_probe(status_code, body):
    with pytest.raises(BrokerSmokeSafetyError, match="BYOB credentials"):
        validate_broker_start_state(_clean_status(), status_code, body)


def test_login_probe_accepts_401_style_body_text_when_400_with_credentials():
    validate_broker_login_probe(400, {"detail": "No UPSTOX credentials found."})


def test_login_probe_rejects_plain_text_redirect():
    with pytest.raises(BrokerSmokeSafetyError):
        validate_broker_login_probe(302, "Redirecting to accounts.upstox.com")


def test_per_store_guard_rejects_existing_token():
    with pytest.raises(BrokerSmokeSafetyError, match="Analytics Token"):
        validate_no_existing_token({"has_analytics_token": True, "broker": "UPSTOX"})


def test_per_store_guard_allows_leftover_data_only_row_without_token():
    # After remove_analytics_token() the row remains (connection_id present)
    # with data_status inactive; only has_analytics_token matters per-store.
    validate_no_existing_token(
        {"has_analytics_token": False, "connection_id": "row-1", "broker": "UPSTOX"}
    )


def test_per_store_guard_requires_boolean_false_not_missing_or_none():
    with pytest.raises(BrokerSmokeSafetyError):
        validate_no_existing_token({"broker": "UPSTOX"})
    with pytest.raises(BrokerSmokeSafetyError):
        validate_no_existing_token({"has_analytics_token": None, "broker": "UPSTOX"})


# ---------------------------------------------------------------------------
# Dedicated broker-smoke env helpers (never fall back to general accounts)
# ---------------------------------------------------------------------------
_BROKER_ENV_VARS = (
    "STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL",
    "STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD",
    "STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL_2",
    "STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD_2",
    "STAGING_SMOKE_VERIFIED_EMAIL",
    "STAGING_SMOKE_VERIFIED_PASSWORD",
    "STAGING_SMOKE_VERIFIED_EMAIL_2",
    "STAGING_SMOKE_VERIFIED_PASSWORD_2",
    "STAGING_SMOKE_REGISTRATION_RECIPIENT",
)


@pytest.fixture(autouse=True)
def _clear_smoke_env(monkeypatch):
    for name in _BROKER_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_broker_account_skips_when_dedicated_vars_absent(monkeypatch):
    with pytest.raises(pytest.skip.Exception):
        smoke_conftest.broker_disposable_account_from_env()


def test_broker_account_never_falls_back_to_general_verified_account(monkeypatch):
    monkeypatch.setenv("STAGING_SMOKE_VERIFIED_EMAIL", "person@real-domain.com")
    monkeypatch.setenv("STAGING_SMOKE_VERIFIED_PASSWORD", "secret-value")
    monkeypatch.setenv("STAGING_SMOKE_VERIFIED_EMAIL_2", "person2@real-domain.com")
    monkeypatch.setenv("STAGING_SMOKE_VERIFIED_PASSWORD_2", "secret-value-2")
    with pytest.raises(pytest.skip.Exception):
        smoke_conftest.broker_disposable_account_from_env()
    with pytest.raises(pytest.skip.Exception):
        smoke_conftest.broker_disposable_account_from_env("_2")


def test_broker_account_requires_both_email_and_password(monkeypatch):
    monkeypatch.setenv("STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL", "disposable@real-domain.com")
    with pytest.raises(pytest.skip.Exception):
        smoke_conftest.broker_disposable_account_from_env()


def test_broker_account_uses_dedicated_vars_and_suffix(monkeypatch):
    monkeypatch.setenv("STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL", "disposable-a@real-domain.com")
    monkeypatch.setenv("STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD", "pw-a")
    monkeypatch.setenv("STAGING_BROKER_SMOKE_DISPOSABLE_EMAIL_2", "disposable-b@real-domain.com")
    monkeypatch.setenv("STAGING_BROKER_SMOKE_DISPOSABLE_PASSWORD_2", "pw-b")
    assert smoke_conftest.broker_disposable_account_from_env() == {
        "email": "disposable-a@real-domain.com",
        "password": "pw-a",
    }
    assert smoke_conftest.broker_disposable_account_from_env("_2") == {
        "email": "disposable-b@real-domain.com",
        "password": "pw-b",
    }


# ---------------------------------------------------------------------------
# Registration recipient guard
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "recipient",
    [
        "staging-smoke@company.com",
        "smoke+staging@company.co.uk",
        "abc123@mailosaur.io",
        "qa-user@notexample.com",
    ],
)
def test_registration_recipient_accepts_authorised_addresses(recipient):
    assert validate_registration_recipient(recipient) == recipient
    assert validate_registration_recipient(f"  {recipient}  ") == recipient


@pytest.mark.parametrize(
    "recipient",
    [
        None,
        "",
        "   ",
        "not-an-email",
        "a@b@c.com",
        "a b@company.com",
        "a@",
        "@company.com",
        "a@company",
        "a@-bad-.com",
        "smoke-abc@smoke.example.com",
        "smoke-abc@example.com",
        "user@example.org",
        "user@example.net",
        "user@example.edu",
        "user@sub.example.com",
        "user@foo.invalid",
        "user@foo.test",
        "user@localhost",
        "user@foo.localhost",
        "user@foo.example",
    ],
)
def test_registration_recipient_rejects_missing_malformed_and_fabricated(recipient):
    with pytest.raises(RegistrationRecipientError):
        validate_registration_recipient(recipient)


def test_registration_account_skips_when_recipient_absent():
    with pytest.raises(pytest.skip.Exception):
        smoke_conftest.registration_account_from_env()


def test_registration_account_ignores_general_verified_email_when_recipient_absent(monkeypatch):
    monkeypatch.setenv("STAGING_SMOKE_VERIFIED_EMAIL", "person@real-domain.com")
    monkeypatch.setenv("STAGING_SMOKE_VERIFIED_PASSWORD", "secret-value")
    with pytest.raises(pytest.skip.Exception):
        smoke_conftest.registration_account_from_env()


@pytest.mark.parametrize(
    "fabricated",
    [
        "smoke-abc@smoke.example.com",
        "user@example.org",
        "user@foo.invalid",
        "not-an-email",
    ],
)
def test_registration_account_refuses_fabricated_recipient(monkeypatch, fabricated):
    monkeypatch.setenv("STAGING_SMOKE_REGISTRATION_RECIPIENT", fabricated)
    with pytest.raises(pytest.fail.Exception, match="not a safe recipient"):
        smoke_conftest.registration_account_from_env()


def test_registration_account_returns_authorised_recipient_with_runtime_password(monkeypatch):
    monkeypatch.setenv("STAGING_SMOKE_REGISTRATION_RECIPIENT", " staging-smoke@company.com ")
    account = smoke_conftest.registration_account_from_env()
    assert account["email"] == "staging-smoke@company.com"
    assert account["password"]
    # Password is runtime-generated; never persisted in env.
    assert account["password"] != ""


# ---------------------------------------------------------------------------
# Suite source guards: no fabricated addresses / general accounts in
# destructive tests
# ---------------------------------------------------------------------------
def test_broker_smoke_source_uses_only_dedicated_disposable_helpers():
    import ast

    source = (STAGING_SMOKE_DIR / "test_staging_broker_smoke.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstrings.add(id(body[0].value))
    code_strings = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]
    code_names = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    } | {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    # Executable code must never reference the general verified-account helper
    # or its environment variables (docstrings explaining the rule are fine).
    assert "verified_account_from_env" not in code_names
    assert not any("STAGING_SMOKE_VERIFIED" in value for value in code_strings)
    assert "broker_disposable_account_from_env" in code_names
    assert "validate_broker_start_state" in code_names
    assert "validate_no_existing_token" in code_names
    assert "token_written_by_suite" in code_strings


def test_registration_smoke_source_contains_no_fabricated_addresses():
    source = (STAGING_SMOKE_DIR / "test_staging_auth_smoke.py").read_text(encoding="utf-8")
    conftest_source = (STAGING_SMOKE_DIR / "conftest.py").read_text(encoding="utf-8")
    assert "generate_test_email" not in source
    assert "generate_test_email" not in conftest_source
    assert "smoke.example.com" not in source
    assert "registration_account_from_env" in source
    # The only remaining mention of the fabricated domain in the suite is the
    # guard module's docstring explaining what it refuses.
    assert "smoke.example.com" not in conftest_source


# ---------------------------------------------------------------------------
# Broker smoke helper wiring (fake transport, no network)
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, status_code, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else repr(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


class _FakeClient:
    """Records calls and serves canned responses keyed by (method, path)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))
        return self.routes[(("GET", path))]

    def post(self, path, json=None):
        self.calls.append(("POST", path, json))
        return self.routes[(("POST", path))]

    def delete(self, path, params=None):
        self.calls.append(("DELETE", path, params))
        return self.routes[(("DELETE", path))]

    def mutating_calls(self):
        return [c for c in self.calls if c[0] in ("POST", "DELETE")]


def _broker_module():
    from tests.staging_smoke import test_staging_broker_smoke

    return test_staging_broker_smoke


def _me_payload(email="disposable@real-domain.com", **overrides):
    payload = {
        "email": email,
        "status": "active",
        "identity_source": "email",
        "broker_provider": None,
    }
    payload.update(overrides)
    return payload


_STATUS_PATH = "/auth/analytics-token/status"
_CREDS_400 = {"detail": "No UPSTOX credentials found. Store your broker API key/secret via POST /auth/connect first."}


def test_preflight_refuses_broker_provider_and_never_probes_oauth_or_mutates():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", "/auth/me"): _FakeResponse(200, _me_payload(broker_provider="UPSTOX")),
            ("GET", _STATUS_PATH): _FakeResponse(200, _clean_status()),
        }
    )
    with pytest.raises(BrokerSmokeSafetyError, match="broker_provider"):
        broker._preflight_broker_account(client, "disposable@real-domain.com")
    # Refused before the login probe could mint OAuth state; no mutations.
    assert all(c[1] != "/auth/login?broker=UPSTOX" for c in client.calls)
    assert client.mutating_calls() == []


def test_preflight_refuses_existing_token_and_never_probes_or_mutates():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", "/auth/me"): _FakeResponse(200, _me_payload()),
            ("GET", _STATUS_PATH): _FakeResponse(
                200, {"has_analytics_token": True, "connection_id": "conn-1", "broker": "UPSTOX"}
            ),
        }
    )
    with pytest.raises(BrokerSmokeSafetyError, match="Analytics Token"):
        broker._preflight_broker_account(client, "disposable@real-domain.com")
    assert all(c[1] != "/auth/login?broker=UPSTOX" for c in client.calls)
    assert client.mutating_calls() == []


def test_preflight_refuses_existing_connection_row_and_never_probes_or_mutates():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", "/auth/me"): _FakeResponse(200, _me_payload()),
            ("GET", _STATUS_PATH): _FakeResponse(
                200, {"has_analytics_token": False, "connection_id": "conn-1", "broker": "UPSTOX"}
            ),
        }
    )
    with pytest.raises(BrokerSmokeSafetyError, match="connection row"):
        broker._preflight_broker_account(client, "disposable@real-domain.com")
    assert all(c[1] != "/auth/login?broker=UPSTOX" for c in client.calls)
    assert client.mutating_calls() == []


def test_preflight_refuses_stored_byob_credentials_via_login_probe():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", "/auth/me"): _FakeResponse(200, _me_payload()),
            ("GET", _STATUS_PATH): _FakeResponse(200, _clean_status()),
            ("GET", "/auth/login?broker=UPSTOX"): _FakeResponse(
                302, text="Redirecting to https://api.upstox.com/v2/login"
            ),
        }
    )
    with pytest.raises(BrokerSmokeSafetyError, match="BYOB credentials"):
        broker._preflight_broker_account(client, "disposable@real-domain.com")
    assert client.mutating_calls() == []


def test_preflight_accepts_pristine_disposable_account():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", "/auth/me"): _FakeResponse(200, _me_payload()),
            ("GET", _STATUS_PATH): _FakeResponse(200, _clean_status()),
            ("GET", "/auth/login?broker=UPSTOX"): _FakeResponse(400, _CREDS_400),
        }
    )
    broker._preflight_broker_account(client, "disposable@real-domain.com")
    assert client.mutating_calls() == []


def test_store_helper_refuses_without_post_when_token_exists():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", _STATUS_PATH): _FakeResponse(
                200, {"has_analytics_token": True, "connection_id": "conn-1", "broker": "UPSTOX"}
            ),
        }
    )
    ctx = {"client": client, "state": {"token_written_by_suite": False}}
    with pytest.raises(BrokerSmokeSafetyError, match="Analytics Token"):
        broker._store_smoke_token(ctx, "smoke-fake")
    assert client.calls and all(c[0] == "GET" for c in client.calls)
    assert ctx["state"]["token_written_by_suite"] is False


def test_cleanup_helper_never_deletes_token_it_did_not_write():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", _STATUS_PATH): _FakeResponse(
                200, {"has_analytics_token": True, "connection_id": "conn-1", "broker": "UPSTOX"}
            ),
        }
    )
    ctx = {"client": client, "state": {"token_written_by_suite": False}}
    broker._cleanup_smoke_token(ctx)
    # No status probe even needed; certainly no DELETE of a foreign token.
    assert client.calls == []
    assert ctx["state"]["token_written_by_suite"] is False


def test_store_helper_cleans_up_its_own_token_when_post_fails():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", _STATUS_PATH): _FakeResponse(200, _clean_status()),
            ("POST", "/auth/connect-analytics-token"): _FakeResponse(500, {"detail": "boom"}),
            ("DELETE", "/auth/analytics-token"): _FakeResponse(200, {"ok": True}),
        }
    )
    # After the failed POST, status now shows the token landed; cleanup must
    # delete it because the suite set ownership before the POST.
    statuses = iter(
        [
            _FakeResponse(200, _clean_status()),
            _FakeResponse(200, {"has_analytics_token": True, "connection_id": "row-1", "broker": "UPSTOX"}),
        ]
    )

    def get(path, params=None):
        client.calls.append(("GET", path, params))
        return next(statuses)

    client.get = get
    ctx = {"client": client, "state": {"token_written_by_suite": False}}
    r = broker._store_smoke_token(ctx, "smoke-fake")
    assert r.status_code == 500
    deletes = [c for c in client.calls if c[0] == "DELETE"]
    assert len(deletes) == 1
    assert ctx["state"]["token_written_by_suite"] is False


def test_store_and_cleanup_helpers_happy_path_track_ownership():
    broker = _broker_module()
    client = _FakeClient(
        {
            ("GET", _STATUS_PATH): _FakeResponse(200, _clean_status()),
            ("POST", "/auth/connect-analytics-token"): _FakeResponse(200, {"ok": True}),
            ("DELETE", "/auth/analytics-token"): _FakeResponse(200, {"ok": True}),
        }
    )
    ctx = {"client": client, "state": {"token_written_by_suite": False}}
    r = broker._store_smoke_token(ctx, "smoke-fake")
    assert r.status_code == 200
    assert ctx["state"]["token_written_by_suite"] is True

    # Now the status reports the suite's token; cleanup deletes it once.
    client.routes[("GET", _STATUS_PATH)] = _FakeResponse(
        200, {"has_analytics_token": True, "connection_id": "row-1", "broker": "UPSTOX"}
    )
    broker._cleanup_smoke_token(ctx)
    deletes = [c for c in client.calls if c[0] == "DELETE"]
    assert len(deletes) == 1
    assert ctx["state"]["token_written_by_suite"] is False

    # A second cleanup is a no-op: ownership is released.
    broker._cleanup_smoke_token(ctx)
    deletes = [c for c in client.calls if c[0] == "DELETE"]
    assert len(deletes) == 1
