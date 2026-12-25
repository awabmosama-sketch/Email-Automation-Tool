"""Console is the home page; the Composer lives at /composer."""

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app_module.config, "auth_enabled", lambda: False)
    return TestClient(app_module.app)

def test_root_redirects_to_console_and_composer_is_served(client):
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 307
    assert root.headers["location"] == "/campaigns"

    composer = client.get("/composer")
    assert composer.status_code == 200
    assert "Create an email" in composer.text
    assert 'href="/campaigns"' in composer.text
    assert 'href="/campaigns?page=dashboard"' in composer.text
    assert 'href="/campaigns?page=campaigns"' in composer.text
    assert 'href="/campaigns?page=contacts"' in composer.text
    assert 'href="/campaigns?page=settings"' in composer.text
    assert client.get("/composer/").status_code == 200

    console = client.get("/campaigns")
    assert 'href="/composer"' in console.text

