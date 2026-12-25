from backend import sender, sheets, unsubscribe


def test_unsubscribe_non_ascii_token_is_rejected_not_raised():
    assert unsubscribe.verify_token("café.sig") is None
    assert unsubscribe.verify_token("abc.sïg") is None


def test_unsubscribe_roundtrip_still_works():
    token = unsubscribe.create_token("Person@Example.com")
    assert unsubscribe.verify_token(token) == "person@example.com"


def test_subject_newlines_are_collapsed():
    msg = sender._message_from_settings(
        {"user": "me@example.com"},
        "to@example.com",
        "Hello\r\nBcc: evil@example.com",
        "<p>hi</p>",
        "hi",
        None,
        None,
    )
    assert "\n" not in msg["Subject"]
    assert msg["Subject"] == "Hello Bcc: evil@example.com"
    assert msg["Bcc"] is None


def test_fetch_table_uses_minted_token_not_client_email(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        sheets, "_service_account_info", lambda: {"client_email": "sa@proj.iam.gserviceaccount.com"}
    )
    monkeypatch.setattr(sheets, "_service_account_token", lambda info: "minted-token")

    def fake_sheet_info(spreadsheet_id, **kwargs):
        seen.update(kwargs)
        return {"values": [["email"], ["a@example.com"]], "gid": "0", "tab": "Sheet1"}

    monkeypatch.setattr(sheets, "_sheet_info", fake_sheet_info)
    sheets.fetch_table(
        "https://docs.google.com/spreadsheets/d/" + "a" * 44 + "/edit#gid=0",
        sheet_tab="Sheet1",
    )
    assert seen["bearer_token"] == "minted-token"


def test_mark_recipient_enforces_campaign_id(monkeypatch):
    import pytest

    from backend import outreach
    from tests.test_reply_tracking_v2 import _base_state, _recipient, _wire_memory

    state = _base_state(recipients=[_recipient()])
    _wire_memory(monkeypatch, state)

    with pytest.raises(outreach.OutreachError) as exc:
        outreach.mark_recipient("rcp_1", "bounced", "cmp_other")
    assert exc.value.status_code == 404
    assert state["recipients"][0]["status"] == "awaiting_followup"

    assert outreach.mark_recipient("rcp_1", "bounced", "cmp_1")["ok"] is True
    assert state["recipients"][0]["status"] == "bounced"
