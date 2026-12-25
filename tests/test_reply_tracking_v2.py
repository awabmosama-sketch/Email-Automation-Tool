"""Comprehensive tests for upgraded Feature 2 reply tracking (Parts A-E).

Covers:
  - Part A: Gmail users.watch lifecycle, Pub/Sub push & pull, users.history.list,
            expiry/renewal failure fallback, and webhook endpoint.
  - Part B: Persistent IMAP IDLE new-mail EXISTS handling, <=29-min reissue with
            NOOP keep-alive, reconnect + backoff, per-mailbox/folder isolation,
            and unsupported-IDLE fallback.
  - Part C: Always-on adaptive polling safety net (active Gmail 10-15 min,
            active IMAP ~3 min, down/failed fallback 1-5 min).
  - Part D: Persisted Message-ID store, thread-header-first matching (In-Reply-To
            & full References chain) for aliases/forwards, no sender fallback
            when thread headers are present, Thread-Index/conversationIndex
            gateway-stripped fallback with anomaly logging, and unthreaded
            sender-address fallback with anomaly logging.
  - Part E: Durable cancellation across simulated process restart (disk reload),
            cancelling all queued/scheduled/awaiting_followup rows for that
            recipient email.
"""

from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from fastapi.testclient import TestClient

from backend import (
    app as app_module,
    config,
    gmail_watcher,
    imap_idle_watcher,
    message_id_store,
    outreach,
    reply_processor,
    reply_tracker,
    sender as sender_module,
)

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


def _iso(**delta_kwargs) -> str:
    return outreach._iso(NOW + timedelta(**delta_kwargs))


def _base_state(sender_overrides=None, followups=None, recipients=None):
    sender = {
        "id": "snd_1",
        "email": "me@example.com",
        "name": "Me",
        "provider": "zoho",
        "host": "smtp.zoho.com",
        "username": "me@example.com",
        "password": "app-password",
        "imap_enabled": True,
        "imap_folders": ["INBOX"],
    }
    if sender_overrides:
        sender.update(sender_overrides)
    state = outreach._normalise(
        {
            "senders": [sender],
            "templates": [
                {
                    "id": "tpl_init",
                    "name": "Init",
                    "subject": "Quick idea",
                    "body": "Hello {{First Name}}",
                    "brand_id": "",
                    "prompt": "",
                },
                {
                    "id": "tpl_f1",
                    "name": "Follow 1",
                    "subject": "Re: Quick idea",
                    "body": "Following up",
                    "brand_id": "",
                    "prompt": "",
                },
            ],
            "campaigns": [
                {
                    "id": "cmp_1",
                    "name": "Campaign One",
                    "status": "running",
                    "sender_id": sender["id"],
                    "template_id": "tpl_init",
                    "timezone": "UTC",
                    "hourly_limit": 100,
                    "daily_limit": 500,
                    "work_start_hour": 0,
                    "work_end_hour": 24,
                    "delay_min_minutes": 1,
                    "delay_max_minutes": 1,
                    "followups": followups
                    if followups is not None
                    else [{"delay_days": 2, "template_id": "tpl_f1"}],
                    "followup_enabled": True,
                }
            ],
            "recipients": recipients if recipients is not None else [],
            "events": [],
        }
    )
    return state


def _recipient(**overrides):
    row = {
        "id": "rcp_1",
        "campaign_id": "cmp_1",
        "sender_id": "snd_1",
        "email": "lead@example.com",
        "first_name": "Ada",
        "status": "awaiting_followup",
        "scheduled_at": "",
        "sent_at": _iso(hours=-2),
        "attempts": 1,
        "error": "",
        "subject": "Quick idea",
        "message_id": "<sent-1@example.com>",
        "thread_references": ["<sent-1@example.com>"],
        "followup_step": 0,
        "next_followup_at": _iso(days=2),
        "sequence_complete": False,
        "created_at": _iso(days=-1),
        "updated_at": _iso(hours=-2),
    }
    row.update(overrides)
    return row


def _wire_memory(monkeypatch, state):
    clock = {"now": NOW}
    monkeypatch.setattr(outreach, "_now", lambda: clock["now"])
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))
    monkeypatch.setattr(outreach, "load_state", lambda: state)
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    monkeypatch.setattr(outreach, "_assert_queue_backend", lambda: None)
    monkeypatch.setattr(outreach, "decrypt_sender_account", lambda acc: dict(acc))
    monkeypatch.setattr(outreach.suppressions, "is_suppressed", lambda email: False)
    return clock


def _raw_rfc822(
    *,
    message_id: str,
    from_addr: str,
    to_addr: str = "me@example.com",
    subject: str = "Re: Quick idea",
    body: str = "Sounds great, let's chat.",
    in_reply_to: str = "",
    references: str = "",
    thread_index: str = "",
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = "Tue, 10 Mar 2026 11:55:00 +0000"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    if thread_index:
        msg["Thread-Index"] = thread_index
    msg.set_content(body)
    return msg.as_bytes()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


# ---------------------------------------------------------------------------
# Part A: Gmail API push (users.watch + Cloud Pub/Sub + history.list)
# ---------------------------------------------------------------------------


def test_gmail_watch_registers_persists_expiry_and_renews_before_7d(monkeypatch):
    state = _base_state(
        sender_overrides={
            "provider": "gmail",
            "host": "smtp.gmail.com",
            "email": "rep@gmail.com",
            "username": "rep@gmail.com",
            "oauth_token": "tok-123",
            "gmail_push_enabled": True,
            "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
        }
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)
    monkeypatch.setattr(config, "GMAIL_PUBSUB_TOPIC", "projects/demo/topics/gmail-replies")

    calls = []
    expiry_ms = int((NOW + timedelta(days=7)).timestamp() * 1000)

    def fake_post(url, *, headers=None, json_body=None, form_data=None):
        calls.append({"url": url, "headers": headers, "body": json_body})
        return 200, {"historyId": "1001", "expiration": str(expiry_ms)}

    monkeypatch.setattr(gmail_watcher, "_http_post", fake_post)

    # Initial startup renewal registers watch.
    res = gmail_watcher.renew_due_watches()
    assert res["snd_1"]["ok"] is True
    assert calls[0]["url"].endswith("/users/me/watch")
    assert calls[0]["body"] == {
        "topicName": "projects/demo/topics/gmail-replies",
        "labelIds": ["INBOX", "SPAM"],
    }
    sender = state["senders"][0]
    assert sender["gmail_watch_status"] == "active"
    assert sender["gmail_history_id"] == "1001"
    assert gmail_watcher.is_push_active(sender, NOW) is True
    assert gmail_watcher.watch_needs_renewal(sender, NOW) is False

    # Within 24h of expiry -> renewal required.
    near_expiry = NOW + timedelta(days=6, hours=12)
    assert gmail_watcher.watch_needs_renewal(sender, near_expiry) is True


def test_gmail_watch_failure_falls_back_to_polling(monkeypatch, caplog):
    state = _base_state(
        sender_overrides={
            "provider": "gmail",
            "host": "smtp.gmail.com",
            "email": "rep@gmail.com",
            "oauth_token": "tok-123",
            "gmail_push_enabled": True,
            "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
        }
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)

    def fail_post(url, **kwargs):
        return 403, {"error": {"message": "Pub/Sub permission denied"}}

    monkeypatch.setattr(gmail_watcher, "_http_post", fail_post)

    with caplog.at_level(logging.ERROR):
        result = gmail_watcher.start_watch(state["senders"][0])

    assert result["ok"] is False
    assert result["fallback_to_polling"] is True
    assert state["senders"][0]["gmail_watch_status"] == "failed"
    assert "Pub/Sub permission denied" in state["senders"][0]["gmail_last_error"]
    assert "falling back to polling" in caplog.text.lower()
    # Polling cadence automatically drops to fallback (1-5 min).
    interval = reply_tracker.poll_interval_for_sender(state["senders"][0], NOW)
    assert 60 <= interval <= 300


def test_gmail_pubsub_push_processes_alias_reply_and_cancels_followups(monkeypatch):
    recipient = _recipient()
    state = _base_state(
        sender_overrides={
            "provider": "gmail",
            "host": "smtp.gmail.com",
            "email": "rep@gmail.com",
            "oauth_token": "tok-123",
            "gmail_push_enabled": True,
            "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
            "gmail_watch_status": "active",
            "gmail_watch_expiration": _iso(days=6),
            "gmail_history_id": "1001",
        },
        recipients=[recipient],
    )
    message_id_store.record_sent_message(
        state,
        message_id="<sent-1@example.com>",
        recipient_id="rcp_1",
        campaign_id="cmp_1",
        sender_id="snd_1",
        email="lead@example.com",
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)

    raw_reply = _raw_rfc822(
        message_id="<gmail-reply-1@alias.org>",
        from_addr="colleague@alias.org",
        in_reply_to="<sent-1@example.com>",
        references="<sent-1@example.com>",
    )

    def fake_get(url, *, headers=None, params=None):
        if url.endswith("/users/me/history"):
            assert params["startHistoryId"] == "1001"
            return 200, {
                "historyId": "1005",
                "history": [
                    {"messagesAdded": [{"message": {"id": "gm_42"}}]}
                ],
            }
        if url.endswith("/users/me/messages/gm_42"):
            assert params["format"] == "raw"
            return 200, {"id": "gm_42", "raw": _b64url(raw_reply)}
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(gmail_watcher, "_http_get", fake_get)

    pubsub_data = _b64url(
        json.dumps({"emailAddress": "rep@gmail.com", "historyId": "1005"}).encode("utf-8")
    )
    outcome = gmail_watcher.handle_pubsub_notification(
        {"message": {"data": pubsub_data, "messageId": "ps_1"}}
    )

    assert outcome["ok"] is True
    assert outcome["replied"] == 1
    assert state["senders"][0]["gmail_history_id"] == "1005"
    assert recipient["status"] == "replied"
    assert recipient["reply_match_method"] == "in_reply_to"
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None


def test_gmail_history_404_marks_watch_inactive_for_polling(monkeypatch):
    state = _base_state(
        sender_overrides={
            "provider": "gmail",
            "host": "smtp.gmail.com",
            "email": "rep@gmail.com",
            "oauth_token": "tok-123",
            "gmail_push_enabled": True,
            "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
            "gmail_watch_status": "active",
            "gmail_watch_expiration": _iso(days=5),
            "gmail_history_id": "999",
        }
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)
    monkeypatch.setattr(gmail_watcher, "_http_get", lambda *a, **kw: (404, {}))

    res = gmail_watcher.sync_history(state["senders"][0], incoming_history_id="1200")
    assert res["history_expired"] is True
    assert state["senders"][0]["gmail_watch_status"] == "failed"
    assert state["senders"][0]["gmail_history_id"] == "1200"


def test_gmail_pubsub_webhook_endpoint_auth_and_dispatch(monkeypatch):
    monkeypatch.setattr(config, "auth_enabled", lambda: True)
    monkeypatch.setattr(config, "GMAIL_WEBHOOK_SECRET", "top-secret-token")
    monkeypatch.setattr(config, "QUEUE_TICK_SECRET", "top-secret-token")
    seen = []
    monkeypatch.setattr(
        gmail_watcher,
        "handle_pubsub_notification",
        lambda payload: (seen.append(payload) or {"ok": True, "processed": 1}),
    )

    client = TestClient(app_module.app)
    missing = client.post("/api/replies/gmail-push", json={"message": {"data": ""}})
    assert missing.status_code == 401

    wrong_query = client.post(
        "/api/replies/gmail-push?token=wrong-token",
        json={"message": {"data": "abc"}},
    )
    assert wrong_query.status_code == 401

    wrong_header = client.post(
        "/api/replies/gmail-push",
        headers={"X-Gmail-Webhook-Secret": "wrong-token"},
        json={"message": {"data": "abc"}},
    )
    assert wrong_header.status_code == 401

    allowed = client.post(
        "/api/replies/gmail-push?token=top-secret-token",
        json={"message": {"data": "abc"}},
    )
    assert allowed.status_code == 200
    assert allowed.json()["processed"] == 1
    assert len(seen) == 1


def test_gmail_pubsub_webhook_fails_closed_even_when_auth_disabled(monkeypatch):
    monkeypatch.setattr(config, "auth_enabled", lambda: False)
    monkeypatch.setattr(config, "GMAIL_WEBHOOK_SECRET", "")
    monkeypatch.setattr(config, "QUEUE_TICK_SECRET", "")

    client = TestClient(app_module.app)
    response = client.post(
        "/api/replies/gmail-push?token=anything",
        json={"message": {"data": "abc"}},
    )
    assert response.status_code == 401


def test_public_sender_never_exposes_oauth_or_push_secrets():
    raw_sender = {
        "id": "snd_sec",
        "email": "rep@gmail.com",
        "provider": "gmail",
        "password": "enc-smtp-password",
        "oauth_token": "enc-oauth-access-token",
        "gmail_refresh_token": "enc-refresh-token",
        "gmail_client_secret": "enc-client-secret",
        "gmail_client_id": "12345.apps.googleusercontent.com",
        "gmail_push_enabled": True,
        "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
        "gmail_watch_status": "active",
    }
    view = outreach.public_sender(raw_sender)
    for secret_key in (
        "password",
        "oauth_token",
        "gmail_refresh_token",
        "gmail_client_secret",
    ):
        assert secret_key not in view
    assert view["has_password"] is True
    assert view["has_oauth_token"] is True
    assert view["gmail_push_enabled"] is True
    assert view["gmail_watch_status"] == "active"


def test_gmail_pubsub_pull_acks_processed_messages(monkeypatch):
    state = _base_state(
        sender_overrides={
            "provider": "gmail",
            "host": "smtp.gmail.com",
            "email": "rep@gmail.com",
            "oauth_token": "tok-123",
            "gmail_push_enabled": True,
            "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
        }
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)

    acked = []

    def fake_post(url, *, headers=None, json_body=None, form_data=None):
        if url.endswith(":pull"):
            return 200, {
                "receivedMessages": [
                    {
                        "ackId": "ack-1",
                        "message": {
                            "data": _b64url(
                                json.dumps(
                                    {"emailAddress": "rep@gmail.com", "historyId": "2000"}
                                ).encode("utf-8")
                            )
                        },
                    }
                ]
            }
        if url.endswith(":acknowledge"):
            acked.extend(json_body["ackIds"])
            return 200, {}
        raise AssertionError(f"Unexpected POST {url}")

    monkeypatch.setattr(gmail_watcher, "_http_post", fake_post)
    monkeypatch.setattr(
        gmail_watcher,
        "handle_pubsub_notification",
        lambda payload: {"ok": True, "processed": 1},
    )

    res = gmail_watcher.pull_pubsub_messages("projects/demo/subscriptions/sub-1")
    assert res == {"ok": True, "received": 1, "acked": 1, "processed": 1}
    assert acked == ["ack-1"]


# ---------------------------------------------------------------------------
# Part B: Persistent IMAP IDLE watcher
# ---------------------------------------------------------------------------


class _FakeIdleImapClient:
    """Minimal scriptable IMAP client double for testing IDLE sessions."""

    def __init__(self, lines: list[bytes], capabilities=(b"IMAP4REV1", b"IDLE")):
        self.capabilities = capabilities
        self._lines = list(lines)
        self.sent: list[bytes] = []
        self.selected: list[str] = []
        self.noops = 0
        self.closed = False
        self._tag_seq = 0

    def _new_tag(self) -> bytes:
        self._tag_seq += 1
        return f"A{self._tag_seq:03d}".encode("ascii")

    def select(self, folder, readonly=True):
        self.selected.append(folder)
        return "OK", [b"1"]

    def send(self, data: bytes):
        self.sent.append(data)

    def readline(self) -> bytes:
        if self._lines:
            return self._lines.pop(0)
        return b""

    def noop(self):
        self.noops += 1
        return "OK", [b""]

    def close(self):
        self.closed = True

    def logout(self):
        pass


def test_imap_idle_handles_exists_push_and_processes_reply(monkeypatch):
    recipient = _recipient()
    state = _base_state(recipients=[recipient])
    _wire_memory(monkeypatch, state)

    monkeypatch.setattr(
        reply_tracker,
        "fetch_messages",
        lambda sender, since_uid: [
            {
                "uid": 77,
                "message_id": "<idle-reply@alias.com>",
                "in_reply_to": "<sent-1@example.com>",
                "references": "",
                "from_addr": "boss-alias@alias.com",
                "subject": "Re: Quick idea",
                "received_at": _iso(minutes=-1),
                "body_snippet": "Yes, send details.",
                "is_auto_reply": False,
                "is_bounce": False,
                "bounce_failed_recipient": "",
                "bounce_reason": "",
            }
        ],
    )

    # First IDLE receives EXISTS, DONE finishes, then second IDLE sees EOF -> exits.
    client = _FakeIdleImapClient(
        [
            b"+ idling\r\n",
            b"* 2 EXISTS\r\n",
            b"A001 OK IDLE terminated\r\n",
            b"+ idling\r\n",
            b"",  # EOF ends session cleanly
        ]
    )
    statuses = []
    worker = imap_idle_watcher.ImapIdleWorker(
        "snd_1",
        "INBOX",
        sender_loader=lambda sid: state["senders"][0],
        on_new_mail=lambda sid, folder: reply_tracker.poll_sender_by_id(sid, folder=folder),
        status_callback=lambda sid, folder, active, err: statuses.append((active, err)),
    )

    outcome = worker.run_session(client)
    assert outcome == "eof"
    assert client.selected == ["INBOX"]
    assert worker.exists_events == 1
    assert worker.idle_reissues == 2
    assert b"A001 IDLE\r\n" in client.sent
    assert b"DONE\r\n" in client.sent
    assert statuses[0] == (True, None)
    assert recipient["status"] == "replied"
    assert recipient["sequence_complete"] is True
    assert recipient["next_followup_at"] is None


def test_imap_idle_reissue_capped_at_29_minutes_and_noop_keepalive(monkeypatch):
    client = _FakeIdleImapClient(
        [
            b"+ idling\r\n",
            b"A001 OK IDLE terminated\r\n",
            b"+ idling\r\n",
            b"",
        ]
    )
    # Force immediate timeout on first wait, then eof on second wait.
    wait_calls = iter(["timeout", "eof"])
    monkeypatch.setattr(
        imap_idle_watcher, "_wait_for_exists", lambda *args, **kwargs: next(wait_calls)
    )
    worker = imap_idle_watcher.ImapIdleWorker(
        "snd_1",
        "INBOX",
        sender_loader=lambda sid: None,
        on_new_mail=lambda sid, folder: None,
        refresh_seconds=9999,  # exceeds 29 min; must be clamped
    )
    assert worker.refresh_seconds <= 29 * 60

    outcome = worker.run_session(client)
    assert outcome == "eof"
    assert client.noops == 1
    assert worker.idle_reissues == 2
    assert b"DONE\r\n" in client.sent


def test_imap_idle_unsupported_server_falls_back(monkeypatch):
    client = _FakeIdleImapClient([], capabilities=(b"IMAP4REV1",))
    statuses = []
    worker = imap_idle_watcher.ImapIdleWorker(
        "snd_1",
        "INBOX",
        sender_loader=lambda sid: None,
        on_new_mail=lambda sid, folder: None,
        status_callback=lambda sid, folder, active, err: statuses.append((active, err)),
    )
    outcome = worker.run_session(client)
    assert outcome == "unsupported"
    assert worker.active is False
    assert statuses[-1][0] is False


def test_imap_idle_manager_skips_gmail_and_creates_one_worker_per_folder(monkeypatch):
    monkeypatch.setattr(config, "IMAP_IDLE_ENABLED", True)
    started = []

    class DummyWorker:
        def __init__(self, sender_id, folder, **kwargs):
            self.sender_id = sender_id
            self.folder = folder
            self._alive = False

        def start(self):
            self._alive = True
            started.append((self.sender_id, self.folder))

        def stop(self):
            self._alive = False

        def is_alive(self):
            return self._alive

    monkeypatch.setattr(imap_idle_watcher, "ImapIdleWorker", DummyWorker)
    mgr = imap_idle_watcher.ImapIdleManager(
        on_new_mail=lambda s, f: None,
        sender_loader=lambda s: None,
    )
    mgr.reconcile(
        [
            {"id": "snd_zoho", "provider": "zoho", "imap_enabled": True, "imap_folders": ["INBOX", "Replies"]},
            {"id": "snd_gmail", "provider": "gmail", "imap_enabled": True},
        ]
    )
    assert sorted(started) == [("snd_zoho", "INBOX"), ("snd_zoho", "Replies")]
    mgr.stop_all()


# ---------------------------------------------------------------------------
# Part C: Adaptive polling safety net
# ---------------------------------------------------------------------------


def test_adaptive_polling_intervals_and_due_checks(monkeypatch):
    gmail_active = {
        "id": "snd_g",
        "provider": "gmail",
        "imap_enabled": True,
        "oauth_token": "tok",
        "gmail_push_enabled": True,
        "gmail_pubsub_topic": "projects/p/topics/t",
        "gmail_watch_status": "active",
        "gmail_watch_expiration": _iso(days=5),
        "last_imap_checked_at": _iso(minutes=-5),
    }
    gmail_failed = {
        **gmail_active,
        "id": "snd_gf",
        "gmail_watch_status": "failed",
        "last_imap_checked_at": _iso(minutes=-3),
    }
    zoho_idle = {
        "id": "snd_z",
        "provider": "zoho",
        "imap_enabled": True,
        "last_imap_checked_at": _iso(minutes=-2),
    }
    zoho_down = {
        "id": "snd_zd",
        "provider": "zoho",
        "imap_enabled": True,
        "last_imap_checked_at": _iso(minutes=-3),
    }
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)
    monkeypatch.setattr(
        reply_tracker, "is_idle_active", lambda sid: sid == "snd_z"
    )

    assert 600 <= reply_tracker.poll_interval_for_sender(gmail_active, NOW) <= 900
    assert reply_tracker.should_poll_sender(gmail_active, NOW) is False

    assert 60 <= reply_tracker.poll_interval_for_sender(gmail_failed, NOW) <= 300
    assert reply_tracker.should_poll_sender(gmail_failed, NOW) is True

    assert reply_tracker.poll_interval_for_sender(zoho_idle, NOW) == 180
    assert reply_tracker.should_poll_sender(zoho_idle, NOW) is False

    assert 60 <= reply_tracker.poll_interval_for_sender(zoho_down, NOW) <= 300
    assert reply_tracker.should_poll_sender(zoho_down, NOW) is True


def test_polling_fallback_uses_same_processor_when_push_is_down(monkeypatch):
    recipient = _recipient()
    state = _base_state(
        sender_overrides={
            "id": "snd_1",
            "provider": "zoho",
            "imap_enabled": True,
            "last_imap_checked_at": _iso(minutes=-10),
        },
        recipients=[recipient],
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(reply_tracker, "is_idle_active", lambda sid: False)
    monkeypatch.setattr(
        reply_tracker,
        "fetch_messages",
        lambda sender, since_uid: [
            {
                "uid": 51,
                "message_id": "<poll-reply@example.net>",
                "in_reply_to": "<sent-1@example.com>",
                "references": "",
                "from_addr": "other@example.net",
                "subject": "Re: Quick idea",
                "received_at": _iso(minutes=-2),
                "body_snippet": "Count me in.",
                "is_auto_reply": False,
                "is_bounce": False,
                "bounce_failed_recipient": "",
                "bounce_reason": "",
            }
        ],
    )

    result = reply_tracker.poll_due_senders()
    assert result["processed"] == 1
    assert recipient["status"] == "replied"
    assert recipient["reply_match_method"] == "in_reply_to"
    assert recipient["sequence_complete"] is True


# ---------------------------------------------------------------------------
# Part D: Thread-headers-first matching, alias, Thread-Index, unthreaded fallback
# ---------------------------------------------------------------------------


def test_alias_reply_matched_via_references_even_with_unknown_in_reply_to(monkeypatch):
    recipient = _recipient(message_id="<followup-2@example.com>", thread_references=[])
    state = _base_state(recipients=[recipient])
    # Only the original sent Message-ID is in the persisted store.
    message_id_store.record_sent_message(
        state,
        message_id="<initial-1@example.com>",
        recipient_id="rcp_1",
        campaign_id="cmp_1",
        sender_id="snd_1",
        email="lead@example.com",
    )
    _wire_memory(monkeypatch, state)

    res = reply_processor.apply_messages(
        "snd_1",
        [
            {
                "uid": 10,
                "message_id": "<colleague-reply@partner.io>",
                "in_reply_to": "<intermediate-unknown@relay.io>",
                "references": "<initial-1@example.com> <intermediate-unknown@relay.io>",
                "from_addr": "colleague@partner.io",
                "subject": "Fwd: Quick idea",
                "received_at": _iso(minutes=-1),
                "body_snippet": "Replying on Ada's behalf.",
                "is_auto_reply": False,
                "is_bounce": False,
            }
        ],
    )
    assert res["replied"] == 1
    assert recipient["status"] == "replied"
    assert recipient["reply_match_method"] == "references"


def test_thread_headers_present_but_unmatched_do_not_sender_fallback(monkeypatch):
    recipient = _recipient()
    state = _base_state(recipients=[recipient])
    _wire_memory(monkeypatch, state)

    res = reply_processor.apply_messages(
        "snd_1",
        [
            {
                "uid": 11,
                "message_id": "<unrelated-thread-reply@example.com>",
                "in_reply_to": "<some-completely-other-email@example.com>",
                "references": "<some-completely-other-email@example.com>",
                "from_addr": "lead@example.com",  # matches email, but DIFFERENT thread!
                "subject": "Re: Unrelated topic",
                "received_at": _iso(minutes=-1),
                "body_snippet": "Different conversation.",
                "is_auto_reply": False,
                "is_bounce": False,
            }
        ],
    )
    assert res["unrelated"] == 1
    assert recipient["status"] == "awaiting_followup"
    assert recipient["sequence_complete"] is False


def test_gateway_stripped_headers_match_thread_index_and_log_anomaly(monkeypatch, caplog):
    base_idx = message_id_store.generate_thread_index()
    # Outlook/Exchange replies append 5-byte child block while keeping first 22 bytes.
    child_bytes = base64.b64decode(base_idx) + b"\x01\x02\x03\x04\x05"
    child_idx = base64.b64encode(child_bytes).decode("ascii")

    recipient = _recipient(
        thread_index=base_idx,
        thread_index_prefix=message_id_store.thread_index_guid_prefix(base_idx),
    )
    state = _base_state(recipients=[recipient])
    message_id_store.record_sent_message(
        state,
        message_id="<sent-1@example.com>",
        recipient_id="rcp_1",
        thread_index=base_idx,
    )
    _wire_memory(monkeypatch, state)

    with caplog.at_level(logging.WARNING):
        res = reply_processor.apply_messages(
            "snd_1",
            [
                {
                    "uid": 12,
                    "message_id": "<gw-stripped@corp.com>",
                    "in_reply_to": "",
                    "references": "",
                    "thread_index": child_idx,
                    "from_addr": "delegate@corp.com",
                    "subject": "Quick idea",
                    "received_at": _iso(minutes=-1),
                    "body_snippet": "Gateway stripped In-Reply-To.",
                    "is_auto_reply": False,
                    "is_bounce": False,
                }
            ],
        )
    assert res["replied"] == 1
    assert recipient["status"] == "replied"
    assert recipient["reply_match_method"] == "conversation_index"
    assert "anomaly" in caplog.text.lower()


def test_unthreaded_sender_fallback_matches_and_logs_anomaly(monkeypatch, caplog):
    recipient = _recipient()
    state = _base_state(recipients=[recipient])
    _wire_memory(monkeypatch, state)

    with caplog.at_level(logging.WARNING):
        res = reply_processor.apply_messages(
            "snd_1",
            [
                {
                    "uid": 13,
                    "message_id": "<unthreaded@example.com>",
                    "in_reply_to": "",
                    "references": "",
                    "from_addr": "lead@example.com",
                    "subject": "Re: Quick idea",
                    "received_at": _iso(minutes=-1),
                    "body_snippet": "Lost headers.",
                    "is_auto_reply": False,
                    "is_bounce": False,
                }
            ],
        )
    assert res["replied"] == 1
    assert recipient["status"] == "replied"
    assert recipient["reply_match_method"] == "sender_fallback"
    assert "unthreaded" in caplog.text.lower()


def test_outgoing_message_includes_thread_index_header():
    tidx = message_id_store.generate_thread_index()
    msg = sender_module._message_from_settings(
        {
            "user": "me@example.com",
            "from_email": "me@example.com",
            "reply_to": "me@example.com",
        },
        "lead@example.com",
        "Quick idea",
        "<p>Hi</p>",
        "Hi",
        "Me",
        None,
        message_id="<m1@example.com>",
        thread_index=tidx,
    )
    assert msg["Thread-Index"] == tidx


# ---------------------------------------------------------------------------
# Part E: Durable cancellation across simulated process restart
# ---------------------------------------------------------------------------


def test_durable_cancellation_persists_across_restart(monkeypatch, tmp_path):
    store_path = tmp_path / "outreach.json"
    monkeypatch.setattr(config, "OUTREACH_FILE", store_path)
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    monkeypatch.setattr(outreach, "_assert_queue_backend", lambda: None)
    monkeypatch.setattr(outreach, "decrypt_sender_account", lambda acc: dict(acc))
    monkeypatch.setattr(outreach.suppressions, "is_suppressed", lambda email: False)

    clock = {"now": NOW}
    monkeypatch.setattr(outreach, "_now", lambda: clock["now"])

    initial_state = _base_state(
        recipients=[
            _recipient(
                id="rcp_primary",
                status="queued",
                sent_at="",
                message_id="",
                thread_references=[],
                next_followup_at=None,
            ),
            # Secondary pending email to the same recipient in another campaign
            _recipient(
                id="rcp_other_campaign",
                campaign_id="cmp_2",
                status="scheduled",
                scheduled_at=_iso(hours=1),
                sent_at="",
                message_id="",
                thread_references=[],
                next_followup_at=None,
            ),
        ]
    )
    outreach._write_state(initial_state)

    sent_messages = []

    def fake_send(account, email, subject, html, body, **kwargs):
        sent_messages.append(
            {
                "email": email,
                "message_id": kwargs.get("message_id"),
                "thread_index": kwargs.get("thread_index"),
            }
        )
        return True, "", "sent"

    monkeypatch.setattr(outreach, "send_account_email", fake_send)

    # 1. Initial email is sent and its Message-ID + Thread-Index are durably persisted.
    outreach.process_queue(max_sends=1)
    assert len(sent_messages) == 1
    sent_mid = sent_messages[0]["message_id"]
    sent_tidx = sent_messages[0]["thread_index"]
    assert sent_mid
    assert sent_tidx

    disk_after_send = json.loads(store_path.read_text(encoding="utf-8"))
    assert sent_mid in disk_after_send["sent_message_ids"]

    # 2. Simulate reply arriving from an alias, persisted to disk.
    reply_processor.apply_messages(
        "snd_1",
        [
            {
                "uid": 90,
                "message_id": "<alias-reply@other.org>",
                "in_reply_to": sent_mid,
                "references": sent_mid,
                "from_addr": "ada-personal@other.org",
                "subject": "Re: Quick idea",
                "received_at": _iso(minutes=10),
                "body_snippet": "Let's meet Thursday.",
                "is_auto_reply": False,
                "is_bounce": False,
            }
        ],
    )

    # 3. Simulate restart: reload state fresh from disk and advance clock past follow-up due time.
    reloaded = outreach.load_state()
    primary = outreach._find(reloaded["recipients"], "rcp_primary")
    secondary = outreach._find(reloaded["recipients"], "rcp_other_campaign")
    assert primary["status"] == "replied"
    assert primary["sequence_complete"] is True
    assert primary["next_followup_at"] is None
    assert secondary["status"] == "replied"
    assert secondary["sequence_complete"] is True
    assert secondary["scheduled_at"] == ""

    clock["now"] = NOW + timedelta(days=5)
    outreach.process_queue(max_sends=5)
    assert len(sent_messages) == 1  # No follow-up or secondary email ever sent!


_GMAIL_SENDER = {
    "provider": "gmail",
    "host": "smtp.gmail.com",
    "email": "rep@gmail.com",
    "username": "rep@gmail.com",
    "oauth_token": "tok-123",
    "gmail_push_enabled": True,
    "gmail_pubsub_topic": "projects/demo/topics/gmail-replies",
}


def test_gmail_default_watch_labels_include_spam():
    assert config.GMAIL_WATCH_LABELS == ["INBOX", "SPAM"]


def test_gmail_watch_with_old_labels_is_reregistered_once_on_startup(monkeypatch):
    state = _base_state(
        sender_overrides={
            **_GMAIL_SENDER,
            "gmail_watch_status": "active",
            "gmail_watch_expiration": _iso(days=6),
            "gmail_watch_active_labels": ["INBOX"],
            "gmail_history_id": "1001",
        }
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)
    calls = []
    expiry_ms = int((NOW + timedelta(days=7)).timestamp() * 1000)

    def fake_post(url, *, headers=None, json_body=None, form_data=None):
        calls.append(json_body)
        return 200, {"historyId": "2000", "expiration": str(expiry_ms)}

    monkeypatch.setattr(gmail_watcher, "_http_post", fake_post)

    first = gmail_watcher.renew_due_watches()
    second = gmail_watcher.renew_due_watches()

    assert first["snd_1"]["ok"] is True and "skipped" not in first["snd_1"]
    assert calls[0]["labelIds"] == ["INBOX", "SPAM"]
    assert state["senders"][0]["gmail_watch_active_labels"] == ["INBOX", "SPAM"]
    assert second["snd_1"].get("skipped") is True
    assert len(calls) == 1


def _history_sync(monkeypatch, added, recipient):
    state = _base_state(
        sender_overrides={
            **_GMAIL_SENDER,
            "gmail_watch_status": "active",
            "gmail_watch_expiration": _iso(days=6),
            "gmail_watch_active_labels": ["INBOX", "SPAM"],
            "gmail_history_id": "1001",
        },
        recipients=[recipient],
    )
    message_id_store.record_sent_message(
        state,
        message_id="<sent-1@example.com>",
        recipient_id="rcp_1",
        campaign_id="cmp_1",
        sender_id="snd_1",
        email="lead@example.com",
    )
    _wire_memory(monkeypatch, state)
    raw = _raw_rfc822(
        message_id="<spam-reply@example.com>",
        from_addr="lead@example.com",
        in_reply_to="<sent-1@example.com>",
        references="<sent-1@example.com>",
    )
    fetched = []

    def fake_get(url, *, headers=None, params=None):
        if url.endswith("/users/me/history"):
            assert "labelId" not in params
            return 200, {"historyId": "1005", "history": [{"messagesAdded": added}]}
        fetched.append(url.rsplit("/", 1)[-1])
        return 200, {"id": "x", "raw": _b64url(raw)}

    monkeypatch.setattr(gmail_watcher, "_http_get", fake_get)
    result = gmail_watcher.sync_history(state["senders"][0], incoming_history_id="1005")
    return result, fetched


def test_gmail_history_sync_keeps_inbox_and_spam_and_drops_sent(monkeypatch):
    recipient = _recipient()
    added = [
        {"message": {"id": "m_sent", "labelIds": ["SENT"]}},
        {"message": {"id": "m_inbox", "labelIds": ["INBOX", "UNREAD"]}},
        {"message": {"id": "m_spam", "labelIds": ["SPAM"]}},
    ]
    _, fetched = _history_sync(monkeypatch, added, recipient)
    assert fetched == ["m_inbox", "m_spam"]


def test_gmail_reply_filed_as_spam_marks_recipient_replied(monkeypatch):
    recipient = _recipient()
    added = [{"message": {"id": "m_spam", "labelIds": ["SPAM"]}}]
    result, _ = _history_sync(monkeypatch, added, recipient)
    assert result["replied"] == 1
    assert recipient["status"] == "replied"
    assert recipient["sequence_complete"] is True
