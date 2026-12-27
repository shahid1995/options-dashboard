"""Regression tests for test-fixture teardown ordering."""

import app.db


def test_monkeypatched_session_local_restored_before_token_store_teardown(monkeypatch):
    """A test's SessionLocal patch must be undone before reset_token_store teardown.

    Regression: the autouse ``fast_backfill_request_delay`` fixture previously
    depended on pytest's shared ``monkeypatch`` fixture. Because autouse
    fixtures set up before explicit fixtures, the shared monkeypatch was torn
    down *after* ``reset_token_store``. A test's fake ``app.db.SessionLocal``
    was therefore still active during ``token_store.clear_token()`` cleanup,
    raising ``AttributeError`` because the fake query lacks ``update()``.
    """

    class _FakeQuery:
        pass

    class _FakeDb:
        def query(self, *_args):
            return _FakeQuery()

        def close(self):
            return None

    original = app.db.SessionLocal
    monkeypatch.setattr(app.db, "SessionLocal", lambda: _FakeDb())
    assert app.db.SessionLocal is not original
