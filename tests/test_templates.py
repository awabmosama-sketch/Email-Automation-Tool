"""Safe default first_touch template: seeding, defaults, and content guard."""

import importlib
import textwrap

import pytest

from backend import config, outreach

EXPECTED_SUBJECT = "{{First Name}} — quick question about {{Company Name}}"
EXPECTED_BODY = textwrap.dedent(
    """\
    Hi {{First Name}},

    I saw you're {{Position}} at {{Company Name}} — {{one specific observation}}.

    {{one sentence about the single service most relevant to your role}}.

    Worth a 10-minute chat this week?

    {{signature}}"""
)


@pytest.fixture()
def store(tmp_path, monkeypatch):
    path = tmp_path / "outreach.json"
    monkeypatch.setattr(outreach.config, "OUTREACH_FILE", path)
    monkeypatch.setattr(outreach.database, "is_configured", lambda: False)
    return path


@pytest.fixture()
def risk(monkeypatch):
    # Keep importing backend.llm independent of real provider credentials.
    monkeypatch.setattr(config, "LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    return importlib.import_module("backend.llm").content_risk


def _first_touch() -> dict:
    templates = outreach.load_state()["templates"]
    return next(item for item in templates if item["name"] == "first_touch")


def test_first_touch_seeded_once(store):
    assert not store.exists()

    outreach.seed_default_templates()

    matches = [
        item
        for item in outreach.load_state()["templates"]
        if item["name"] == "first_touch"
    ]
    assert len(matches) == 1
    assert matches[0]["subject"] == EXPECTED_SUBJECT


def test_first_touch_not_overwritten(store):
    seeded = outreach.seed_default_templates()
    outreach.update_template(
        seeded["id"],
        {
            "name": "first_touch",
            "subject": "User subject",
            "body": "User body",
            "brand_id": "brand_custom",
            "prompt": "User prompt",
        },
    )

    # A restart calls the seeder again; the user's edit must survive intact.
    outreach.seed_default_templates()

    first_touch = _first_touch()
    assert first_touch["id"] == seeded["id"]
    assert first_touch["subject"] == "User subject"
    assert first_touch["body"] == "User body"
    assert first_touch["brand_id"] == "brand_custom"
    assert first_touch["prompt"] == "User prompt"


def test_first_touch_is_default_for_new_campaign(store):
    seeded = outreach.seed_default_templates()

    campaign = outreach.create_campaign({"name": "No template chosen"})

    assert campaign["template_id"] == seeded["id"]
    assert campaign["template_name"] == "first_touch"


def test_first_touch_passes_content_risk(store, risk):
    outreach.seed_default_templates()
    template = _first_touch()

    subject = (
        template["subject"]
        .replace("{{First Name}}", "Anas")
        .replace("{{Company Name}}", "Acme")
    )
    body = (
        template["body"]
        .replace("{{First Name}}", "Anas")
        .replace("{{Position}}", "Head of Growth")
        .replace("{{Company Name}}", "Acme")
        .replace(
            "{{one specific observation}}",
            "your team just expanded into MENA",
        )
        .replace(
            "{{one sentence about the single service most relevant to your role}}",
            "we help B2B teams cut outbound response time by 40%",
        )
        .replace("{{signature}}", "Best,\nSam")
    )

    assert risk(subject, body)["issues"] == []


def test_first_touch_content_exact(store):
    outreach.seed_default_templates()
    template = _first_touch()

    assert template["subject"] == EXPECTED_SUBJECT
    assert template["body"] == EXPECTED_BODY


def test_first_touch_seed_idempotent(store):
    first = outreach.seed_default_templates()
    second = outreach.seed_default_templates()

    assert second["id"] == first["id"]
    matches = [
        item
        for item in outreach.load_state()["templates"]
        if item["name"] == "first_touch"
    ]
    assert len(matches) == 1
