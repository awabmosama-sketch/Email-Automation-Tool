"""Warm-up curve, sender defaults, and readiness detail."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from backend import app as app_module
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


def test_warmup_daily_limit_zero_uses_curve_value():
    assert warmup.effective_daily_cap(_sender(0, daily_limit=0)) == 5
    assert warmup.effective_daily_cap(_sender(3, daily_limit=0)) == 18
    # Once the curve is complete, the 0 ("no cap") sentinel is restored.
    assert warmup.effective_daily_cap(_sender(400, daily_limit=0)) == 0


def test_warmup_daily_limit_zero_sender_is_capped(monkeypatch):
    started = datetime.now(timezone.utc).isoformat()
    state = outreach._normalise(
        {
            "settings": {"hourly_limit": 100, "daily_limit": 500},
            "senders": [
                {
                    "id": "snd_1",
                    "email": "sender@example.com",
                    "provider": "smtp",
                    "host": "smtp.example.com",
                    "password": "x",
                    "timezone": "UTC",
                    "hourly_limit": 0,
                    "daily_limit": 0,
                    "warmup_started_at": started,
                    "warmup_disabled": False,
                }
            ],
            "templates": [{"id": "tpl_1", "subject": "Hi", "body": "Body"}],
            "campaigns": [
                {
                    "id": "cmp_1",
                    "status": "running",
                    "sender_id": "snd_1",
                    "template_id": "tpl_1",
                    "timezone": "UTC",
                    "hourly_limit": 100,
                    "daily_limit": 500,
                    "work_start_hour": 0,
                    "work_end_hour": 24,
                    "weekdays_only": False,
                    "delay_min_minutes": 1,
                    "delay_max_minutes": 1,
                }
            ],
            "recipients": [
                {
                    "id": f"rcp_{index}",
                    "campaign_id": "cmp_1",
                    "email": f"rcp_{index}@example.com",
                    "status": "queued",
                    "sent_at": "",
                    "created_at": started,
                }
                for index in range(10)
            ],
            "events": [],
        }
    )
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    monkeypatch.setattr(outreach, "_mutate", lambda mutator: mutator(state))

    claimed = 0
    for _ in range(10):
        claims = outreach.claim_due()
        claimed += len(claims)
        for claim in claims:
            recipient = next(
                item
                for item in state["recipients"]
                if item["id"] == claim["recipient"]["id"]
            )
            recipient["status"] = "sent"
            recipient["sent_at"] = outreach._iso()

    assert claimed == 5
    assert sum(item["status"] == "sent" for item in state["recipients"]) == 5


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


def test_public_sender_includes_warmup_view():
    view = outreach.public_sender(
        _sender(0, id="snd_1", password="secret", daily_limit=0)
    )

    assert "password" not in view
    assert view["warmup_started_at"]
    assert view["warmup_active"] is True
    assert view["warmup_days_remaining"] == len(warmup.WARMUP_CURVE)
    assert view["effective_daily_cap"] == 5

    legacy = outreach.public_sender({"email": "old@example.com", "daily_limit": 15})
    assert legacy["warmup_started_at"] is None
    assert legacy["warmup_disabled"] is False
    assert legacy["warmup_active"] is False
    assert legacy["warmup_days_remaining"] == 0
    assert legacy["effective_daily_cap"] == 15

    skipped = outreach.public_sender(_sender(0, warmup_disabled=True))
    assert skipped["warmup_active"] is False
    assert skipped["effective_daily_cap"] == 15


def test_new_sender_with_warmup_disabled_has_no_clock(monkeypatch):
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
            "warmup_disabled": True,
        }
    )

    assert created["warmup_disabled"] is True
    assert created["warmup_started_at"] is None
    assert warmup.warmup_active(created) is False
    assert warmup.effective_daily_cap(created) == 15


def test_health_reports_warmup_cap(monkeypatch):
    monkeypatch.setattr(
        app_module.outreach,
        "load_state",
        lambda: {"senders": [_sender(0, daily_limit=0)]},
    )

    payload = app_module.health()

    assert payload["warmup_active"] is True
    assert payload["effective_daily_cap"] == 5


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

    zero_sender = _sender(
        0,
        daily_limit=0,
        provider="zoho",
        dkim_selector="zoho",
    )
    zero_summary = preflight.preflight_summary(
        preflight.build_preflight(cfg, zero_sender, [{"email": "lead@example.com"}])
    )
    zero_check = next(
        item for item in zero_summary["checks"] if item["id"] == "warmup"
    )

    assert zero_check["severity"] == "warn"
    assert "12 day(s) remaining" in zero_check["detail"]
    assert "cap set to 5/day by the warm-up curve" in zero_check["detail"]
    assert "no explicit daily_limit" in zero_check["detail"]
