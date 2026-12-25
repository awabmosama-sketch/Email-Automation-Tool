"""Reply-inbox senders: replies land in a different connected mailbox."""

import pytest

from backend import outreach, reply_tracker
from tests.test_reply_tracking import NOW, _message, _recipient, _state, _wire


def _inbox_state():
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    sending = state["senders"][0]
    sending["imap_enabled"] = False
    sending["reply_inbox_sender_id"] = "snd_inbox"
    state["senders"].append(
        {
            "id": "snd_inbox",
            "email": "replies@example.com",
            "name": "Replies",
            "provider": "zoho",
            "host": "smtp.zoho.com",
            "password": "pw",
            "imap_enabled": True,
        }
    )
    return state


def test_reply_in_inbox_mailbox_stops_sequence_for_other_sender(monkeypatch):
    state = _inbox_state()
    _, sent, calls = _wire(monkeypatch, state, messages=[_message()])

    result = reply_tracker.imap_poll_once()
    outreach.process_queue(max_sends=1)

    assert [call["sender"]["id"] for call in calls] == ["snd_inbox"]
    assert result["processed"] == 1
    recipient = state["recipients"][0]
    assert recipient["status"] == "replied"
    assert recipient["sequence_complete"] is True
    assert sent == []


def test_unthreaded_reply_matches_only_with_inbox_link(monkeypatch):
    unthreaded = _message(in_reply_to="", references="")
    linked = _inbox_state()
    _wire(monkeypatch, linked, messages=[unthreaded])
    reply_tracker.imap_poll_once()
    assert linked["recipients"][0]["status"] == "replied"

    unlinked = _inbox_state()
    unlinked["senders"][0]["reply_inbox_sender_id"] = ""
    _wire(monkeypatch, unlinked, messages=[unthreaded])
    reply_tracker.imap_poll_once()
    assert unlinked["recipients"][0]["status"] == "awaiting_followup"


def test_reply_to_header_uses_inbox_address(monkeypatch):
    state = _inbox_state()
    state["recipients"] = [
        _recipient(status="queued", sent_at=None, message_id="", thread_references=[],
                   scheduled_at=outreach._iso(NOW), next_followup_at=None)
    ]
    accounts = []
    _wire(monkeypatch, state)

    def fake_send(account, email, subject, html, body, **kwargs):
        accounts.append(account)
        return True, "", "sent"

    monkeypatch.setattr(outreach, "send_account_email", fake_send)
    outreach.process_queue(max_sends=1)

    assert accounts and accounts[0]["reply_to"] == "replies@example.com"


def test_inbox_must_track_replies_and_is_protected(monkeypatch):
    state = _inbox_state()
    _wire(monkeypatch, state)

    state["senders"][1]["imap_enabled"] = False
    with pytest.raises(outreach.OutreachError):
        outreach.update_sender("snd_1", {"email": "sender@example.com",
                                         "password": "x", "provider": "zoho",
                                         "reply_inbox_sender_id": "snd_inbox"})
    state["senders"][1]["imap_enabled"] = True
    outreach.update_sender("snd_1", {"email": "sender@example.com", "password": "x",
                                     "provider": "zoho",
                                     "reply_inbox_sender_id": "snd_inbox"})
    with pytest.raises(outreach.OutreachError) as error:
        outreach.delete_sender("snd_inbox")
    assert error.value.status_code == 409


def test_send_snapshots_resolved_inbox(monkeypatch):
    state = _inbox_state()
    state["recipients"] = [
        _recipient(status="queued", sent_at=None, message_id="", thread_references=[],
                   scheduled_at=outreach._iso(NOW), next_followup_at=None)
    ]
    _wire(monkeypatch, state)
    monkeypatch.setattr(outreach, "send_account_email", lambda *a, **k: (True, "", "sent"))
    outreach.process_queue(max_sends=1)
    assert state["recipients"][0]["reply_inbox_sender_id"] == "snd_inbox"

    own = _inbox_state()
    own["senders"][0]["reply_inbox_sender_id"] = ""
    own["recipients"] = [
        _recipient(status="queued", sent_at=None, message_id="", thread_references=[],
                   scheduled_at=outreach._iso(NOW), next_followup_at=None)
    ]
    _wire(monkeypatch, own)
    outreach.process_queue(max_sends=1)
    assert own["recipients"][0]["reply_inbox_sender_id"] == "snd_1"


def test_snapshot_survives_later_link_change(monkeypatch):
    state = _inbox_state()
    state["recipients"][0]["reply_inbox_sender_id"] = "snd_inbox"
    state["senders"][0]["reply_inbox_sender_id"] = ""
    _wire(monkeypatch, state, messages=[_message(in_reply_to="", references="")])

    reply_tracker.imap_poll_once()

    assert state["recipients"][0]["status"] == "replied"


def test_snapshot_pointing_elsewhere_is_not_tracked_here(monkeypatch):
    state = _inbox_state()
    state["recipients"][0]["reply_inbox_sender_id"] = "snd_1"
    _wire(monkeypatch, state, messages=[_message(in_reply_to="", references="")])

    reply_tracker.imap_poll_once()

    assert state["recipients"][0]["status"] != "replied"


def test_legacy_recipient_without_snapshot_uses_current_link(monkeypatch):
    state = _inbox_state()
    assert "reply_inbox_sender_id" not in state["recipients"][0]
    _wire(monkeypatch, state, messages=[_message(in_reply_to="", references="")])

    reply_tracker.imap_poll_once()

    assert state["recipients"][0]["status"] == "replied"
