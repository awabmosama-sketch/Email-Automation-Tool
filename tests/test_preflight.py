"""Readiness checks for the /api/preflight endpoint."""

import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend import preflight
from backend.preflight import build_preflight, preflight_summary


def cfg(**overrides):
    values = {
        "APP_BASE_URL": "https://app.example.com",
        "SENDER_CREDENTIAL_KEY": "dedicated-key",
        "SMTP_USER": "sender@example.com",
        "SMTP_PROVIDER": "zoho",
        "DKIM_SELECTOR": "zoho",
        "GMAIL_USER": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def sender(**overrides):
    values = {
        "email": "sender@example.com",
        "provider": "zoho",
        "dkim_selector": "zoho",
        "warmup_days_remaining": 0,
    }
    values.update(overrides)
    return values


def contacts():
    return [{"email": "lead@example.com"}]


def dns_result(policy="reject", status="pass"):
    return {
        "spf": {
            "status": "pass",
            "record": "v=spf1 include:zoho.com ~all",
            "detail": "SPF record found.",
        },
        "dkim": {
            "status": "pass",
            "selector": "zoho",
            "record": "v=DKIM1; p=key",
            "detail": "DKIM key found.",
        },
        "dmarc": {
            "status": status,
            "policy": policy,
            "record": f"v=DMARC1; p={policy}; rua=mailto:dmarc@example.com",
            "detail": f"DMARC policy: p={policy}.",
        },
    }


@pytest.fixture
def dns_pass(monkeypatch):
    calls = []

    def fake_check_domain(domain, provider=None, **kwargs):
        calls.append((domain, provider, kwargs))
        return dns_result()

    monkeypatch.setattr(preflight.deliverability, "check_domain", fake_check_domain)
    return calls


def check_by_id(summary, check_id):
    return next(check for check in summary["checks"] if check["id"] == check_id)


def test_preflight_blocks_without_app_base_url(dns_pass):
    summary = preflight_summary(
        build_preflight(cfg(APP_BASE_URL=""), sender(), contacts())
    )

    assert summary["blocked"] is True
    assert len(summary["checks"]) >= 2
    assert check_by_id(summary, "unsubscribe")["severity"] == "block"
    assert "APP_BASE_URL" in check_by_id(summary, "unsubscribe")["fix_hint"]


def test_preflight_blocks_without_dkim(dns_pass):
    summary = preflight_summary(
        build_preflight(cfg(), sender(dkim_selector=""), contacts())
    )

    assert summary["blocked"] is True
    assert check_by_id(summary, "dkim")["severity"] == "block"
    assert check_by_id(summary, "dkim")["fix_hint"]


def test_preflight_warns_on_dmarc_none(monkeypatch):
    monkeypatch.setattr(
        preflight.deliverability,
        "check_domain",
        lambda *args, **kwargs: dns_result(policy="none"),
    )

    summary = preflight_summary(build_preflight(cfg(), sender(), contacts()))

    assert summary["blocked"] is False
    assert summary["warned"] is True
    dmarc = check_by_id(summary, "dmarc")
    assert dmarc["severity"] == "warn"
    assert "p=none" in dmarc["detail"]
    assert check_by_id(summary, "spf")["severity"] == "ok"


def test_preflight_all_ok_when_configured(monkeypatch, dns_pass):
    monkeypatch.setattr(app_module.config, "APP_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(app_module.config, "SENDER_CREDENTIAL_KEY", "dedicated-key")
    monkeypatch.setattr(app_module.config, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(app_module.config, "SMTP_PROVIDER", "zoho")
    monkeypatch.setattr(app_module.config, "DKIM_SELECTOR", "zoho")
    monkeypatch.setattr(app_module.outreach, "get_sender", lambda sender_id: sender())
    monkeypatch.setattr(app_module, "load_contacts", contacts)

    summary = asyncio.run(app_module.preflight("snd_1"))

    assert summary["blocked"] is False
    assert summary["warned"] is False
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
    assert all(
        set(check) == {"id", "severity", "title", "detail", "fix_hint"}
        for check in summary["checks"]
    )
    assert all(check["severity"] == "ok" for check in summary["checks"])
    assert dns_pass == [("example.com", "zoho", {"dkim_selector": "zoho"})]

    schema = app_module.app.openapi()
    assert "/api/preflight" in schema["paths"]
    response = schema["paths"]["/api/preflight"]["get"]["responses"]["200"]
    assert "#/components/schemas/PreflightSummaryResponse" in str(response)


def test_preflight_recipients_blocks_only_with_campaign_id(monkeypatch, dns_pass):
    monkeypatch.setattr(app_module.config, "APP_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(app_module.config, "SENDER_CREDENTIAL_KEY", "dedicated-key")
    monkeypatch.setattr(app_module.config, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(app_module.config, "SMTP_PROVIDER", "zoho")
    monkeypatch.setattr(app_module.config, "DKIM_SELECTOR", "zoho")
    monkeypatch.setattr(app_module.outreach, "get_sender", lambda sender_id: sender())
    monkeypatch.setattr(app_module, "load_contacts", lambda: [])

    no_campaign = asyncio.run(app_module.preflight(sender_id="snd_1"))
    recipients = check_by_id(no_campaign, "recipients")
    assert recipients["severity"] == "ok"
    assert (
        recipients["detail"]
        == "No contacts imported yet — required before a campaign can send."
    )

    monkeypatch.setattr(
        app_module.outreach,
        "campaign_report",
        lambda campaign_id, limit=100: {"recipients": []},
    )
    empty_campaign = asyncio.run(
        app_module.preflight(sender_id="snd_1", campaign_id="cmp_empty")
    )
    assert check_by_id(empty_campaign, "recipients")["severity"] == "block"
    assert empty_campaign["blocked"] is True

    monkeypatch.setattr(
        app_module.outreach,
        "campaign_report",
        lambda campaign_id, limit=100: {
            "recipients": contacts() + [{"email": "second@example.com"}]
        },
    )
    filled_campaign = asyncio.run(
        app_module.preflight(sender_id="snd_1", campaign_id="cmp_full")
    )
    assert check_by_id(filled_campaign, "recipients")["severity"] == "ok"
    assert check_by_id(filled_campaign, "recipients")["detail"] == (
        "2 recipients available in campaign cmp_full."
    )


def test_preflight_campaign_uses_campaign_sender(monkeypatch, dns_pass):
    monkeypatch.setattr(app_module.config, "APP_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(app_module.config, "SENDER_CREDENTIAL_KEY", "dedicated-key")
    monkeypatch.setattr(app_module.config, "SMTP_USER", "env@example.com")
    monkeypatch.setattr(app_module.config, "SMTP_PROVIDER", "zoho")
    monkeypatch.setattr(app_module.config, "DKIM_SELECTOR", "zoho")

    requested = []

    def fake_get_sender(sender_id):
        requested.append(sender_id)
        return sender(
            daily_limit=0,
            warmup_started_at=datetime.now(timezone.utc).isoformat(),
        )

    monkeypatch.setattr(app_module.outreach, "get_sender", fake_get_sender)
    monkeypatch.setattr(
        app_module.outreach,
        "get_campaign",
        lambda campaign_id: {"id": campaign_id, "sender_id": "snd_campaign"},
    )
    monkeypatch.setattr(
        app_module.outreach,
        "campaign_report",
        lambda campaign_id, limit=100: {
            "campaign": {"id": campaign_id, "sender_id": "snd_campaign"},
            "recipients": contacts(),
        },
    )

    summary = asyncio.run(app_module.preflight(campaign_id="cmp_1"))
    warmup_check = check_by_id(summary, "warmup")

    assert requested == ["snd_campaign"]
    assert warmup_check["severity"] == "warn"
    assert "cap set to 5/day by the warm-up curve" in warmup_check["detail"]
    assert "no explicit daily_limit" in warmup_check["detail"]
    assert all(check["id"] != "sender_configured" for check in summary["checks"])


def test_preflight_campaign_without_sender_uses_env_without_warning(
    monkeypatch, dns_pass
):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.config, "APP_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(app_module.config, "SENDER_CREDENTIAL_KEY", "dedicated-key")
    monkeypatch.setattr(app_module.config, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(app_module.config, "SMTP_PROVIDER", "zoho")
    monkeypatch.setattr(app_module.config, "DKIM_SELECTOR", "zmail")
    monkeypatch.setattr(
        app_module.outreach,
        "get_campaign",
        lambda campaign_id: {"id": campaign_id, "sender_id": ""},
    )
    monkeypatch.setattr(
        app_module.outreach,
        "campaign_report",
        lambda campaign_id, limit=100: {"recipients": contacts()},
    )

    summary = asyncio.run(app_module.preflight(campaign_id="cmp_env"))

    assert check_by_id(summary, "dkim")["severity"] == "ok"
    assert all(check["id"] != "sender_configured" for check in summary["checks"])


def test_preflight_falls_back_to_env_when_sender_missing(monkeypatch):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.config, "APP_BASE_URL", "")
    monkeypatch.setattr(app_module.config, "DKIM_SELECTOR", "")
    monkeypatch.setattr(app_module.config, "SMTP_USER", "")
    monkeypatch.setattr(app_module.config, "GMAIL_USER", "")
    monkeypatch.setattr(app_module, "load_contacts", lambda: [])
    monkeypatch.setattr(app_module.outreach, "load_state", lambda: {"senders": []})

    response = TestClient(app_module.app).get(
        "/api/preflight", params={"sender_id": "missing"}
    )

    assert response.status_code == 200
    summary = response.json()
    assert check_by_id(summary, "sender_configured")["severity"] == "warn"
    assert check_by_id(summary, "dkim")["severity"] == "block"
    assert check_by_id(summary, "unsubscribe")["severity"] == "block"
    assert summary["blocked"] is True


def test_preflight_never_decrypts(monkeypatch, dns_pass):
    called = []
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)

    def guard(*args, **kwargs):
        called.append((args, kwargs))
        raise AssertionError("preflight must not decrypt sender credentials")

    monkeypatch.setattr(app_module.outreach, "get_sender_account", guard)
    monkeypatch.setattr(app_module.outreach, "get_sender", lambda sender_id: sender())
    monkeypatch.setattr(app_module, "load_contacts", contacts)

    response = TestClient(app_module.app).get(
        "/api/preflight", params={"sender_id": "snd_1"}
    )

    assert response.status_code == 200
    assert called == []
    assert "get_sender_account" not in inspect.getsource(preflight)


def test_preflight_distinguishes_global_and_campaign_recipients(
    monkeypatch, tmp_path, dns_pass
):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.database, "is_configured", lambda: False)
    monkeypatch.setattr(app_module, "CONTACTS_FILE", tmp_path / "contacts.csv")
    monkeypatch.setattr(app_module.config, "OUTREACH_FILE", tmp_path / "outreach.json")
    monkeypatch.setattr(app_module.config, "APP_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(app_module.config, "SENDER_CREDENTIAL_KEY", "dedicated-key")
    monkeypatch.setattr(app_module.config, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(app_module.config, "SMTP_PROVIDER", "zoho")
    monkeypatch.setattr(app_module.config, "DKIM_SELECTOR", "zoho")

    client = TestClient(app_module.app)
    for number in range(1, 4):
        response = client.post(
            "/api/contacts",
            json={"name": f"Contact {number}", "email": f"contact{number}@example.com"},
        )
        response.raise_for_status()

    response = client.post("/api/campaigns", json={"name": "Recipient scope"})
    response.raise_for_status()
    campaign_id = response.json()["id"]

    global_summary = client.get("/api/preflight").json()
    assert check_by_id(global_summary, "recipients")["severity"] == "ok"

    empty_campaign = client.get(
        "/api/preflight", params={"campaign_id": campaign_id}
    ).json()
    assert check_by_id(empty_campaign, "recipients")["severity"] == "block"

    app_module.outreach.add_leads(
        campaign_id,
        [{"email": "recipient1@example.com"}, {"email": "recipient2@example.com"}],
    )
    filled_campaign = client.get(
        "/api/preflight", params={"campaign_id": campaign_id}
    ).json()
    filled = check_by_id(filled_campaign, "recipients")
    assert filled["severity"] == "ok" and "2" in filled["detail"]

    client.delete(f"/api/campaigns/{campaign_id}").raise_for_status()
    deleted_campaign = client.get(
        "/api/preflight", params={"campaign_id": campaign_id}
    ).json()
    deleted = check_by_id(deleted_campaign, "recipients")
    assert deleted["severity"] == "block" and "not found" in deleted["detail"]
