import pytest

from backend import reply_tracker


@pytest.fixture(autouse=True)
def _no_real_imap_for_extra_folders(monkeypatch):
    """Polling also visits Junk/extra folders; tests must never open a socket."""
    monkeypatch.setattr(
        reply_tracker, "_imap_fetch", lambda sender, since_uid, folder="INBOX": []
    )
