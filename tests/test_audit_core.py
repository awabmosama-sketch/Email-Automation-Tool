import importlib

import pytest
from fastapi.testclient import TestClient

from backend import config


def test_bad_daily_limit_does_not_crash_config(monkeypatch):
    monkeypatch.setenv("DAILY_LIMIT", "not-a-number")
    try:
        assert importlib.reload(config).DAILY_LIMIT == 15
        monkeypatch.setenv("DAILY_LIMIT", "3")
        assert importlib.reload(config).DAILY_LIMIT == 15
        monkeypatch.setenv("DAILY_LIMIT", "30")
        assert importlib.reload(config).DAILY_LIMIT == 30
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_env_int_tolerates_garbage_pool_size(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "abc")
    assert config._env_int("DB_POOL_SIZE", 4, minimum=1) == 4
    monkeypatch.setenv("DB_POOL_SIZE", "0")
    assert config._env_int("DB_POOL_SIZE", 4, minimum=1) == 1


def _authed_app(monkeypatch):
    from backend import app as app_module

    monkeypatch.setattr(config, "APP_EMAIL", "a@b.co")
    monkeypatch.setattr(config, "APP_PASSWORD", "pw")
    monkeypatch.setattr(config, "QUEUE_TICK_SECRET", "s3cret")
    monkeypatch.setattr(config, "auth_enabled", lambda: True)
    return app_module


@pytest.mark.parametrize("path", ["/api/queue/tick", "/api/replies/tick", "/api/replies/check"])
def test_scheduler_endpoints_require_secret_or_session(monkeypatch, path):
    app_module = _authed_app(monkeypatch)
    client = TestClient(app_module.app)
    assert client.post(path).status_code == 401
    assert client.post(path, headers={"x-queue-secret": "wrong"}).status_code == 401


def test_login_next_rejects_backslash_redirect(monkeypatch):
    app_module = _authed_app(monkeypatch)
    monkeypatch.setattr(app_module, "_session_email", lambda request: "a@b.co")
    client = TestClient(app_module.app)
    for bad in ["/\\evil.com", "//evil.com", "https://evil.com"]:
        resp = client.get("/login", params={"next": bad}, follow_redirects=False)
        assert resp.headers["location"] == "/"
    resp = client.get("/login", params={"next": "/campaigns"}, follow_redirects=False)
    assert resp.headers["location"] == "/campaigns"
