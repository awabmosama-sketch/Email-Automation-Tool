"""From-domain alignment: validation, call sites, and preflight ordering."""

import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend import config, outreach, preflight
from backend.preflight import build_preflight, preflight_summary


@pytest.fixture()
def dns_pass(monkeypatch):
    monkeypatch.setattr(
        preflight.deliverability,
        "check_domain",
        lambda *args, **kwargs: {
            "spf": {"status": "pass"},
            "dkim": {"status": "pass"},
            "dmarc": {"status": "pass", "policy": "reject"},
        },
    )


def _cfg(**overrides):
    values = {
        "APP_BASE_URL": "https://app.example.com",
        "SENDER_CREDENTIAL_KEY": "dedicated-key",
        "SMTP_USER": "me@main.com",
        "SMTP_PROVIDER": "zoho",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _sender(**overrides):
    values = {
        "id": "snd_1",
        "email": "me@main.com",
        "username": "me@main.com",
        "provider": "zoho",
        "dkim_selector": "zoho",
    }
    values.update(overrides)
    return values


def _checks(sender, cfg=None):
    summary = preflight_summary(
        build_preflight(cfg or _cfg(), sender, [{"email": "lead@example.com"}])
    )
    return {check["id"]: check for check in summary["checks"]}


def test_mismatched_domain_raises():
    with pytest.raises(config.ConfigError) as exc_info:
        config.validate_sender(
            {"id": "snd_bad", "email": "me@other.com", "username": "me@main.com"}
        )

    message = str(exc_info.value)
    assert "snd_bad" in message
    assert "me@other.com" not in message  # message names domains, not addresses
    assert "other.com" in message
    assert "main.com" in message
    assert (
        "SPF and DKIM will fail alignment; receivers will treat the message "
        "as spoofing." in message
    )


def test_matching_domain_passes():
    config.validate_sender(
        {"id": "snd_ok", "email": "me@main.com", "username": "me@main.com"}
    )


def test_username_fallback_to_email_passes():
    config.validate_sender({"id": "snd_ok", "email": "me@main.com"})


def test_send_blocked_on_mismatch(monkeypatch):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.config, "SMTP_USER", "me@main.com")
    monkeypatch.setattr(app_module, "reject_suppressed", lambda email: None)

    response = TestClient(app_module.app).post(
        "/pitch/send",
        json={
            "recipient_email": "lead@example.com",
            "subject": "Quick question",
            "body": "Hi Anas, quick note.",
            # Per-send SMTP override changes the effective From address.
            "smtp_user": "me@other.com",
        },
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "other.com" in detail and "main.com" in detail


def test_campaign_enqueue_blocked_on_mismatch(monkeypatch):
    state = {
        "senders": [
            {"id": "snd_bad", "email": "me@other.com", "username": "me@main.com"}
        ],
        "campaigns": [{"id": "cmp_bad", "name": "Bad sender", "sender_id": "snd_bad"}],
        "templates": [],
        "brands": [],
        "recipients": [],
        "events": [],
        "settings": {},
    }
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))

    with pytest.raises(outreach.OutreachError) as exc_info:
        outreach.add_leads("cmp_bad", [{"email": "lead@example.com"}])

    assert "spoofing" in str(exc_info.value)
    assert state["recipients"] == []
    assert state["campaigns"][0].get("status") != "failed"


def test_startup_logs_but_does_not_raise(monkeypatch, caplog):
    good = {"id": "snd_good", "email": "me@main.com", "username": "me@main.com"}
    bad = {"id": "snd_bad", "email": "me@other.com", "username": "me@main.com"}
    monkeypatch.setattr(
        outreach, "load_state", lambda: {"senders": [good, bad]}
    )
    monkeypatch.setattr(outreach, "seed_default_templates", lambda: None)
    monkeypatch.setattr(outreach, "start_worker", lambda: None)

    with caplog.at_level(logging.ERROR):
        app_module._start_outreach_worker()

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "snd_bad" in errors[0].getMessage()
    assert "snd_good" not in errors[0].getMessage()

    # The good sender remains usable despite the bad one.
    config.validate_sender(good)


def test_preflight_from_alignment_block(dns_pass):
    sender = _sender(email="me@other.com", username="me@main.com")

    check = _checks(sender)["from_alignment"]

    assert check["severity"] == "block"
    assert "other.com does not match main.com" in check["detail"]
    assert "SPF/DKIM will fail" in check["detail"]


def test_preflight_from_alignment_ok(dns_pass):
    check = _checks(_sender())["from_alignment"]

    assert check["severity"] == "ok"
    assert check["fix_hint"] is None


def test_preflight_check_order_preserved(dns_pass):
    summary = preflight_summary(
        build_preflight(_cfg(), _sender(), [{"email": "lead@example.com"}])
    )

    assert [check["id"] for check in summary["checks"]] == [
        "unsubscribe",
        "dkim",
        "from_alignment",
        "recipients",
        "dmarc",
        "warmup",
        "credential_key",
        "spf",
    ]


def test_validate_sender_never_called_from_worker_tick(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("validate_sender must not run from the worker tick")

    monkeypatch.setattr(outreach.config, "validate_sender", boom)
    state = {
        "senders": [],
        "campaigns": [],
        "templates": [],
        "brands": [],
        "recipients": [],
        "events": [],
        "settings": {},
    }
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))

    assert outreach.claim_due() == []
