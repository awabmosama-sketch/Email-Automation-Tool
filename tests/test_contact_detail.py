"""Single-contact detail endpoint and full-overwrite edit preservation."""

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module

FULL_CONTACT = {
    "name": "Ada Lovelace",
    "email": "ada@example.com",
    "phone": "+1 555 0100",
    "company_name": "Analytical Engines",
    "target_role": "CTO",
    "target_industry": "Logistics",
    "details": "Met at conference.",
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.database, "is_configured", lambda: False)
    monkeypatch.setattr(app_module, "CONTACTS_FILE", tmp_path / "contacts.csv")
    monkeypatch.setattr(app_module.config, "OUTREACH_FILE", tmp_path / "outreach.json")
    monkeypatch.setattr(
        app_module.config, "SUPPRESSIONS_FILE", tmp_path / "suppressions.csv"
    )
    monkeypatch.setattr(app_module, "has_mx_record", lambda email: True)
    return TestClient(app_module.app)


def _create(client, **overrides):
    payload = {**FULL_CONTACT, **overrides}
    response = client.post("/api/contacts", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["contact"]


def _detail(client, email="ada@example.com"):
    response = client.get(f"/api/contacts/{email}")
    assert response.status_code == 200, response.text
    return response.json()


def test_get_contact_returns_full_record(client):
    _create(client)

    detail = _detail(client)

    assert detail == FULL_CONTACT


def test_get_contact_unknown_returns_404(client):
    response = client.get("/api/contacts/nobody@example.com")

    assert response.status_code == 404
    assert response.json()["detail"] == "Contact not found."


def test_edit_preserves_unrelated_fields(client):
    _create(client)
    original = _detail(client)

    updated_payload = {**original, "target_role": "VP Engineering"}
    response = client.put("/api/contacts/ada@example.com", json=updated_payload)
    assert response.status_code == 200, response.text

    stored = _detail(client)
    assert stored["target_role"] == "VP Engineering"
    assert stored["name"] == original["name"]
    assert stored["phone"] == original["phone"]
    assert stored["target_industry"] == original["target_industry"]
    assert stored["details"] == original["details"]


def test_list_contacts_shape_unchanged(client):
    _create(client)

    response = client.get("/api/contacts")
    assert response.status_code == 200
    listed = response.json()

    assert len(listed) == 1
    summary = listed[0]
    assert set(summary) == {
        "id",
        "email",
        "first_name",
        "position",
        "company",
        "campaign_id",
    }
    assert summary["first_name"] == "Ada"
    assert "phone" not in summary
    assert "details" not in summary
    assert "target_industry" not in summary


def test_full_name_preserved_through_edit(client):
    _create(client)
    original = _detail(client)
    assert original["name"] == "Ada Lovelace"

    response = client.put(
        "/api/contacts/ada@example.com",
        json={**original, "target_role": "Head of Data"},
    )
    assert response.status_code == 200, response.text

    stored = _detail(client)
    assert stored["name"] == "Ada Lovelace"
