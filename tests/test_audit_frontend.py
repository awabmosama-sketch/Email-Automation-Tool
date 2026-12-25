import re
from pathlib import Path

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


def _read(name: str) -> str:
    return (FRONTEND / name).read_text(encoding="utf-8")


def test_settings_account_is_populated_by_the_console():
    assert 'id="settings-account"' in _read("campaigns.html")
    assert "settings-account" in _read("campaigns.js")


def test_login_only_shows_string_error_details():
    assert 'typeof data.detail === "string"' in _read("login.js")


def test_css_classes_removed_in_audit_stay_gone_from_markup_and_scripts():
    removed = ["count-cell", "count-strip", "smtp-switch", "section-bar", "docs-block", "report-tabs"]
    css = _read("styles.css") + _read("campaigns.css")
    code = "".join(_read(f) for f in ("campaigns.html", "campaigns.js", "app.js", "index.html"))
    for name in removed:
        assert not re.search(rf"\.{name}\b", css), name
        assert name not in code, name


def test_frontend_api_calls_target_existing_routes():
    from backend.app import app

    paths = {getattr(r, "path", "") for r in app.routes}
    pattern = re.compile(r"""api\(\s*["'`](/(?:api|pitch)/[^"'`?$]*)""")
    for name in ("campaigns.js", "app.js"):
        for path in pattern.findall(_read(name)):
            path = path.rstrip("/")
            assert any(
                p == path or p.startswith(path + "/") or path.startswith(p.split("{")[0].rstrip("/") + "/")
                for p in paths
            ), f"{name}: {path}"
