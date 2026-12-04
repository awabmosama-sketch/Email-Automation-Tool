"""Rule-based content risk report attached to generated pitches."""

import importlib

import pytest

from backend import config


@pytest.fixture()
def risk(monkeypatch):
    # Keep importing backend.llm independent of real provider credentials.
    monkeypatch.setattr(config, "LLM_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    llm = importlib.import_module("backend.llm")
    return llm.content_risk


def test_clean_email_no_issues(risk):
    clean = risk(
        "Quick question about your logistics team",
        "Hi Anas, I enjoyed your talk on warehouse automation and would like "
        "to compare notes next week. Best, Sam",
    )
    assert clean["issues"] == []
    assert clean["phrases"] == []
    assert clean["links"] == 0
    assert clean["words"] <= 180

    # Positive case: 200 words, 4 links, no greeting must raise three rules.
    risky = risk(
        "Notes",
        " ".join(["note"] * 200) + " https://a.example https://b.example "
        "https://c.example https://d.example",
    )
    assert risky["issues"] != clean["issues"]
    assert len(risky["issues"]) >= 3


def test_triggers_detected(risk):
    result = risk("A free guarantee", "Hi Anas, this is risk-free cash.")
    assert {"free", "guarantee", "risk-free", "cash"} <= set(result["phrases"])
    issue = next(
        item for item in result["issues"] if item.startswith("Spam-like phrases:")
    )
    for phrase in ("free", "guarantee", "risk-free", "cash"):
        assert phrase in issue

    # Negative case: no trigger words, so the phrase rule stays silent.
    clean = risk("Quick question", "Hi Anas, comparing notes next week.")
    assert clean["phrases"] == []
    assert not any(
        item.startswith("Spam-like phrases:") for item in clean["issues"]
    )


def test_too_many_links(risk):
    heavy = risk(
        "Notes",
        "Hi Anas, see https://a.example https://b.example https://c.example",
    )
    assert heavy["links"] == 3
    assert "3 links — keep first emails to ≤2." in heavy["issues"]

    # Negative case: exactly two links is allowed.
    okay = risk("Notes", "Hi Anas, see https://a.example and https://b.example")
    assert okay["links"] == 2
    assert not any("links — keep first emails" in item for item in okay["issues"])


def test_too_long(risk):
    heavy = risk("Notes", "Hi Anas, " + " ".join(["note"] * 181))
    assert heavy["words"] > 180
    assert any(
        item.startswith(f"{heavy['words']} words — ") for item in heavy["issues"]
    )

    # Negative case: at or under the limit, the length rule stays silent.
    okay = risk("Notes", "Hi Anas, " + " ".join(["note"] * 150))
    assert okay["words"] <= 180
    assert not any("words — first-touch" in item for item in okay["issues"])


def test_missing_greeting(risk):
    missing = risk("Notes", "Thanks for your time. Best, Sam")
    assert (
        "Missing personalised greeting (e.g. 'Hi Anas,')." in missing["issues"]
    )

    # Negative case: a personalised greeting satisfies the rule.
    present = risk("Notes", "Hi Anas, thanks for your time. Best, Sam")
    assert not any(
        "Missing personalised greeting" in item for item in present["issues"]
    )
