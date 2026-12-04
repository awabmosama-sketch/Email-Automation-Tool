"""Contact import API: CSV/sheet parsing, dedupe, suppression, and listing."""

import csv
import io

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend import sheets

DEFAULT_HEADERS = [
    "First Name",
    "Business Email",
    "Position",
    "Company Name",
    "Phone",
]


def _csv_bytes(rows, headers=None):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(headers or DEFAULT_HEADERS)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _import_file(client, data, campaign_id=None):
    form = {"campaign_id": campaign_id} if campaign_id else {}
    return client.post(
        "/api/contacts/import",
        data=form,
        files={"file": ("contacts.csv", data, "text/csv")},
    )


def _create_campaign(client, name="Import campaign"):
    response = client.post("/api/campaigns", json={"name": name})
    response.raise_for_status()
    return response.json()["id"]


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


def test_import_csv_happy_path(client):
    campaign_id = _create_campaign(client)
    data = _csv_bytes(
        [
            ["Ada", "ada@example.com", "CTO", "Example Ltd", "555-0100"],
            ["Grace", "grace@example.com", "Engineer", "Acme", ""],
        ]
    )

    response = _import_file(client, data, campaign_id=campaign_id)

    assert response.status_code == 200
    result = response.json()
    assert result["imported"] == 2
    assert result["skipped"] == 0
    assert result["reasons"] == {}
    assert [contact["email"] for contact in result["contacts"]] == [
        "ada@example.com",
        "grace@example.com",
    ]
    assert result["contacts"][0]["first_name"] == "Ada"
    assert result["contacts"][0]["position"] == "CTO"
    assert result["contacts"][0]["company"] == "Example Ltd"
    assert result["contacts"][0]["campaign_id"] == campaign_id

    listed = client.get("/api/contacts", params={"campaign_id": campaign_id})
    assert listed.status_code == 200
    assert [contact["email"] for contact in listed.json()] == [
        "ada@example.com",
        "grace@example.com",
    ]


def test_import_reports_skip_reasons(client, monkeypatch):
    app_module.suppressions.add("suppressed@example.com")
    monkeypatch.setattr(
        app_module, "has_mx_record", lambda email: email != "nomx@example.com"
    )
    data = _csv_bytes(
        [
            ["Valid", "valid@example.com", "CTO", "Example", ""],
            ["Suppressed", "suppressed@example.com", "CTO", "Example", ""],
            ["No MX", "nomx@example.com", "CTO", "Example", ""],
            ["Missing", "", "CTO", "Example", ""],
            ["Invalid", "not-an-email", "CTO", "Example", ""],
        ]
    )

    result = _import_file(client, data).json()

    assert result["imported"] == 1
    assert result["skipped"] == 4
    assert result["reasons"] == {
        "invalid_format": 1,
        "bad_mx": 1,
        "suppressed": 1,
        "missing_email": 1,
    }
    assert [contact["email"] for contact in result["contacts"]] == ["valid@example.com"]


def test_import_dedupes(client):
    data = _csv_bytes(
        [
            ["Ada", "ada@example.com", "CTO", "Example", ""],
            ["Ada again", "ADA@example.com", "CTO", "Example", ""],
        ]
    )

    first = _import_file(client, data).json()
    assert first["imported"] == 1
    assert first["reasons"] == {"duplicate": 1}

    second = _import_file(client, data).json()
    assert second["imported"] == 0
    assert second["skipped"] == 2
    assert second["reasons"] == {"duplicate": 2}


def test_import_dedupes_valid_csv_all_duplicate(client):
    rows = [
        [f"User {number}", f"user{number}@example.com", "CTO", "Example", ""]
        for number in range(1, 6)
    ]
    data = _csv_bytes(rows)

    first = _import_file(client, data).json()
    assert first["imported"] == 5
    assert first["skipped"] == 0
    assert first["reasons"] == {}

    second = _import_file(client, data).json()
    assert second["imported"] == 0
    assert second["skipped"] == 5
    assert second["reasons"] == {"duplicate": 5}


def test_import_requires_one_source(client):
    empty = client.post("/api/contacts/import")
    assert empty.status_code == 400
    assert "exactly one source" in empty.json()["detail"]

    both = client.post(
        "/api/contacts/import",
        data={"sheet_url": "https://docs.google.com/spreadsheets/d/abc123"},
        files={"file": ("contacts.csv", _csv_bytes([]), "text/csv")},
    )
    assert both.status_code == 400
    assert "exactly one source" in both.json()["detail"]


def test_phone_columns_excluded(client, tmp_path):
    headers = DEFAULT_HEADERS + ["Mobile"]
    data = _csv_bytes(
        [["Ada", "ada@example.com", "CTO", "Example", "555-0100", "555-0200"]],
        headers=headers,
    )

    parsed = sheets.parse_csv_bytes(data)
    assert parsed and "phone" not in parsed[0]

    result = _import_file(client, data).json()
    assert len(result["contacts"]) == 1
    assert "phone" not in result["contacts"][0]
    assert "555-0100" not in result["contacts"][0].values()
    assert "555-0200" not in result["contacts"][0].values()

    stored = (tmp_path / "contacts.csv").read_text(encoding="utf-8")
    assert "555-0100" not in stored and "555-0200" not in stored

    listed = client.get("/api/contacts").json()
    assert "phone" not in listed[0]


def test_import_csv_malformed_returns_400(client):
    malformed = b'First Name,Business Email\n"Ada,ada@example.com\n'

    response = _import_file(client, malformed)

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Could not read CSV:")
    assert "unexpected end of data" in detail


def test_import_unknown_campaign_returns_404(client):
    response = _import_file(
        client,
        _csv_bytes([["Ada", "ada@example.com", "CTO", "Example", ""]]),
        campaign_id="cmp_missing",
    )

    assert response.status_code == 404
    assert "Campaign not found" in response.json()["detail"]


def test_list_contacts_paginates(client):
    data = _csv_bytes(
        [[f"User {number}", f"user{number}@example.com", "", "", ""] for number in range(1, 6)]
    )
    assert _import_file(client, data).json()["imported"] == 5

    first = client.get("/api/contacts", params={"limit": 2, "offset": 0}).json()
    second = client.get("/api/contacts", params={"limit": 2, "offset": 2}).json()
    third = client.get("/api/contacts", params={"limit": 2, "offset": 4}).json()
    beyond = client.get("/api/contacts", params={"limit": 2, "offset": 9}).json()

    assert [contact["email"] for contact in first] == [
        "user1@example.com",
        "user2@example.com",
    ]
    assert [contact["email"] for contact in second] == [
        "user3@example.com",
        "user4@example.com",
    ]
    assert [contact["email"] for contact in third] == ["user5@example.com"]
    assert beyond == []


def test_list_contacts_filters_by_campaign(client):
    first_campaign = _create_campaign(client, "First")
    second_campaign = _create_campaign(client, "Second")

    for campaign_id, email in (
        (first_campaign, "first@example.com"),
        (second_campaign, "second@example.com"),
    ):
        response = _import_file(
            client,
            _csv_bytes([["Lead", email, "CTO", "Example", ""]]),
            campaign_id=campaign_id,
        )
        assert response.json()["imported"] == 1

    first = client.get("/api/contacts", params={"campaign_id": first_campaign}).json()
    second = client.get(
        "/api/contacts", params={"campaign_id": second_campaign}
    ).json()

    assert [contact["email"] for contact in first] == ["first@example.com"]
    assert first[0]["campaign_id"] == first_campaign
    assert [contact["email"] for contact in second] == ["second@example.com"]
    assert second[0]["campaign_id"] == second_campaign

    missing = client.get("/api/contacts", params={"campaign_id": "cmp_missing"})
    assert missing.status_code == 404


def test_csv_and_sheet_use_same_mapping():
    headers = ["Full Name", "Work Email", "Job Title", "Company", "Mobile"]
    row = ["Ada Lovelace", "ada@example.com", "CTO", "Acme", "555-0100"]
    csv_rows = sheets.parse_csv_bytes(_csv_bytes([row], headers=headers))
    sheet_rows, warnings = sheets.map_table_rows(
        {"headers": headers, "data_rows": [row], "has_header": True},
        sheets.auto_map_headers(headers),
    )

    assert csv_rows == sheet_rows
    assert warnings == []
    assert csv_rows[0]["first_name"] == "Ada"
    assert csv_rows[0]["business_email"] == "ada@example.com"
    assert csv_rows[0]["position"] == "CTO"
    assert csv_rows[0]["company_name"] == "Acme"
    assert "phone" not in csv_rows[0]
