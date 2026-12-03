"""Readiness checks for the /api/preflight endpoint."""

import asyncio
from types import SimpleNamespace

import pytest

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
