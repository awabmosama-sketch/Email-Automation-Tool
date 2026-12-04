"""Unhandled-exception friendly body, and preservation of existing error shapes."""

import logging
import re

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend import app as app_module
from backend import config, outreach, preflight, sheets
from backend.credential_crypto import CredentialDecryptError


@pytest.fixture(scope="module")
def _error_routes():
    routes_before = list(app_module.app.router.routes)

    @app_module.app.get("/__test__/unhandled")
    def _raise_unhandled():
        raise RuntimeError("kaboom")

    @app_module.app.get("/__test__/http-error")
    def _raise_http_error():
        raise HTTPException(status_code=400, detail="Validation failed.")

    @app_module.app.get("/__test__/outreach-error")
    def _raise_outreach_error():
        raise outreach.OutreachError("Outreach failed.", 409)

    @app_module.app.get("/__test__/sheets-error")
    def _raise_sheets_error():
        raise sheets.SheetsError("Sheet failed.")

    try:
        yield
    finally:
        app_module.app.router.routes[:] = routes_before
        app_module.app.openapi_schema = None


@pytest.fixture
def client(_error_routes, monkeypatch, tmp_path):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    monkeypatch.setattr(app_module.database, "is_configured", lambda: False)
    monkeypatch.setattr(
        app_module.config, "SUPPRESSIONS_FILE", tmp_path / "suppressions.csv"
    )
    monkeypatch.setattr(app_module, "_rate_buckets", {})
    # Starlette re-raises after the catch-all handler sends its response, so the
    # test client must not re-raise server exceptions.
    return TestClient(app_module.app, raise_server_exceptions=False)


def test_unhandled_exception_returns_friendly_body(client):
    response = client.get("/__test__/unhandled")

    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"error", "reference", "next_step"}
    assert body["error"] == "Something went wrong. No email was delivered."
    assert re.fullmatch(r"[0-9a-f]{8}", body["reference"])
    assert body["next_step"] == "Check the readiness panel, then retry."


def test_unhandled_exception_reference_is_logged(client, caplog):
    with caplog.at_level(logging.ERROR):
        response = client.get("/__test__/unhandled")

    reference = response.json()["reference"]
    assert f"unhandled_error ref={reference}" in caplog.text
    assert "path=/__test__/unhandled" in caplog.text
    assert "kaboom" in caplog.text


def test_http_exception_body_unchanged(client):
    """Pre-T8 shape: HTTPException is handled by FastAPI as {"detail": "..."}."""

    response = client.get("/__test__/http-error")

    assert response.status_code == 400
    body = response.json()
    assert body == {"detail": "Validation failed."}
    assert not ({"error", "reference", "next_step"} & body.keys())


def test_outreach_error_body_unchanged(client):
    """Pre-T8 shape: {"detail": exc.message} at exc.status_code."""

    response = client.get("/__test__/outreach-error")

    assert response.status_code == 409
    assert response.json() == {"detail": "Outreach failed."}


def test_sheets_error_body_unchanged(client):
    """Pre-T8 shape: {"detail": str(exc)} at 422."""

    response = client.get("/__test__/sheets-error")

    assert response.status_code == 422
    assert response.json() == {"detail": "Sheet failed."}


def test_config_error_body_unchanged(client, monkeypatch):
    """Pre-T8 shape for this route: /api/pitch/send converts ConfigError to
    HTTPException(400) -> {"detail": "<message>"}.

    There is no app-level ConfigError exception handler; the route-level
    conversion is the behaviour T8 must leave untouched.
    """

    def fail_validation(sender):
        raise config.ConfigError("From domain mismatch.")

    monkeypatch.setattr(app_module.config, "validate_sender", fail_validation)

    response = client.post(
        "/api/pitch/send",
        json={
            "recipient_email": "ada@example.com",
            "subject": "Hello",
            "body": "Hello there.",
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "From domain mismatch."}


def test_credential_decrypt_error_body_unchanged(client, monkeypatch):
    """Pre-T8 shape for this route: /api/preflight catches CredentialDecryptError
    and returns HTTP 200 with ``{"blocked": True, "checks": [{"id":
    "sender_credentials", "severity": "block", ...}], ...}``.

    There is no app-level CredentialDecryptError exception handler; the route
    handles it in-place. The response must stay a readiness summary, not an
    error body.
    """

    def fail_decrypt(sender_id):
        raise CredentialDecryptError(sender_id)

    monkeypatch.setattr(app_module.outreach, "get_sender", fail_decrypt)
    monkeypatch.setattr(app_module, "load_contacts", lambda: [])
    monkeypatch.setattr(
        preflight.deliverability,
        "check_domain",
        lambda *args, **kwargs: {
            "spf": {"status": "pass"},
            "dkim": {"status": "pass"},
            "dmarc": {"status": "pass", "policy": "reject"},
        },
    )

    response = client.get("/api/preflight", params={"sender_id": "snd_test"})

    assert response.status_code == 200
    body = response.json()
    assert "error" not in body
    assert "reference" not in body
    assert "next_step" not in body
    check = next(
        item for item in body["checks"] if item["id"] == "sender_credentials"
    )
    assert check["severity"] == "block"
    assert body["blocked"] is True


def test_friendly_error_response_model_documented():
    model = app_module.FriendlyErrorResponse

    assert set(model.model_fields) == {"error", "reference", "next_step"}
    assert set(model.model_json_schema()["properties"]) == {
        "error",
        "reference",
        "next_step",
    }
