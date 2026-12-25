import logging

from fastapi.testclient import TestClient

from backend import app as app_module
from backend import database, outreach, reply_tracker

from tests.test_reply_tracking import _message, _state, _wire


def test_check_replies_reports_counts(monkeypatch):
    state = _state()
    _wire(monkeypatch, state, messages=[_message()])

    report = reply_tracker.check_replies()

    assert report["ok"] is True
    assert report["senders_checked"] == 1
    assert report["messages_seen"] == 1
    assert report["replies_matched"] == 1
    assert report["errors"] == 0
    assert state["recipients"][0]["status"] == "replied"


def test_check_replies_logs_reply_check_line(monkeypatch, caplog):
    state = _state()
    _wire(monkeypatch, state, messages=[_message()])

    with caplog.at_level(logging.INFO, logger="email-automation.reply-tracker"):
        reply_tracker.check_replies()

    lines = [r.getMessage() for r in caplog.records if "[REPLY CHECK]" in r.getMessage()]
    assert len(lines) == 1
    assert "messages=1" in lines[0] and "matched=1" in lines[0]


def test_check_replies_counts_errors(monkeypatch):
    state = _state()
    _wire(monkeypatch, state, error=reply_tracker.ImapConnectionError("boom"))

    report = reply_tracker.check_replies()

    assert report["ok"] is False
    assert report["errors"] == 1
    assert report["messages_seen"] == 0


def test_check_endpoint_requires_secret(monkeypatch):
    state = _state()
    _wire(monkeypatch, state, messages=[_message()])
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: True)
    monkeypatch.setattr(app_module.config, "QUEUE_TICK_SECRET", "s3cret")
    client = TestClient(app_module.app)

    assert client.post("/api/replies/check").status_code == 401
    assert client.post("/api/replies/check?secret=wrong").status_code == 401
    ok = client.post("/api/replies/check", headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 200
    assert ok.json()["replies_matched"] == 1


def test_finish_send_logs_send_line(monkeypatch, caplog):
    state = _state()
    _wire(monkeypatch, state)
    recipient = state["recipients"][0]

    with caplog.at_level(logging.INFO, logger=outreach.logger.name):
        outreach.finish_send(
            state["campaigns"][0]["id"],
            recipient["id"],
            "sent",
            message_id="<abc@example.com>",
        )

    lines = [r.getMessage() for r in caplog.records if "[SEND]" in r.getMessage()]
    assert len(lines) == 1
    assert recipient["email"] in lines[0] and "<abc@example.com>" in lines[0]


def test_pool_checks_connections_on_checkout(monkeypatch):
    captured = {}

    class FakePool:
        check_connection = staticmethod(lambda conn: None)

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def open(self, **kwargs):
            pass

        def connection(self):
            raise RuntimeError("stop")

        def close(self):
            pass

    monkeypatch.setattr(database, "ConnectionPool", FakePool)
    monkeypatch.setattr(database, "_pool", None)
    monkeypatch.setattr(database.config, "DATABASE_URL", "postgresql://x")
    try:
        database._get_pool()
    except RuntimeError:
        pass

    assert captured["check"] is FakePool.check_connection
