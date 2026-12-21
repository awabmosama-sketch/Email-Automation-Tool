from backend import sender


def _settings(host: str) -> dict:
    return {
        "host": host,
        "port": 465,
        "security": "ssl",
        "user": "person@example.com",
        "password": "app-password",
        "oauth_token": "",
    }


def test_test_account_flags_email_used_as_server_name(monkeypatch):
    settings = _settings("person@example.com")
    monkeypatch.setattr(sender, "_settings_from_account", lambda _account: settings)

    def unexpected_connection(_settings):
        raise AssertionError("A mailbox address must be rejected before connecting")

    monkeypatch.setattr(sender, "_smtp_connection", unexpected_connection)

    ok, message = sender.test_account({})

    assert not ok
    assert "looks like an email address" in message
    assert "outgoing mail server" in message


def test_test_account_hides_os_error_and_gives_next_steps(monkeypatch):
    settings = _settings("smtp.example.com")
    monkeypatch.setattr(sender, "_settings_from_account", lambda _account: settings)

    def busy_connection(_settings):
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(sender, "_smtp_connection", busy_connection)

    ok, message = sender.test_account({})

    assert not ok
    assert "Check the outgoing server name, port, and secure connection settings" in message
    assert "Device or resource busy" not in message
