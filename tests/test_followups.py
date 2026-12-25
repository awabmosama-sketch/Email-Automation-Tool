"""Follow-up sequences: scheduling, threading, suppression, and caps."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend import outreach, reply_tracker, sender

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


def _state(followups=None, hourly_limit=100, daily_limit=500):
    state = outreach._normalise(
        {
            "senders": [
                {
                    "id": "snd_1",
                    "email": "sender@example.com",
                    "name": "Sender",
                    "provider": "smtp",
                    "host": "smtp.example.com",
                    "password": "x",
                    "hourly_limit": 0,
                    "daily_limit": 0,
                }
            ],
            "templates": [
                _template("tpl_initial", "Initial", "Original subject", "Initial body"),
                _template(
                    "tpl_f1", "Follow one", "Step one subject", "Follow one for {{First Name}}"
                ),
                _template(
                    "tpl_f2", "Follow two", "Step two subject", "Follow two for {{First Name}}"
                ),
            ],
            "campaigns": [
                {
                    "id": "cmp_1",
                    "name": "Sequence",
                    "status": "running",
                    "sender_id": "snd_1",
                    "template_id": "tpl_initial",
                    "timezone": "UTC",
                    "hourly_limit": hourly_limit,
                    "daily_limit": daily_limit,
                    "work_start_hour": 0,
                    "work_end_hour": 24,
                    "weekdays_only": False,
                    "delay_min_minutes": 1,
                    "delay_max_minutes": 1,
                    "followups": followups or [],
                    "followup_enabled": True,
                }
            ],
            "recipients": [],
            "events": [],
        }
    )
    state["settings"] = {"hourly_limit": 100, "daily_limit": 500}
    return state


def _recipient(status="queued", **overrides):
    recipient = {
        "id": "rcp_1",
        "campaign_id": "cmp_1",
        "sender_id": "snd_1",
        "email": "lead@example.com",
        "first_name": "Ada",
        "company_name": "Northwind",
        "status": status,
        "scheduled_at": "",
        "sent_at": "",
        "attempts": 0,
        "error": "",
        "subject": "",
        "message_id": "",
        "thread_references": [],
        "followup_step": 0,
        "next_followup_at": None,
        "sequence_complete": False,
        "created_at": outreach._iso(),
        "updated_at": outreach._iso(),
    }
    recipient.update(overrides)
    return recipient


def _reply_message(in_reply_to, from_addr="lead@example.com"):
    return {
        "uid": 99,
        "message_id": "<reply@example.com>",
        "in_reply_to": in_reply_to,
        "references": in_reply_to,
        "from_addr": from_addr,
        "subject": "Re: Original subject",
        "received_at": _at(),
        "body_snippet": "Thanks for the note.",
        "is_auto_reply": False,
        "is_bounce": False,
        "bounce_failed_recipient": "",
        "bounce_reason": "",
    }


def _wire(monkeypatch, state, sent_messages=None):
    clock = {"now": NOW}
    monkeypatch.setattr(outreach, "_now", lambda: clock["now"])
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    monkeypatch.setattr(outreach, "_assert_queue_backend", lambda: None)
    monkeypatch.setattr(outreach.suppressions, "is_suppressed", lambda email: False)
    monkeypatch.setattr(outreach, "decrypt_sender_account", lambda account: dict(account))

    captured = sent_messages if sent_messages is not None else []

    def fake_send(account, email, subject, html, body, **kwargs):
        captured.append(
            {
                "email": email,
                "subject": subject,
                "body": body,
                "message_id": kwargs.get("message_id"),
                "in_reply_to": kwargs.get("in_reply_to"),
                "references": kwargs.get("references"),
            }
        )
        return True, "", "sent"

    monkeypatch.setattr(outreach, "send_account_email", fake_send)
    return clock, captured


def test_initial_send_schedules_first_followup(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["recipients"] = [_recipient()]
    clock, captured = _wire(monkeypatch, state)

    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    sent_at = datetime.fromisoformat(recipient["sent_at"])
    assert datetime.fromisoformat(recipient["next_followup_at"]) == sent_at + timedelta(days=3)
    assert recipient["followup_step"] == 0
    assert recipient["sequence_complete"] is False
    assert recipient["message_id"].startswith("<")
    assert recipient["thread_references"] == [recipient["message_id"]]
    assert captured[0]["message_id"] == recipient["message_id"]
    assert clock["now"] == datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def test_followup_sends_when_due(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    prior_message_id = "<prior@example.com>"
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(),
            message_id=prior_message_id,
            thread_references=[prior_message_id],
            followup_step=0,
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
    ]
    _, captured = _wire(monkeypatch, state)

    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert recipient["followup_step"] == 1
    assert captured[0]["body"] == "Follow one for Ada"
    assert captured[0]["subject"].startswith("Re: ")
    assert captured[0]["in_reply_to"] == prior_message_id
    assert prior_message_id in captured[0]["references"]
    assert recipient["message_id"] in captured[0]["references"]
    assert recipient["thread_references"] == [
        prior_message_id,
        recipient["message_id"],
    ]


def test_sequence_completes_after_last_step(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(),
            message_id="<prior@example.com>",
            thread_references=["<prior@example.com>"],
            followup_step=0,
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
    ]
    _wire(monkeypatch, state)

    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert recipient["followup_step"] == 1
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None


def test_followup_not_sent_when_suppressed(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(),
            message_id="<prior@example.com>",
            thread_references=["<prior@example.com>"],
            followup_step=0,
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
    ]
    _, captured = _wire(monkeypatch, state)
    monkeypatch.setattr(outreach, "has_replied", lambda recipient: True)

    result = outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert result["processed"] == 0
    assert captured == []
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None
    assert recipient["followup_step"] == 0


def test_followup_respects_hourly_cap(monkeypatch):
    state = _state(
        followups=[{"delay_days": 3, "template_id": "tpl_f1"}],
        hourly_limit=1,
    )
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(),
            message_id="<prior@example.com>",
            thread_references=["<prior@example.com>"],
            followup_step=0,
            next_followup_at=_at(minutes=1),
            subject="Original subject",
        )
    ]
    clock, _ = _wire(monkeypatch, state)

    clock["now"] = NOW + timedelta(minutes=1)
    assert outreach.claim_due() == []

    clock["now"] = NOW + timedelta(hours=1, minutes=1)
    claims = outreach.claim_due()
    assert len(claims) == 1
    assert claims[0]["is_followup"] is True


def test_threading_headers_are_well_formed(monkeypatch):
    state = _state(
        followups=[
            {"delay_days": 3, "template_id": "tpl_f1"},
            {"delay_days": 4, "template_id": "tpl_f2"},
        ]
    )
    first = "<first@example.com>"
    second = "<second@example.com>"
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(),
            message_id=second,
            thread_references=[first, second],
            followup_step=1,
            next_followup_at=_at(minutes=-1),
            subject="Re: Original subject",
        )
    ]
    _wire(monkeypatch, state)

    claim = outreach.claim_due()[0]

    assert claim["in_reply_to"] == second
    sender_domain = state["senders"][0]["email"].rsplit("@", 1)[-1]
    assert claim["message_id"].endswith(f"@{sender_domain}>")
    parts = claim["references"].split(" ")
    assert parts[:2] == [first, second]
    assert all(part.startswith("<") and part.endswith(">") for part in parts)
    assert len(parts) == 3
    assert parts[2] == claim["message_id"]

    message = sender._message_from_settings(
        {
            "user": "sender@example.com",
            "from_email": "sender@example.com",
            "reply_to": "sender@example.com",
        },
        "lead@example.com",
        claim["subject"],
        "<p>Body</p>",
        "Body",
        "Sender",
        None,
        message_id=claim["message_id"],
        in_reply_to=claim["in_reply_to"],
        references=claim["references"],
    )
    assert message["Message-ID"] == claim["message_id"]
    assert message["In-Reply-To"] == second
    assert message["References"] == claim["references"]


def test_followup_count_is_capped(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.database, "is_configured", lambda: False)
    monkeypatch.setattr(app_module.config, "OUTREACH_FILE", tmp_path / "outreach.json")
    client = TestClient(app_module.app)

    steps = [
        {"delay_days": day, "template_id": "tpl_any"} for day in range(1, 7)
    ]
    response = client.post("/api/campaigns", json={"name": "Too many", "followups": steps})
    assert response.status_code == 422

    created = client.post("/api/campaigns", json={"name": "Sequence"})
    created.raise_for_status()
    campaign_id = created.json()["id"]

    response = client.put(f"/api/campaigns/{campaign_id}", json={"followups": steps})
    assert response.status_code == 422

    with pytest.raises(outreach.OutreachError) as error:
        outreach.create_campaign({"name": "Direct", "followups": steps})
    assert error.value.status_code == 422


def test_awaiting_followup_is_not_counted_as_fully_sent():
    state = _state()
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            id=f"rcp_{index}",
            email=f"lead{index}@example.com",
            followup_step=1,
        )
        for index in range(10)
    ]

    counts = outreach._campaign_counts(state, state["campaigns"][0])

    assert counts["sent"] == 10
    assert counts["fully_sent"] == 0
    assert counts["pending_followup"] == 10
    assert counts["awaiting_followup"] == 10


def test_followup_subject_does_not_double_re_prefix():
    assert outreach.followup_subject("Re: Quick question") == "Re: Quick question"
    assert outreach.followup_subject("Quick question") == "Re: Quick question"


def test_sequence_stop_reason_is_recorded_on_suppression(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(),
            message_id="<prior@example.com>",
            thread_references=["<prior@example.com>"],
            followup_step=0,
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
    ]
    _wire(monkeypatch, state)
    monkeypatch.setattr(outreach, "has_replied", lambda recipient: True)

    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert recipient["sequence_complete"] is True
    assert recipient["sequence_stop_reason"] == (
        "Follow-up sequence stopped: reply detected."
    )


def test_threaded_reply_from_alias_skips_claimed_followup(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    previous_message_id = "<prior@example.com>"
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(days=-2),
            message_id=previous_message_id,
            thread_references=[previous_message_id],
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
    ]
    _, captured = _wire(monkeypatch, state)

    def reply_during_account_load(account):
        reply_tracker._apply_messages(
            "snd_1",
            [_reply_message(previous_message_id, from_addr="lead-alias@example.net")],
        )
        return dict(account)

    monkeypatch.setattr(outreach, "decrypt_sender_account", reply_during_account_load)

    result = outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert captured == []
    assert result["results"][0]["status"] == "replied"
    assert recipient["status"] == "replied"
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None


def test_reply_during_send_cannot_reactivate_followups(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["recipients"] = [_recipient()]
    clock, captured = _wire(monkeypatch, state)

    def send_then_receive_reply(account, email, subject, html, body, **kwargs):
        captured.append({"email": email, "subject": subject})
        reply_tracker._apply_messages(
            "snd_1",
            [_reply_message(kwargs["message_id"])],
        )
        return True, "", "sent"

    monkeypatch.setattr(outreach, "send_account_email", send_then_receive_reply)

    outreach.process_queue(max_sends=1)

    recipient = state["recipients"][0]
    assert recipient["status"] == "replied"
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None
    assert state["pitched_emails"]["lead@example.com"]["status"] == "replied"

    clock["now"] += timedelta(days=4)
    outreach.process_queue(max_sends=1)
    assert len(captured) == 1


def test_failed_followup_is_not_requeued_as_a_fresh_pitch(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["recipients"] = [
        _recipient(
            status="sending",
            sent_at=_at(days=-3),
            message_id="<f1@example.com>",
            thread_references=["<p@example.com>", "<f1@example.com>"],
            followup_step=1,
            claimed_at=_at(),
            subject="Original subject",
        )
    ]
    _wire(monkeypatch, state)

    outreach.finish_send("cmp_1", "rcp_1", "failed", error="smtp down")
    recipient = state["recipients"][0]
    assert recipient["status"] == "sent"
    assert recipient["sequence_complete"] is True

    assert outreach.requeue("cmp_1")["requeued"] == 0


def test_claim_due_respects_max_claims(monkeypatch):
    state = _state()
    state["recipients"] = [_recipient(status="scheduled", scheduled_at=_at(minutes=-1))]
    _wire(monkeypatch, state)

    assert outreach.claim_due(max_claims=0) == []
    assert len(outreach.claim_due(max_claims=1)) == 1


def test_followup_keeps_original_sender(monkeypatch):
    state = _state(followups=[{"delay_days": 3, "template_id": "tpl_f1"}])
    state["senders"].append(
        {
            "id": "snd_2",
            "email": "other@example.com",
            "name": "Other",
            "provider": "smtp",
            "host": "smtp.example.com",
            "password": "x",
            "hourly_limit": 0,
            "daily_limit": 0,
        }
    )
    state["campaigns"][0]["sender_id"] = "snd_2"
    state["recipients"] = [
        _recipient(
            status="awaiting_followup",
            sent_at=_at(days=-4),
            message_id="<p@example.com>",
            thread_references=["<p@example.com>"],
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
    ]
    _wire(monkeypatch, state)

    claim = outreach.claim_due()[0]
    assert claim["sender"]["id"] == "snd_1"
    assert state["recipients"][0]["sender_id"] == "snd_1"


def test_campaign_cap_counts_followups_and_replied_sends(monkeypatch):
    state = _state(
        followups=[{"delay_days": 1, "template_id": "tpl_f1"}], daily_limit=3
    )
    state["recipients"] = [
        # Initial (3h ago) plus follow-up (1h ago): two sends, one sent_at.
        _recipient(
            id="rcp_a",
            email="a@example.com",
            status="awaiting_followup",
            sent_at=_at(hours=-1),
            send_stamps=[_at(hours=-3), _at(hours=-1)],
            followup_step=1,
            next_followup_at=_at(days=5),
            message_id="<a@example.com>",
        ),
        # Sent, then replied: no longer in SENT_STATUSES but the mail went out.
        _recipient(
            id="rcp_b",
            email="b@example.com",
            status="replied",
            sent_at=_at(hours=-2),
            sequence_complete=True,
        ),
        _recipient(id="rcp_c", email="c@example.com", status="scheduled",
                   scheduled_at=_at(minutes=-1)),
    ]
    _wire(monkeypatch, state)

    assert outreach.claim_due() == []

    state["campaigns"][0]["daily_limit"] = 4
    assert len(outreach.claim_due()) == 1


def test_followup_waits_for_random_gap_after_any_send(monkeypatch):
    state = _state(followups=[{"delay_days": 1, "template_id": "tpl_f1"}])
    state["recipients"] = [
        _recipient(
            id=f"rcp_{n}",
            email=f"lead{n}@example.com",
            status="awaiting_followup",
            sent_at=_at(days=-2),
            message_id=f"<p{n}@example.com>",
            thread_references=[f"<p{n}@example.com>"],
            next_followup_at=_at(minutes=-1),
            subject="Original subject",
        )
        for n in (1, 2)
    ]
    clock, captured = _wire(monkeypatch, state)

    outreach.process_queue(max_sends=1)
    assert len(captured) == 1
    gate = datetime.fromisoformat(state["campaigns"][0]["next_send_not_before"])
    assert gate == NOW + timedelta(minutes=1)

    outreach.process_queue(max_sends=1)
    assert len(captured) == 1

    clock["now"] = NOW + timedelta(minutes=2)
    outreach.process_queue(max_sends=1)
    assert len(captured) == 2
