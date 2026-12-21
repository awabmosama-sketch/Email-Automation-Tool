"""Cross-campaign deduplication of pitched email addresses.

Every test runs the real queue (``claim_due`` -> ``process_queue``) against an
in-memory outreach document with a fake SMTP transport, so the assertions cover
the same claim/send path production uses. The ledger lives in
``state["pitched_emails"]`` because ``DATABASE_URL`` is monkeypatched off.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
import threading
import uuid

import pytest

from backend import config, database, outreach, pitch_ledger, reply_tracker

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def _at(*, minutes=0, hours=0, days=0):
    return outreach._iso(NOW + timedelta(minutes=minutes, hours=hours, days=days))


def _template(template_id, name):
    return {
        "id": template_id,
        "name": name,
        "subject": "{{First Name}} — quick question",
        "body": "Hi {{First Name}}, worth a chat?",
        "brand_id": "",
        "prompt": "",
    }


def _campaign(campaign_id, name, *, followups=None):
    return {
        "id": campaign_id,
        "name": name,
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
        "auto_complete": False,
        "use_ai": False,
        "mapping": dict(outreach.DEFAULT_MAPPING),
    }


def _recipient(recipient_id, campaign_id, email, *, status="queued", **overrides):
    recipient = {
        "id": recipient_id,
        "campaign_id": campaign_id,
        "sender_id": "snd_1",
        "email": email,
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
        "created_at": _at(days=-1),
        "updated_at": _at(days=-1),
    }
    recipient.update(overrides)
    return recipient


def _state(campaigns, recipients):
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
                    # IMAP is opt-in; only the reply test needs it.
                    "imap_enabled": True,
                    "imap_host": "",
                    "imap_port": 0,
                    "imap_security": "",
                    "imap_username": "",
                }
            ],
            "templates": [
                _template("tpl_initial", "Initial"),
                _template("tpl_f1", "Follow one"),
            ],
            "campaigns": campaigns,
            "recipients": recipients,
            "events": [],
        }
    )
    # _normalise may apply config defaults to settings; the tests want headroom.
    state["settings"] = {"hourly_limit": 100, "daily_limit": 500}
    return state


def _wire(monkeypatch, state, *, messages=None):
    """Points the queue and IMAP tracker at an in-memory state and fake SMTP."""
    clock = {"now": NOW}
    sent = []
    monkeypatch.setattr(outreach, "_now", lambda: clock["now"])
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))
    monkeypatch.setattr(outreach, "load_state", lambda: state)
    monkeypatch.setattr(outreach, "_assert_queue_backend", lambda: None)
    monkeypatch.setattr(outreach, "decrypt_sender_account", lambda sender: dict(sender))
    monkeypatch.setattr(outreach.suppressions, "is_suppressed", lambda email: False)
    # Force the file-backed ledger: tests own state["pitched_emails"].
    monkeypatch.setattr(database, "is_configured", lambda: False)

    def fake_send(account, email, subject, html, body, **kwargs):
        sent.append({"email": email, "subject": subject})
        return True, "", "sent"

    monkeypatch.setattr(outreach, "send_account_email", fake_send)
    monkeypatch.setattr(
        reply_tracker,
        "fetch_messages",
        lambda sender, since_uid: list(messages or []),
    )
    return clock, sent


def _overlap_state(*, followups=None):
    return _state(
        [
            _campaign("cmp_a", "Campaign A", followups=followups),
            _campaign("cmp_b", "Campaign B"),
        ],
        [
            _recipient("rcp_a", "cmp_a", "lead@example.com"),
            _recipient("rcp_b", "cmp_b", "lead@example.com"),
        ],
    )


def test_two_campaigns_overlapping_email_sends_once(monkeypatch):
    state = _overlap_state()
    _, sent = _wire(monkeypatch, state)

    result = outreach.process_queue(max_sends=10)

    winner, loser = state["recipients"]
    assert result["processed"] == 1
    assert [item["email"] for item in sent] == ["lead@example.com"]
    assert winner["status"] == "sent"
    assert winner["campaign_id"] == "cmp_a"
    assert loser["status"] == "deduped"
    assert loser["deduped_by_campaign"] == "cmp_a"
    assert loser["deduped_by_campaign_name"] == "Campaign A"
    assert loser["deduped_at"] == _at()
    assert loser["sent_at"] == ""
    assert loser["sequence_complete"] is True

    ledger = state["pitched_emails"]
    assert list(ledger) == ["lead@example.com"]
    assert ledger["lead@example.com"]["campaign_id"] == "cmp_a"
    assert ledger["lead@example.com"]["status"] == "sent"
    assert ledger["lead@example.com"]["sent_at"] == _at()

    events = [event for event in state["events"] if event["type"] == "deduped"]
    assert len(events) == 1
    assert events[0]["message"] == (
        "Deduplicated: already pitched in Campaign A on 2026-01-05"
    )


def test_dedup_is_case_insensitive(monkeypatch):
    state = _state(
        [_campaign("cmp_a", "Campaign A"), _campaign("cmp_b", "Campaign B")],
        [
            _recipient("rcp_a", "cmp_a", "Email@X.com"),
            _recipient("rcp_b", "cmp_b", "email@x.com"),
        ],
    )
    _, sent = _wire(monkeypatch, state)

    outreach.process_queue(max_sends=10)

    assert len(sent) == 1
    assert state["recipients"][0]["status"] == "sent"
    assert state["recipients"][1]["status"] == "deduped"
    assert state["recipients"][1]["deduped_by_campaign"] == "cmp_a"
    assert list(state["pitched_emails"]) == ["email@x.com"]


def test_followups_of_winner_are_unaffected(monkeypatch):
    state = _overlap_state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    clock, sent = _wire(monkeypatch, state)

    outreach.process_queue(max_sends=10)

    winner, loser = state["recipients"]
    assert winner["status"] == "awaiting_followup"
    assert winner["followup_step"] == 0
    assert winner["next_followup_at"] == _at(days=2)
    assert loser["status"] == "deduped"
    assert loser["next_followup_at"] is None
    assert loser["sequence_complete"] is True
    assert len(sent) == 1

    # Three days later the winner's follow-up goes out; the loser has none.
    clock["now"] = NOW + timedelta(days=3)
    outreach.process_queue(max_sends=10)

    assert len(sent) == 2
    assert winner["followup_step"] == 1
    assert winner["status"] == "sent"
    assert winner["sequence_complete"] is True
    assert loser["status"] == "deduped"
    assert loser["followup_step"] == 0
    # The follow-up did not touch or duplicate the ledger entry.
    assert list(state["pitched_emails"]) == ["lead@example.com"]


def test_adding_already_pitched_email_to_new_campaign_marks_deduped(monkeypatch):
    state = _state(
        [_campaign("cmp_new", "New Campaign")],
        [_recipient("rcp_new", "cmp_new", "lead@example.com")],
    )
    state["pitched_emails"] = {
        "lead@example.com": {
            "email": "lead@example.com",
            "campaign_id": "cmp_old",
            "campaign_name": "Old Campaign",
            "recipient_id": "rcp_old",
            "sent_at": "2025-12-01T09:00:00+00:00",
            "status": "sent",
            "message_id": "<old@example.com>",
        }
    }
    _, sent = _wire(monkeypatch, state)

    result = outreach.process_queue(max_sends=10)

    recipient = state["recipients"][0]
    assert result["processed"] == 0
    assert sent == []
    assert recipient["status"] == "deduped"
    assert recipient["deduped_by_campaign"] == "cmp_old"
    assert recipient["deduped_by_campaign_name"] == "Old Campaign"
    events = [event for event in state["events"] if event["type"] == "deduped"]
    assert events[0]["message"] == (
        "Deduplicated: already pitched in Old Campaign on 2025-12-01"
    )


def _reply_message(recipient):
    return {
        "uid": 7,
        "message_id": "<reply-1@example.com>",
        "in_reply_to": recipient["message_id"],
        "references": recipient["message_id"],
        "from_addr": recipient["email"],
        "subject": "Re: intro",
        "received_at": _at(minutes=5),
        "body_snippet": "Happy to chat.",
        "is_auto_reply": False,
        "is_bounce": False,
        "bounce_failed_recipient": "",
        "bounce_reason": "",
    }


def test_ledger_updates_on_reply_and_bounce(monkeypatch):
    # Reply: the winner's entry flips to "replied".
    state = _overlap_state()
    _wire(monkeypatch, state)
    outreach.process_queue(max_sends=10)
    winner = state["recipients"][0]

    _wire(monkeypatch, state, messages=[_reply_message(winner)])
    reply_tracker.imap_poll_once()

    assert winner["status"] == "replied"
    assert state["pitched_emails"]["lead@example.com"]["status"] == "replied"

    # A brand-new campaign sees both the winner and its newer status.
    state["campaigns"].append(_campaign("cmp_c", "Campaign C"))
    state["recipients"].append(_recipient("rcp_c", "cmp_c", "lead@example.com"))
    outreach.process_queue(max_sends=10)

    late = state["recipients"][-1]
    assert late["status"] == "deduped"
    assert late["deduped_by_campaign"] == "cmp_a"
    assert late["deduped_by_campaign_name"] == "Campaign A"
    assert late["deduped_by_status"] == "replied"

    # Bounce: a fresh address flips to "bounced" and dedups later campaigns.
    bounce_state = _state(
        [_campaign("cmp_d", "Campaign D")],
        [_recipient("rcp_d", "cmp_d", "bounce@example.com")],
    )
    _wire(monkeypatch, bounce_state)
    outreach.process_queue(max_sends=10)
    assert bounce_state["recipients"][0]["status"] == "sent"

    ndr = {
        "uid": 8,
        "message_id": "<ndr-1@example.com>",
        "in_reply_to": "",
        "references": "",
        "from_addr": "postmaster@example.com",
        "subject": "Undelivered Mail Returned to Sender",
        "received_at": _at(minutes=5),
        "body_snippet": "",
        "is_auto_reply": False,
        "is_bounce": True,
        "bounce_failed_recipient": "bounce@example.com",
        "bounce_reason": "550 5.1.1 User unknown",
    }
    _wire(monkeypatch, bounce_state, messages=[ndr])
    reply_tracker.imap_poll_once()

    assert bounce_state["pitched_emails"]["bounce@example.com"]["status"] == "bounced"

    bounce_state["campaigns"].append(_campaign("cmp_e", "Campaign E"))
    bounce_state["recipients"].append(
        _recipient("rcp_e", "cmp_e", "bounce@example.com")
    )
    outreach.process_queue(max_sends=10)

    late_bounce = bounce_state["recipients"][-1]
    assert late_bounce["status"] == "deduped"
    assert late_bounce["deduped_by_campaign"] == "cmp_d"
    assert late_bounce["deduped_by_status"] == "bounced"


def test_same_campaign_duplicate_is_unaffected(monkeypatch):
    state = _state([_campaign("cmp_a", "Campaign A")], [])
    _, sent = _wire(monkeypatch, state)

    outreach.import_recipients(
        "cmp_a",
        [
            {"email": "Lead@Example.com", "first_name": "Ada"},
            {"email": "lead@example.com", "first_name": "Ada again"},
        ],
    )

    # The existing in-campaign dedup still applies before the ledger sees them.
    assert len(state["recipients"]) == 1

    outreach.process_queue(max_sends=10)

    assert len(sent) == 1
    assert state["recipients"][0]["status"] == "sent"
    assert state["recipients"][0].get("deduped_at") is None
    ledger = state["pitched_emails"]
    assert list(ledger) == ["lead@example.com"]
    assert ledger["lead@example.com"]["campaign_id"] == "cmp_a"
    assert pitch_ledger.find_pitch("LEAD@example.com", state=state) == (
        ledger["lead@example.com"]
    )


def test_different_senders_cannot_race_for_same_address_in_file_backend(
    monkeypatch, tmp_path
):
    state = _overlap_state()
    state["senders"].append(
        {
            "id": "snd_2",
            "email": "sender2@example.com",
            "name": "Sender two",
            "provider": "smtp",
            "host": "smtp2.example.com",
            "password": "app-password",
            "hourly_limit": 0,
            "daily_limit": 0,
        }
    )
    state["campaigns"][1]["sender_id"] = "snd_2"
    state["recipients"][1]["sender_id"] = "snd_2"
    monkeypatch.setattr(database, "is_configured", lambda: False)
    monkeypatch.setattr(
        outreach.config, "OUTREACH_FILE", tmp_path / "outreach.json"
    )
    monkeypatch.setattr(outreach, "_now", lambda: NOW)
    outreach._write_state(state)
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait()
        return outreach.claim_due()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))

    assert sum(len(claims) for claims in results) == 1
    persisted = outreach.load_state()
    assert persisted["recipients"][0]["status"] == "sending"
    assert persisted["recipients"][1]["status"] == "deduped"
    assert list(persisted["pitched_emails"]) == ["lead@example.com"]


def test_failed_reservation_can_be_released_but_sent_address_stays_owned(monkeypatch):
    state = _state([], [])
    monkeypatch.setattr(database, "is_configured", lambda: False)
    won, _ = pitch_ledger.reserve_pitch(
        "lead@example.com", "cmp_a", "Campaign A", "rcp_a", state=state
    )
    assert won is True

    pitch_ledger.release_pitch("lead@example.com", "cmp_a", state=state)
    assert pitch_ledger.find_pitch("lead@example.com", state=state) is None

    pitch_ledger.reserve_pitch(
        "lead@example.com", "cmp_a", "Campaign A", "rcp_a", state=state
    )
    pitch_ledger.record_pitch(
        "lead@example.com",
        "cmp_a",
        "Campaign A",
        "rcp_a",
        _at(),
        state=state,
    )
    pitch_ledger.release_pitch("lead@example.com", "cmp_a", state=state)
    assert pitch_ledger.find_pitch("lead@example.com", state=state)["campaign_id"] == "cmp_a"


def test_removing_unused_sender_keeps_global_address_ownership(monkeypatch):
    state = _state([], [])
    monkeypatch.setattr(database, "is_configured", lambda: False)
    pitch_ledger.reserve_pitch(
        "lead@example.com", "cmp_old", "Old campaign", "rcp_old", state=state
    )
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))

    outreach.delete_sender("snd_1")

    assert state["senders"] == []
    assert pitch_ledger.find_pitch("lead@example.com", state=state)["campaign_id"] == "cmp_old"


def _postgres_test_url() -> str:
    return (os.getenv("TEST_DATABASE_URL") or config.DATABASE_URL or "").strip()


def _postgres_reachable(dsn: str) -> bool:
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


@pytest.mark.integration
def test_cross_sender_exclusion_race_live_postgres(monkeypatch):
    """Two senders racing to claim the same address against live PostgreSQL.

    Verifies the atomic ``INSERT ... ON CONFLICT DO NOTHING`` gate in
    ``database.ledger_claim`` allows strictly one reservation to succeed.
    Skips cleanly when no live PostgreSQL server is reachable.
    """
    dsn = _postgres_test_url()
    if not _postgres_reachable(dsn):
        pytest.skip("No live PostgreSQL server reachable for concurrency integration test.")

    monkeypatch.setattr(config, "DATABASE_URL", dsn)
    database.close_pool()
    target_email = f"race-{uuid.uuid4().hex}@example.com"
    barrier = threading.Barrier(2)

    def race_claim(idx: int):
        sender_tag = f"snd_{idx}"
        campaign_id = f"cmp_{sender_tag}_{uuid.uuid4().hex[:6]}"
        recipient_id = f"rcp_{sender_tag}_{uuid.uuid4().hex[:6]}"
        barrier.wait()
        won, existing = pitch_ledger.reserve_pitch(
            target_email,
            campaign_id,
            f"Campaign {sender_tag}",
            recipient_id,
            message_id=f"<{uuid.uuid4().hex}@example.com>",
        )
        return sender_tag, campaign_id, won, existing

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(race_claim, (1, 2)))

        winners = [item for item in outcomes if item[2] is True]
        losers = [item for item in outcomes if item[2] is False]
        assert len(winners) == 1
        assert len(losers) == 1
        winner_campaign = winners[0][1]
        assert losers[0][3] is not None
        assert losers[0][3]["campaign_id"] == winner_campaign

        persisted = database.ledger_get(target_email)
        assert persisted is not None
        assert persisted["campaign_id"] == winner_campaign
    finally:
        try:
            with database._connect() as conn:
                conn.execute("DELETE FROM pitched_emails WHERE email = %s", (target_email,))
        finally:
            database.close_pool()
