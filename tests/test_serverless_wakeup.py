"""Serverless wake-up catch-up: the toggle, due claims, and the window math."""

import copy
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from backend import app as app_module
from backend import outreach


def _iso(moment):
    return moment.astimezone(timezone.utc).isoformat()


def _state(scheduled_at):
    return {
        "serverless_catchup_enabled": True,
        "last_catchup_tick": "",
        "senders": [
            {
                "id": "snd_1",
                "email": "sender@example.com",
                "provider": "smtp",
                "host": "smtp.example.com",
                "password": "x",
                "hourly_limit": 10,
                "daily_limit": 10,
            }
        ],
        "brands": [],
        "templates": [{"id": "tpl_1", "subject": "Hi", "body": "Body"}],
        "campaigns": [
            {
                "id": "cmp_1",
                "status": "running",
                "sender_id": "snd_1",
                "template_id": "tpl_1",
                "timezone": "UTC",
                "hourly_limit": 10,
                "daily_limit": 10,
                "work_start_hour": 9,
                "work_end_hour": 18,
                "weekdays_only": False,
                "delay_min_minutes": 1,
                "delay_max_minutes": 1,
            }
        ],
        "recipients": [
            {
                "id": "rcp_1",
                "campaign_id": "cmp_1",
                "email": "lead@example.com",
                "status": "scheduled",
                "scheduled_at": scheduled_at,
                "created_at": scheduled_at,
            }
        ],
        "events": [],
    }


def _prepare(monkeypatch, state, now):
    """Freezes time and swaps the queue's IO for an in-memory send recorder."""
    sent = []

    def fake_send(account, email, subject, html, body, **kwargs):
        sent.append(email)
        return True, "", ""

    monkeypatch.setattr(outreach, "_now", lambda: now)
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    monkeypatch.setattr(outreach, "load_state", lambda: copy.deepcopy(state))
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))
    monkeypatch.setattr(outreach, "_assert_queue_backend", lambda: None)
    monkeypatch.setattr(outreach, "send_account_email", fake_send)
    monkeypatch.setattr(outreach, "decrypt_sender_account", lambda sender: sender)
    monkeypatch.setattr(outreach.suppressions, "is_suppressed", lambda email: False)
    monkeypatch.setattr(outreach, "_sender_caps_allow", lambda *args: True)
    monkeypatch.setattr(app_module, "enforce_rate_limit", lambda *args, **kwargs: None)
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    return sent


def test_serverless_wake_up_catches_up_overdue_sends(monkeypatch):
    now = datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc)  # 2 PM, inside window
    state = _state(_iso(now - timedelta(days=1)))
    sent = _prepare(monkeypatch, state, now)

    response = TestClient(app_module.app).post("/api/queue/wake")

    assert response.status_code == 200
    body = response.json()
    assert body["dispatch"] is True
    assert sent == ["lead@example.com"]
    assert state["recipients"][0]["status"] == "sent"
    assert state["last_catchup_tick"] == _iso(now)


def test_serverless_wake_up_waits_if_outside_window(monkeypatch):
    now = datetime(2026, 6, 10, 20, 0, tzinfo=timezone.utc)  # 8 PM, outside window
    state = _state(_iso(now - timedelta(days=1)))
    sent = _prepare(monkeypatch, state, now)

    response = TestClient(app_module.app).post("/api/queue/wake")

    assert response.status_code == 200
    assert sent == []
    recipient = state["recipients"][0]
    assert recipient["status"] == "scheduled"
    rescheduled = outreach._parse_dt(recipient["scheduled_at"])
    assert rescheduled.date() == (now + timedelta(days=1)).date()
    assert rescheduled.hour == 9
    assert state["last_catchup_tick"] == _iso(now)


def test_wake_endpoint_respects_settings_toggle(monkeypatch):
    now = datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc)
    state = _state(_iso(now - timedelta(days=1)))
    state["serverless_catchup_enabled"] = False
    sent = _prepare(monkeypatch, state, now)

    response = TestClient(app_module.app).post("/api/queue/wake")

    assert response.status_code == 200
    body = response.json()
    assert body["dispatch"] is False
    assert body["reason"] == "disabled"
    assert sent == []
    assert state["recipients"][0]["status"] == "scheduled"
    assert state["last_catchup_tick"] == ""


def test_overdue_email_sends_immediately_if_inside_window(monkeypatch):
    """A past-due row is sent when the current time is inside the window.

    Regression: scheduling used to push an overdue timestamp into the future,
    so a queue wake at 2 PM never sent the email that was due yesterday.
    """
    now = datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc)  # 2 PM, inside window
    state = _state(_iso(now - timedelta(days=1, hours=4)))
    sent = _prepare(monkeypatch, state, now)

    result = outreach.process_queue(max_sends=5)

    assert result["processed"] == 1
    assert sent == ["lead@example.com"]
    recipient = state["recipients"][0]
    assert recipient["status"] == "sent"
    assert outreach._parse_dt(recipient["sent_at"]) == now


def test_settings_route_round_trips_the_toggle(monkeypatch):
    state = _state(_iso(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc)))
    _prepare(monkeypatch, state, datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc))

    client = TestClient(app_module.app)
    assert client.get("/api/settings/serverless").json()[
        "serverless_catchup_enabled"
    ] is True
    updated = client.put(
        "/api/settings/serverless",
        json={"serverless_catchup_enabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["serverless_catchup_enabled"] is False
    assert client.get("/api/settings/serverless").json()[
        "serverless_catchup_enabled"
    ] is False
