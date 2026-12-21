"""IMAP reply, auto-reply, and bounce detection.

The IMAP transport is never touched: every test monkeypatches
``reply_tracker.fetch_messages`` (not ``_imap_fetch``) and feeds plain dicts,
so the suite runs without a mailbox or network access.
"""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from backend import app as app_module
from backend import outreach, reply_tracker

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def _at(*, minutes=0, hours=0, days=0):
    return outreach._iso(NOW + timedelta(minutes=minutes, hours=hours, days=days))


def _template(template_id, name, subject, body):
    return {
        "id": template_id,
        "name": name,
        "subject": subject,
        "body": body,
        "brand_id": "",
        "prompt": "",
    }


def _state(followups=None):
    state = outreach._normalise(
        {
            "senders": [
                {
                    "id": "snd_1",
                    "email": "sender@example.com",
                    "name": "Sender",
                    "provider": "zoho",
                    "host": "smtp.zoho.com",
                    "username": "sender@example.com",
                    "password": "app-password",
                    "hourly_limit": 0,
                    "daily_limit": 0,
                    # IMAP is opt-in; the poll loop only visits enabled senders.
                    "imap_enabled": True,
                    "imap_host": "",
                    "imap_port": 0,
                    "imap_security": "",
                    "imap_username": "",
                }
            ],
            "templates": [
                _template("tpl_initial", "Initial", "Original subject", "Initial body"),
                _template("tpl_f1", "Follow one", "Step one subject", "Follow one"),
            ],
            "campaigns": [
                {
                    "id": "cmp_1",
                    "name": "Sequence",
                    "status": "running",
                    "sender_id": "snd_1",
                    "template_id": "tpl_initial",
                    "timezone": "UTC",
                    "hourly_limit": 100,
                    "daily_limit": 500,
                    "work_start_hour": 0,
                    "work_end_hour": 24,
                    "weekdays_only": False,
                    "delay_min_minutes": 1,
                    "delay_max_minutes": 1,
                    "followups": followups or [],
                    "followup_enabled": True,
                }
            ],
            "recipients": [_recipient()],
            "events": [],
        }
    )
    state["settings"] = {"hourly_limit": 100, "daily_limit": 500}
    return state


def _recipient(**overrides):
    recipient = {
        "id": "rcp_1",
        "campaign_id": "cmp_1",
        "sender_id": "snd_1",
        "email": "lead@example.com",
        "first_name": "Ada",
        "company_name": "Northwind",
        "status": "awaiting_followup",
        "scheduled_at": _at(minutes=-30),
        "sent_at": _at(minutes=-20),
        "attempts": 1,
        "error": "",
        "subject": "Original subject",
        "message_id": "<sent-1@example.com>",
        "thread_references": ["<sent-1@example.com>"],
        "followup_step": 0,
        "next_followup_at": _at(days=2),
        "sequence_complete": False,
        "created_at": _at(days=-1),
        "updated_at": _at(minutes=-20),
    }
    recipient.update(overrides)
    return recipient


def _message(**overrides):
    message = {
        "uid": 42,
        "message_id": "<reply-1@example.com>",
        "in_reply_to": "<sent-1@example.com>",
        "references": "<sent-1@example.com>",
        "from_addr": "lead@example.com",
        "subject": "Re: Original subject",
        "received_at": _at(minutes=-5),
        "body_snippet": "Thanks  for\nthe note, happy to talk.",
        "is_auto_reply": False,
        "is_bounce": False,
        "bounce_failed_recipient": "",
        "bounce_reason": "",
    }
    message.update(overrides)
    return message


def _wire(monkeypatch, state, *, messages=None, error=None, sent=None):
    """Points the tracker at an in-memory state and a fake mailbox."""
    clock = {"now": NOW}
    monkeypatch.setattr(outreach, "_now", lambda: clock["now"])
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))
    monkeypatch.setattr(outreach, "load_state", lambda: state)
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    monkeypatch.setattr(outreach, "_assert_queue_backend", lambda: None)
    monkeypatch.setattr(outreach, "decrypt_sender_account", lambda account: dict(account))
    monkeypatch.setattr(outreach.suppressions, "is_suppressed", lambda email: False)

    captured = sent if sent is not None else []

    def fake_send(account, email, subject, html, body, **kwargs):
        captured.append({"email": email, "subject": subject})
        return True, "", "sent"

    monkeypatch.setattr(outreach, "send_account_email", fake_send)

    calls = []

    def fake_fetch(sender, since_uid):
        calls.append({"sender": dict(sender), "since_uid": since_uid})
        if error is not None:
            raise error
        return list(messages or [])

    monkeypatch.setattr(reply_tracker, "fetch_messages", fake_fetch)
    return clock, captured, calls


def test_human_reply_marks_replied_and_cancels_followups(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    _wire(monkeypatch, state, messages=[_message()])

    result = reply_tracker.imap_poll_once()

    recipient = state["recipients"][0]
    assert result["processed"] == 1
    assert recipient["status"] == "replied"
    assert recipient["reply_kind"] == "human"
    assert recipient["replied_at"] == _at(minutes=-5)
    assert recipient["reply_message_id"] == "<reply-1@example.com>"
    assert recipient["reply_snippet"] == "Thanks for the note, happy to talk."
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None
    assert outreach.has_replied(recipient) is True
    replied_events = [event for event in state["events"] if event["type"] == "replied"]
    assert len(replied_events) == 1
    assert replied_events[0]["message"] == "Replied: Re: Original subject"


def test_threaded_reply_from_alias_stops_queued_followup(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    _, sent, _ = _wire(
        monkeypatch,
        state,
        messages=[_message(from_addr="lead-alias@example.net")],
    )

    result = reply_tracker.imap_poll_once()
    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert result["processed"] == 1
    assert sent == []
    assert recipient["status"] == "replied"
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None


def test_auto_reply_does_not_cancel_followups(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    scheduled = state["recipients"][0]["next_followup_at"]
    _wire(
        monkeypatch,
        state,
        messages=[
            _message(
                subject="Automatic reply: Out of office",
                is_auto_reply=True,
                body_snippet="I am away until Monday.",
            )
        ],
    )

    reply_tracker.imap_poll_once()

    recipient = state["recipients"][0]
    assert recipient["reply_kind"] == "auto_reply"
    assert recipient["reply_snippet"] == "I am away until Monday."
    # The sequence keeps running: an out-of-office is not a decision.
    assert recipient["status"] == "awaiting_followup"
    assert recipient["replied_at"] is None
    assert recipient["sequence_complete"] is False
    assert recipient["next_followup_at"] == scheduled
    assert outreach.has_replied(recipient) is False
    assert [event["type"] for event in state["events"]] == ["auto_reply"]


def test_bounce_marks_bounced_and_cancels_followups(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    _wire(
        monkeypatch,
        state,
        messages=[
            _message(
                message_id="<ndr-1@example.com>",
                in_reply_to="",
                references="",
                from_addr="postmaster@example.com",
                subject="Undelivered Mail Returned to Sender",
                is_bounce=True,
                bounce_failed_recipient="lead@example.com",
                bounce_reason="550 5.1.1 User unknown",
                body_snippet="",
            )
        ],
    )

    reply_tracker.imap_poll_once()

    recipient = state["recipients"][0]
    assert recipient["status"] == "bounced"
    assert recipient["bounce_reason"] == "550 5.1.1 User unknown"
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None
    assert recipient["reply_kind"] is None
    assert recipient["replied_at"] is None
    assert outreach.has_replied(recipient) is False
    bounce_events = [event for event in state["events"] if event["type"] == "bounced"]
    assert len(bounce_events) == 1
    assert bounce_events[0]["message"] == "Bounced: 550 5.1.1 User unknown"


def test_unrelated_message_is_ignored(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    before = dict(state["recipients"][0])
    _wire(
        monkeypatch,
        state,
        messages=[
            _message(
                message_id="<newsletter@example.com>",
                in_reply_to="",
                references="",
                from_addr="news@example.com",
                subject="Weekly digest",
                body_snippet="News you can use.",
            )
        ],
    )

    result = reply_tracker.imap_poll_once()

    recipient = state["recipients"][0]
    # Nothing about the sequence changed; only the message-id ledger moved.
    assert recipient["status"] == before["status"]
    assert recipient["next_followup_at"] == before["next_followup_at"]
    assert recipient["sequence_complete"] == before["sequence_complete"]
    assert recipient["replied_at"] is None
    assert recipient["reply_kind"] is None
    assert result["processed"] == 1
    assert state["events"] == []


def test_message_is_processed_once(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    _wire(monkeypatch, state, messages=[_message()])

    reply_tracker.imap_poll_once()
    first_uid = state["senders"][0]["last_imap_uid"]
    reply_tracker.imap_poll_once()

    sender = state["senders"][0]
    assert "<reply-1@example.com>" in sender["imap_processed_ids"]
    # The first poll processed UID 42; the duplicate poll must not regress it.
    assert first_uid == 42
    assert sender["last_imap_uid"] == 42
    replied_events = [event for event in state["events"] if event["type"] == "replied"]
    assert len(replied_events) == 1
    assert state["recipients"][0]["status"] == "replied"


def test_imap_auth_failure_does_not_crash_poll(monkeypatch):
    state = _state()
    # A second IMAP-enabled sender proves one failure never stops the loop.
    state["senders"].append(
        {
            "id": "snd_2",
            "email": "sender2@example.com",
            "name": "Sender two",
            "provider": "gmail",
            "host": "smtp.gmail.com",
            "username": "sender2@example.com",
            "password": "app-password",
            "imap_enabled": True,
        }
    )
    state["campaigns"].append(
        {
            "id": "cmp_2",
            "name": "Second",
            "status": "running",
            "sender_id": "snd_2",
            "template_id": "tpl_initial",
            "timezone": "UTC",
            "followups": [],
        }
    )
    state["recipients"].append(
        _recipient(
            id="rcp_2",
            campaign_id="cmp_2",
            sender_id="snd_2",
            email="lead2@example.com",
            message_id="<sent-2@example.com>",
            thread_references=["<sent-2@example.com>"],
        )
    )
    outreach._normalise(state)
    before = dict(state["recipients"][0])
    error = reply_tracker.ImapAuthError("feature not available for your account")
    _, _, calls = _wire(monkeypatch, state)

    def fake_fetch(sender, since_uid):
        calls.append({"sender": dict(sender), "since_uid": since_uid})
        if sender.get("id") == "snd_1":
            raise error
        return [
            _message(
                uid=7,
                message_id="<reply-2@example.com>",
                in_reply_to="<sent-2@example.com>",
                references="<sent-2@example.com>",
                from_addr="lead2@example.com",
            )
        ]

    monkeypatch.setattr(reply_tracker, "fetch_messages", fake_fetch)

    result = reply_tracker.imap_poll_once()

    failed = state["senders"][0]
    healthy = state["senders"][1]
    assert result["processed"] == 1
    assert failed["last_imap_error"] == "feature not available for your account"
    assert failed["last_imap_error_kind"] == "auth"
    assert failed["last_imap_checked_at"] == _at()
    # The first sender's failure did not stop the second sender from polling.
    assert healthy["last_imap_error"] is None
    assert healthy["last_imap_checked_at"] == _at()
    assert healthy["last_imap_uid"] == 7
    assert state["recipients"][1]["status"] == "replied"
    assert state["recipients"][0]["status"] == before["status"]


def test_provider_defaults_for_imap():
    assert outreach.imap_config({"provider": "gmail"}) | {"password": ""} == {
        "host": "imap.gmail.com",
        "port": 993,
        "security": "ssl",
        "username": "",
        "password": "",
    }
    assert outreach.imap_config({"provider": "zoho"}) | {"password": ""} == {
        "host": "imap.zoho.com",
        "port": 993,
        "security": "ssl",
        "username": "",
        "password": "",
    }
    assert outreach.imap_config({"provider": "smtp"}) | {"password": ""} == {
        "host": "",
        "port": 0,
        "security": "ssl",
        "username": "",
        "password": "",
    }
    explicit = outreach.imap_config(
        {
            "provider": "zoho",
            "imap_host": "imap.zoho.eu",
            "imap_port": 143,
            "imap_security": "starttls",
            "imap_username": "mailbox@example.com",
            "username": "login@example.com",
            "password": "secret",
        }
    )
    assert explicit == {
        "host": "imap.zoho.eu",
        "port": 143,
        "security": "starttls",
        "username": "mailbox@example.com",
        "password": "secret",
    }


def test_zoho_free_plan_error_is_surfaced_verbatim(monkeypatch):
    state = _state()
    verbatim = "feature not available for your account"
    _wire(
        monkeypatch,
        state,
        error=reply_tracker.ImapAuthError(verbatim),
    )
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)

    reply_tracker.imap_poll_once()
    assert verbatim in state["senders"][0]["last_imap_error"]

    response = TestClient(app_module.app).get("/api/senders/snd_1")

    assert response.status_code == 200
    body = response.json()
    assert verbatim in body["last_imap_error"]
    assert body["last_imap_error_kind"] == "auth"

    test_response = TestClient(app_module.app).post("/api/senders/snd_1/imap-test")
    test_body = test_response.json()
    assert test_body["ok"] is False
    assert test_body["error"] == verbatim
    assert test_body["error_kind"] == "auth"
    assert test_body["message_count"] == 0


def test_reply_cancels_pending_followup(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    # The follow-up is already due, so only the reply can stop the send.
    state["recipients"][0]["next_followup_at"] = _at(minutes=-1)
    _, sent, _ = _wire(monkeypatch, state, messages=[_message()])

    outreach.process_queue(max_sends=1)
    assert len(sent) == 1  # the follow-up was due before the poll

    reply_tracker.imap_poll_once()
    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert len(sent) == 1
    assert recipient["status"] == "replied"
    assert recipient["next_followup_at"] is None
    assert recipient["sequence_complete"] is True
