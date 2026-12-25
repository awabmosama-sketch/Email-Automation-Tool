import imaplib
import types

import pytest

from backend import config, gmail_watcher, imap_idle_watcher, message_id_store, reply_tracker
from backend.imap_idle_watcher import ImapIdleManager

REAL_IMAP_FETCH = reply_tracker._imap_fetch  # tests/conftest.py stubs it per test

from tests.test_reply_tracking import _message, _state, _wire
from tests.test_reply_tracking_v2 import _base_state, _wire_memory


def test_hex_conversation_index_is_not_decoded_as_base64():
    value = "ab" * 22
    assert message_id_store.thread_index_guid_prefix(value) == value
    assert message_id_store.thread_index_guid_prefix(value.upper()) == value


def test_generated_thread_index_round_trips():
    idx = message_id_store.generate_thread_index()
    prefix = message_id_store.thread_index_guid_prefix(idx)
    assert len(prefix) == 44


def test_fetch_socket_error_is_a_connection_error(monkeypatch):
    class FakeClient:
        def login(self, *a):
            return "OK", []

        def select(self, *a, **kw):
            return "OK", []

        def response(self, name):
            return name, [None]

        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"5"]
            raise TimeoutError("read timed out")

        def close(self):
            pass

        def logout(self):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **kw: FakeClient())
    sender = {
        "imap_host": "imap.example.com",
        "imap_security": "ssl",
        "imap_username": "u@example.com",
        "password": "pw",
    }
    with pytest.raises(reply_tracker.ImapConnectionError):
        REAL_IMAP_FETCH(sender, None)


def test_busy_sender_is_skipped_without_counting_an_error(monkeypatch):
    state = _state()
    _wire(monkeypatch, state, messages=[_message()])
    lock = reply_tracker._lock_for("snd_1")
    assert lock.acquire(blocking=False)
    try:
        report = reply_tracker.check_replies()
    finally:
        lock.release()
    assert report["senders_skipped"] == 1
    assert report["errors"] == 0
    assert report["ok"] is True


def test_removed_idle_folder_does_not_keep_sender_inactive():
    sender = {"id": "snd_1", "imap_enabled": True, "provider": "zoho"}
    manager = ImapIdleManager(on_new_mail=lambda *a: None, sender_loader=lambda sid: None)

    class Stub:
        def __init__(self, sender_id, folder, **kw):
            self.sender_id, self.folder = sender_id, folder
            self._cb = kw["status_callback"]

        def is_alive(self):
            return True

        def start(self):
            self._cb(self.sender_id, self.folder, True, None)

        def stop(self):
            self._cb(self.sender_id, self.folder, False, None)

    original = imap_idle_watcher.ImapIdleWorker
    imap_idle_watcher.ImapIdleWorker = Stub
    old_enabled = config.IMAP_IDLE_ENABLED
    config.IMAP_IDLE_ENABLED = True
    try:
        manager.reconcile([{**sender, "imap_folders": ["INBOX", "Archive"]}])
        assert manager.is_active("snd_1")
        manager.reconcile([{**sender, "imap_folders": ["INBOX"]}])
        assert manager.is_active("snd_1")
        assert list(manager.snapshot()) == ["snd_1:INBOX"]
    finally:
        imap_idle_watcher.ImapIdleWorker = original
        config.IMAP_IDLE_ENABLED = old_enabled


def test_send_done_raises_when_server_never_acknowledges(monkeypatch):
    class Client:
        def send(self, data):
            pass

        def readline(self):
            return b"* 1 EXISTS\r\n"

    # Patch the module-local name, not time.monotonic itself: the real function is
    # shared with every thread, so a global patch makes this test timing-dependent.
    ticks = iter(range(0, 1000, 10))
    fake_time = types.SimpleNamespace(monotonic=lambda: next(ticks))
    monkeypatch.setattr(imap_idle_watcher, "time", fake_time)
    with pytest.raises(ConnectionError):
        imap_idle_watcher._send_done(Client(), b"A1")


def test_folder_names_with_spaces_are_quoted_for_idle_select():
    selected = []

    class Client:
        def select(self, name, readonly=True):
            selected.append(name)
            return "NO", []

    worker = imap_idle_watcher.ImapIdleWorker(
        "snd_1", "Junk E-mail", sender_loader=lambda sid: None, on_new_mail=lambda *a: None
    )
    with pytest.raises(imaplib.IMAP4.error):
        worker.run_session(Client())
    assert selected == ['"Junk E-mail"']


def test_gmail_sync_holds_cursor_when_a_message_fetch_fails(monkeypatch):
    state = _base_state(
        sender_overrides={
            "provider": "gmail",
            "email": "rep@gmail.com",
            "oauth_token": "tok",
            "gmail_push_enabled": True,
            "gmail_pubsub_topic": "projects/demo/topics/t",
            "gmail_watch_status": "active",
            "gmail_history_id": "1000",
            "imap_folders": ["INBOX"],
        }
    )
    _wire_memory(monkeypatch, state)
    monkeypatch.setattr(config, "GMAIL_PUSH_ENABLED", True)
    monkeypatch.setattr(config, "GMAIL_WATCH_LABELS", ["INBOX"])

    def fake_get(url, *, headers=None, params=None):
        if url.endswith("/users/me/history"):
            return 200, {
                "historyId": "1010",
                "history": [{"messagesAdded": [{"message": {"id": "m1"}}]}],
            }
        return 500, {}

    monkeypatch.setattr(gmail_watcher, "_http_get", fake_get)
    result = gmail_watcher.sync_history(state["senders"][0], incoming_history_id="1010")

    assert result["errors"] == 1
    assert state["senders"][0]["gmail_history_id"] == "1000"


def test_gmail_sync_crash_does_not_stop_other_senders(monkeypatch):
    state = _state()
    state["senders"][0].update(
        {"provider": "gmail", "oauth_token": "t", "gmail_history_id": "1"}
    )
    _wire(monkeypatch, state, messages=[])
    monkeypatch.setattr(gmail_watcher, "is_gmail_push_eligible", lambda s: True)

    def boom(sender, incoming_history_id=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(gmail_watcher, "sync_history", boom)
    result = reply_tracker.poll_due_senders(force=True)
    assert result["senders"]["snd_1"]["errors"] == 1
