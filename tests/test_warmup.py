"""Warm-up curve, sender defaults, and readiness detail."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from backend import outreach, preflight, warmup


def _sender(days_ago=None, **overrides):
    values = {
        "email": "sender@example.com",
        "daily_limit": 15,
        "warmup_disabled": False,
    }
    if days_ago is not None:
        values["warmup_started_at"] = (
            datetime.now(timezone.utc) - timedelta(days=days_ago)
        ).isoformat()
    values.update(overrides)
    return values


def test_warmup_day_zero_cap():
    sender = _sender(0)

    assert warmup.effective_daily_cap(sender) == 5
    assert warmup.warmup_active(sender) is True
    assert warmup.warmup_days_remaining(sender) == len(warmup.WARMUP_CURVE)


def test_warmup_mid_curve():
    sender = _sender(2)

    assert warmup.effective_daily_cap(sender) == 12
    assert warmup.warmup_days_remaining(sender) == len(warmup.WARMUP_CURVE) - 2
    # The curve never raises a sender's own lower limit.
    assert warmup.effective_daily_cap(_sender(3, daily_limit=10)) == 10


def test_warmup_complete_returns_full_limit():
    sender = _sender(30, daily_limit=20)

    assert warmup.effective_daily_cap(sender) == 20
    assert warmup.warmup_active(sender) is False
    assert warmup.warmup_days_remaining(sender) == 0


def test_warmup_disabled_returns_full_limit():
    sender = _sender(0, warmup_disabled=True)

    assert warmup.effective_daily_cap(sender) == 15
    assert warmup.warmup_active(sender) is False
    assert warmup.warmup_days_remaining(sender) == 0


def test_existing_sender_without_field_uses_full_limit():
    sender = {"email": "old@example.com", "daily_limit": 15}

    assert warmup.effective_daily_cap(sender) == 15
    assert warmup.warmup_active(sender) is False
    assert warmup.warmup_days_remaining(sender) == 0


def test_new_sender_defaults_warmup_started_at_to_now(monkeypatch):
    state = outreach._normalise({})
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))
    monkeypatch.setattr(outreach.credential_crypto, "encrypt", lambda value: "encrypted")

    created = outreach.create_sender(
        {
            "email": "new@example.com",
            "provider": "smtp",
            "host": "smtp.example.com",
            "password": "app-password",
            "daily_limit": 15,
        }
    )

    started = warmup._started_at(created)
    assert started is not None
    assert abs((datetime.now(timezone.utc) - started).total_seconds()) < 10
    assert created["warmup_disabled"] is False
    assert state["senders"][0]["warmup_started_at"] == created["warmup_started_at"]


def test_preflight_warmup_detail_includes_cap(monkeypatch):
    monkeypatch.setattr(
        preflight.deliverability,
        "check_domain",
        lambda *args, **kwargs: {
            "spf": {"status": "pass"},
            "dkim": {"status": "pass"},
            "dmarc": {"status": "pass", "policy": "reject"},
        },
    )
    cfg = SimpleNamespace(
        APP_BASE_URL="https://app.example.com",
        SENDER_CREDENTIAL_KEY="key",
        SMTP_USER="sender@example.com",
        SMTP_PROVIDER="zoho",
    )
    sender = _sender(
        0,
        provider="zoho",
        dkim_selector="zoho",
    )

    summary = preflight.preflight_summary(
        preflight.build_preflight(cfg, sender, [{"email": "lead@example.com"}])
    )
    check = next(item for item in summary["checks"] if item["id"] == "warmup")

    assert check["severity"] == "warn"
    assert "12 day(s) remaining" in check["detail"]
    assert "cap reduced to 5/day" in check["detail"]
