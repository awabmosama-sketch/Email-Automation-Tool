"""UIDVALIDITY handling and Junk/Spam folder polling."""

import imaplib

from backend import outreach, reply_tracker
from tests.test_reply_tracking import _message, _state, _wire

REAL_IMAP_FETCH = reply_tracker._imap_fetch
RAW = b"From: a@example.com\r\nSubject: Re: x\r\nMessage-ID: <m@x>\r\n\r\nhi"


class FakeImap:
    instances: list["FakeImap"] = []
    validity = b"7"
    folders = [
        b'(\HasNoChildren) "/" "INBOX"',
        b'(\HasNoChildren \Junk) "/" "Bulk Stuff"',
    ]

    def __init__(self, *args, **kwargs):
        self.selected = None
        self.searches = []
        FakeImap.instances.append(self)

    def login(self, user, password):
        return "OK", []

    def list(self):
        return "OK", list(self.folders)

    def select(self, mailbox, readonly=False):
        self.selected = mailbox
        return "OK", [b"1"]

    def response(self, name):
        return name, [self.validity]

    def uid(self, command, *args):
        if command == "search":
            self.searches.append(args[1])
            return "OK", [b"5 6"]
        return "OK", [(b"1 (UID 5)", RAW)]

    def close(self):
        pass

    def logout(self):
        pass


def _fake_imap(monkeypatch, validity=b"7"):
    FakeImap.instances = []
    FakeImap.validity = validity
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)


def _sender():
    return {"host": "imap.example.com", "password": "x", "provider": "zoho",
            "email": "s@example.com"}


def test_uidvalidity_change_discards_stale_cursor_on_fetch(monkeypatch):
    _fake_imap(monkeypatch, b"8")
    account = _sender() | {"_imap_uidvalidity_known": "7"}
    REAL_IMAP_FETCH(account, 500)
    assert FakeImap.instances[0].searches == ["ALL"]
    assert account["_imap_uidvalidity_seen"] == "8"

    _fake_imap(monkeypatch, b"7")
    account = _sender() | {"_imap_uidvalidity_known": "7"}
    REAL_IMAP_FETCH(account, 500)
    assert FakeImap.instances[0].searches == ["UID 501:*"]


def test_uidvalidity_change_resets_stored_cursor(monkeypatch):
    state = _state()
    sender = state["senders"][0]
    sender["last_imap_uid"] = 500
    sender["imap_uidvalidity"] = "7"

    def fetch(account, since_uid):
        account["_imap_uidvalidity_seen"] = "8"
        return [_message(uid=3)]

    _wire(monkeypatch, state, messages=[])
    monkeypatch.setattr(reply_tracker, "fetch_messages", fetch)
    reply_tracker._poll_sender(sender)

    assert sender["last_imap_uid"] == 3
    assert sender["imap_uidvalidity"] == "8"
    assert state["recipients"][0]["status"] == "replied"


def test_same_uidvalidity_keeps_cursor(monkeypatch):
    state = _state()
    sender = state["senders"][0]
    sender["last_imap_uid"] = 500
    sender["imap_uidvalidity"] = "7"
    seen = []

    def fetch(account, since_uid):
        seen.append(since_uid)
        account["_imap_uidvalidity_seen"] = "7"
        return []

    _wire(monkeypatch, state)
    monkeypatch.setattr(reply_tracker, "fetch_messages", fetch)
    reply_tracker._poll_sender(sender)

    assert seen == [500]
    assert sender["last_imap_uid"] == 500


def test_spam_folder_is_found_by_junk_flag_and_quoted(monkeypatch):
    _fake_imap(monkeypatch)
    REAL_IMAP_FETCH(_sender(), None, folder=reply_tracker.SPAM_FOLDER)
    assert FakeImap.instances[0].selected == '"Bulk Stuff"'

    FakeImap.folders = [b'(\HasNoChildren) "/" "INBOX"']
    _fake_imap(monkeypatch)
    FakeImap.folders = [b'(\HasNoChildren) "/" "INBOX"']
    assert REAL_IMAP_FETCH(_sender(), None, folder=reply_tracker.SPAM_FOLDER) == []


def test_reply_in_spam_folder_stops_sequence_with_own_cursor(monkeypatch):
    state = _state(followups=[{"delay_days": 2, "template_id": "tpl_f1"}])
    sender = state["senders"][0]
    _wire(monkeypatch, state, messages=[])
    folders = []

    def fetch_folder(account, since_uid, folder="INBOX"):
        folders.append((folder, since_uid))
        if folder == reply_tracker.SPAM_FOLDER:
            account["_imap_uidvalidity_seen"] = "9"
            return [_message(uid=12)]
        return []

    monkeypatch.setattr(reply_tracker, "_imap_fetch", fetch_folder)
    reply_tracker.imap_poll_once()

    assert state["recipients"][0]["status"] == "replied"
    assert sender["imap_folder_cursors"][reply_tracker.SPAM_FOLDER] == {
        "last_uid": 12,
        "uidvalidity": "9",
    }
    assert sender.get("last_imap_uid") in (None, 0)

    folders.clear()
    reply_tracker.imap_poll_once()
    assert (reply_tracker.SPAM_FOLDER, 12) in folders
    assert outreach.has_replied(state["recipients"][0])
