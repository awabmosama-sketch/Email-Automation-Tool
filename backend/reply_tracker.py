"""IMAP reply and bounce detection for campaign recipients.

The IMAP client is injectable: tests monkeypatch ``fetch_messages`` (not
``_imap_fetch``) to feed fake message dicts without a live server.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import socket
import ssl
import threading
from datetime import timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from . import outreach, pitch_ledger

logger = logging.getLogger("email-automation.reply-tracker")

IMAP_TIMEOUT_SECONDS = 30
AUTO_REPLY_SUBJECT_PREFIXES = (
    "automatic reply",
    "auto-reply",
    "autoreply",
    "out of office",
    "out-of-office",
    "ooo:",
)

# One lock per sender: two worker ticks in this process cannot fetch from the
# same mailbox at once. A multi-process deployment needs a single poller (the
# worker, or one cron caller) because this lock is process-local.
_sender_locks: dict[str, threading.Lock] = {}
_sender_locks_guard = threading.Lock()


class ImapAuthError(Exception):
    """The mailbox rejected the login (bad password or a plan restriction)."""


class ImapConnectionError(Exception):
    """The host could not be reached or TLS/STARTTLS failed."""


class ImapProtocolError(Exception):
    """The server answered, but the IMAP exchange was malformed or refused."""


# ---------------------------------------------------------------------------
# IMAP transport
# ---------------------------------------------------------------------------


def _error_text(error: BaseException) -> str:
    """Returns the server's verbatim reason, without a b'...' wrapper."""
    raw = error.args[0] if error.args else error
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw)
    return text.strip() or str(error).strip() or error.__class__.__name__


def _decode_header(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except (UnicodeDecodeError, LookupError, ValueError):
        return str(value).strip()


def _collapse(text: str, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _plain_text_body(message: email.message.Message) -> str:
    parts = message.walk() if message.is_multipart() else [message]
    for part in parts:
        if part.get_content_type() != "text/plain":
            continue
        if "attachment" in str(part.get("Content-Disposition") or "").lower():
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            return _collapse(payload.decode(charset, "replace"))
        except LookupError:
            return _collapse(payload.decode("utf-8", "replace"))
    return ""


def _delivery_status_text(message: email.message.Message) -> str:
    for part in message.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        payload = part.get_payload()
        if isinstance(payload, list):
            return "\n".join(item.as_string() for item in payload)
        return str(payload or "")
    return ""


def _parse_message(uid: int, raw: bytes) -> dict[str, Any]:
    message = email.message_from_bytes(raw)
    from_addr = parseaddr(_decode_header(message.get("From")))[1].strip().lower()
    subject = _decode_header(message.get("Subject"))
    content_type = (message.get_content_type() or "").lower()
    report_type = str(message.get_param("report-type") or "").strip().lower()
    delivery_status = _delivery_status_text(message)

    is_bounce = (
        content_type == "multipart/report" and report_type == "delivery-status"
    ) or from_addr.startswith("postmaster@")

    failed_recipient = ""
    match = re.search(
        r"(?:Final|Original)-Recipient:\s*(?:rfc822|utf-8)?\s*;\s*<?([^>\s;]+@[^>\s;]+)",
        delivery_status,
        re.IGNORECASE,
    )
    if match:
        failed_recipient = match.group(1).strip().lower()
    elif is_bounce:
        # Some NDRs only mention the address in the human-readable body.
        body = _plain_text_body(message)
        email_match = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", body)
        if email_match:
            failed_recipient = email_match.group(0).strip().lower()

    bounce_reason = ""
    diagnostic = re.search(
        r"^Diagnostic-Code:\s*([^\r\n]+)", delivery_status, re.IGNORECASE | re.MULTILINE
    )
    if diagnostic:
        bounce_reason = diagnostic.group(1).strip()
    elif is_bounce:
        bounce_reason = "unparseable NDR"

    auto_submitted = _decode_header(message.get("Auto-Submitted")).lower()
    precedence = _decode_header(message.get("Precedence")).lower()
    subject_lower = subject.lower()
    is_auto_reply = (
        auto_submitted in {"auto-replied", "auto-generated"}
        or any(subject_lower.startswith(prefix) for prefix in AUTO_REPLY_SUBJECT_PREFIXES)
        or "auto" in precedence
    )

    received_at = ""
    try:
        parsed = parsedate_to_datetime(str(message.get("Date") or ""))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        received_at = outreach._iso(parsed)
    except (TypeError, ValueError, OverflowError):
        received_at = outreach._iso()

    return {
        "uid": uid,
        "message_id": _decode_header(message.get("Message-ID")),
        "in_reply_to": _decode_header(message.get("In-Reply-To")),
        "references": _decode_header(message.get("References")),
        "from_addr": from_addr,
        "subject": subject,
        "received_at": received_at,
        "body_snippet": _plain_text_body(message),
        "is_auto_reply": is_auto_reply,
        "is_bounce": is_bounce,
        "bounce_failed_recipient": failed_recipient,
        "bounce_reason": bounce_reason,
    }


def _imap_fetch(sender: dict, since_uid: int | None) -> list[dict]:
    """Real IMAP implementation. Tests should monkeypatch fetch_messages()."""
    account = outreach.imap_config(sender)
    if not account["host"]:
        raise ImapConnectionError("IMAP host is not configured for this sender.")
    if not account["username"] or not account["password"]:
        raise ImapAuthError("IMAP username or password is not configured.")

    client: imaplib.IMAP4 | None = None
    try:
        try:
            if account["security"] == "ssl":
                client = imaplib.IMAP4_SSL(
                    account["host"], account["port"], timeout=IMAP_TIMEOUT_SECONDS
                )
            else:
                client = imaplib.IMAP4(
                    account["host"], account["port"], timeout=IMAP_TIMEOUT_SECONDS
                )
                if account["security"] == "starttls":
                    client.starttls()
        except (OSError, ssl.SSLError, socket.timeout) as error:
            raise ImapConnectionError(_error_text(error)) from error
        except imaplib.IMAP4.error as error:
            raise ImapConnectionError(_error_text(error)) from error

        try:
            client.login(account["username"], account["password"])
        except imaplib.IMAP4.error as error:
            # Zoho Free rejects login here with "feature not available for your
            # account". Preserve the server text verbatim for the UI.
            raise ImapAuthError(_error_text(error)) from error
        except (OSError, ssl.SSLError, socket.timeout) as error:
            raise ImapConnectionError(_error_text(error)) from error

        try:
            status, _ = client.select("INBOX", readonly=True)
            if status != "OK":
                raise ImapProtocolError("INBOX could not be selected.")
            if since_uid is None:
                status, data = client.uid("search", None, "ALL")
            else:
                status, data = client.uid(
                    "search", None, f"UID {int(since_uid) + 1}:*"
                )
            if status != "OK":
                raise ImapProtocolError("INBOX search failed.")
        except imaplib.IMAP4.error as error:
            raise ImapProtocolError(_error_text(error)) from error
        except (OSError, ssl.SSLError, socket.timeout) as error:
            raise ImapConnectionError(_error_text(error)) from error

        raw_uids = data[0] if data and data[0] else b""
        if isinstance(raw_uids, bytes):
            raw_uids = raw_uids.decode("ascii", "ignore")
        uids = sorted(int(token) for token in str(raw_uids).split() if token.isdigit())
        if since_uid is not None:
            uids = [uid for uid in uids if uid > int(since_uid)]
        uids = uids[-outreach.MAX_IMAP_MESSAGES_PER_POLL:]

        messages: list[dict[str, Any]] = []
        for uid in uids:
            try:
                status, fetched = client.uid("fetch", str(uid), "(BODY.PEEK[])")
            except imaplib.IMAP4.error as error:
                raise ImapProtocolError(_error_text(error)) from error
            if status != "OK":
                raise ImapProtocolError(f"Could not fetch UID {uid}.")
            raw = None
            for item in fetched or []:
                if isinstance(item, tuple) and len(item) >= 2:
                    raw = item[1]
                    break
            if raw:
                messages.append(_parse_message(uid, raw))
        return messages
    finally:
        if client is not None:
            try:
                client.close()
            except (imaplib.IMAP4.error, OSError):
                pass
            try:
                client.logout()
            except (imaplib.IMAP4.error, OSError):
                pass


def fetch_messages(sender: dict, since_uid: int | None) -> list[dict]:
    """Thin wrapper around _imap_fetch; tests monkeypatch this function."""
    return _imap_fetch(sender, since_uid)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def _lock_for(sender_id: str) -> threading.Lock:
    with _sender_locks_guard:
        return _sender_locks.setdefault(sender_id, threading.Lock())


def _tokens(value: Any) -> list[str]:
    return [token for token in str(value or "").replace(",", " ").split() if token]


def _recipients_for_sender(
    state: dict[str, Any], sender: dict[str, Any]
) -> list[dict[str, Any]]:
    sender_id = sender.get("id")
    campaign_ids = {
        campaign.get("id")
        for campaign in state["campaigns"]
        if campaign.get("sender_id") == sender_id
    }
    return [
        recipient
        for recipient in state["recipients"]
        if recipient.get("sender_id") == sender_id
        or recipient.get("campaign_id") in campaign_ids
    ]


def _match_by_threading(
    recipients: list[dict[str, Any]], message: dict[str, Any]
) -> dict[str, Any] | None:
    candidates = set(_tokens(message.get("in_reply_to")))
    references = _tokens(message.get("references"))
    if not candidates and references:
        candidates.add(references[0])
    if not candidates:
        return None
    for recipient in recipients:
        message_id = recipient.get("message_id")
        thread = recipient.get("thread_references") or []
        if message_id and message_id in candidates:
            return recipient
        if any(reference in candidates for reference in thread):
            return recipient
    return None


def _match_by_sender_fallback(
    recipients: list[dict[str, Any]], message: dict[str, Any]
) -> dict[str, Any] | None:
    from_addr = str(message.get("from_addr") or "").strip().lower()
    subject = str(message.get("subject") or "").strip().lower()
    received_at = outreach._parse_dt(message.get("received_at"))
    if not from_addr or not subject.startswith("re:") or not received_at:
        return None
    for recipient in recipients:
        sent_at = outreach._parse_dt(recipient.get("sent_at"))
        if (
            (recipient.get("email") or "").strip().lower() == from_addr
            and sent_at
            and received_at > sent_at
        ):
            return recipient
    return None


def _match_bounce_recipient(
    recipients: list[dict[str, Any]], failed_email: str
) -> dict[str, Any] | None:
    target = (failed_email or "").strip().lower()
    if not target:
        return None
    matches = [
        recipient
        for recipient in recipients
        if (recipient.get("email") or "").strip().lower() == target
        and recipient.get("status") != outreach.REPLIED_STATUS
    ]
    matches.sort(key=lambda recipient: recipient.get("sent_at") or "", reverse=True)
    return matches[0] if matches else None


def _apply_message(
    state: dict[str, Any],
    sender: dict[str, Any],
    recipients: list[dict[str, Any]],
    message: dict[str, Any],
    now,
) -> str:
    now_iso = outreach._iso(now)
    if message.get("is_bounce"):
        reason = str(message.get("bounce_reason") or "").strip() or "unparseable NDR"
        recipient = _match_bounce_recipient(
            recipients, str(message.get("bounce_failed_recipient") or "")
        )
        if not recipient:
            return "unrelated"
        recipient["status"] = "bounced"
        recipient["bounce_reason"] = reason
        recipient["sequence_complete"] = True
        recipient["next_followup_at"] = None
        recipient["updated_at"] = now_iso
        campaign = outreach._find(
            state["campaigns"], recipient.get("campaign_id", "")
        )
        # Keep the global ledger current: future campaigns that reach this
        # address see that it already bounced instead of pitching it again.
        pitch_ledger.mark_status(
            recipient.get("email", ""), "bounced", state=state
        )
        outreach._add_event(
            state, campaign, recipient, "bounced", f"Bounced: {reason}", now
        )
        return "bounced"

    recipient = _match_by_threading(recipients, message) or _match_by_sender_fallback(
        recipients, message
    )
    if not recipient:
        return "unrelated"

    received_at = str(message.get("received_at") or "").strip() or now_iso
    recipient["reply_message_id"] = str(message.get("message_id") or "").strip()
    recipient["reply_snippet"] = _collapse(str(message.get("body_snippet") or ""))
    recipient["updated_at"] = now_iso
    campaign = outreach._find(state["campaigns"], recipient.get("campaign_id", ""))

    if message.get("is_auto_reply"):
        # An out-of-office reply is not a real reply: record it for visibility
        # but leave status and the follow-up schedule alone.
        recipient["reply_kind"] = "auto_reply"
        outreach._add_event(
            state,
            campaign,
            recipient,
            "auto_reply",
            f"Auto-reply: {message.get('subject') or ''}",
            now,
        )
        return "auto_reply"

    recipient["reply_kind"] = "human"
    recipient["replied_at"] = received_at
    recipient["status"] = outreach.REPLIED_STATUS
    recipient["sequence_complete"] = True
    recipient["next_followup_at"] = None
    recipient["sequence_stop_reason"] = "Follow-up sequence stopped: reply detected."
    pitch_ledger.mark_status(recipient.get("email", ""), "replied", state=state)
    outreach._add_event(
        state,
        campaign,
        recipient,
        "replied",
        f"Replied: {message.get('subject') or ''}",
        now,
    )
    return "replied"


def _apply_messages(sender_id: str, messages: list[dict]) -> dict[str, int]:
    now = outreach._now()

    def mutator(state: dict[str, Any]) -> dict[str, int]:
        counts = {
            "processed": 0,
            "replied": 0,
            "auto_reply": 0,
            "bounced": 0,
            "unrelated": 0,
            "duplicates": 0,
            "errors": 0,
        }
        sender = outreach._find(state["senders"], sender_id)
        if not sender:
            return counts
        processed = [
            str(item) for item in (sender.get("imap_processed_ids") or [])
        ]
        processed_set = set(processed)
        highest_uid = int(sender.get("last_imap_uid") or 0)
        recipients = _recipients_for_sender(state, sender)

        for message in messages:
            uid = int(message.get("uid") or 0)
            highest_uid = max(highest_uid, uid)
            message_id = str(message.get("message_id") or "").strip()
            if not message_id:
                message_id = f"<imap-uid-{uid}>"
            if message_id in processed_set:
                counts["duplicates"] += 1
                continue
            processed.append(message_id)
            processed_set.add(message_id)
            counts["processed"] += 1
            try:
                outcome = _apply_message(state, sender, recipients, message, now)
            except Exception:
                logger.exception(
                    "Could not process IMAP message %s for sender %s",
                    message_id,
                    sender_id,
                )
                counts["errors"] += 1
                continue
            if outcome in counts:
                counts[outcome] += 1

        sender["imap_processed_ids"] = processed[-outreach.MAX_IMAP_PROCESSED_IDS:]
        sender["last_imap_uid"] = highest_uid or None
        sender["last_imap_checked_at"] = outreach._iso(now)
        sender["last_imap_error"] = None
        sender["last_imap_error_kind"] = None
        return counts

    return outreach._mutate(mutator)


def _record_error(sender_id: str, message: str, kind: str) -> None:
    now_iso = outreach._iso()

    def mutator(state: dict[str, Any]) -> None:
        sender = outreach._find(state["senders"], sender_id)
        if not sender:
            return
        sender["last_imap_checked_at"] = now_iso
        sender["last_imap_error"] = message
        sender["last_imap_error_kind"] = kind

    outreach._mutate(mutator)


def _poll_sender(sender: dict[str, Any]) -> dict[str, int]:
    sender_id = str(sender.get("id") or sender.get("email") or "")
    try:
        account = outreach.decrypt_sender_account(dict(sender))
        messages = fetch_messages(account, sender.get("last_imap_uid"))
    except ImapAuthError as error:
        text = _error_text(error)
        _record_error(sender_id, text, "auth")
        logger.warning("IMAP auth failed for sender %s: %s", sender_id, text)
        return {"processed": 0, "errors": 1}
    except ImapConnectionError as error:
        text = _error_text(error)
        _record_error(sender_id, text, "connection")
        logger.warning("IMAP connection failed for sender %s: %s", sender_id, text)
        return {"processed": 0, "errors": 1}
    except ImapProtocolError as error:
        text = _error_text(error)
        _record_error(sender_id, text, "protocol")
        logger.warning("IMAP protocol error for sender %s: %s", sender_id, text)
        return {"processed": 0, "errors": 1}
    except Exception as error:  # noqa: BLE001 - a bad sender must not stop the poll
        logger.exception("Unexpected IMAP failure for sender %s", sender_id)
        _record_error(
            sender_id,
            f"Unexpected IMAP failure: {error.__class__.__name__}",
            "protocol",
        )
        return {"processed": 0, "errors": 1}

    try:
        return _apply_messages(sender_id, messages)
    except Exception:  # noqa: BLE001 - state write failure is per-sender
        logger.exception("Could not apply IMAP messages for sender %s", sender_id)
        _record_error(sender_id, "Could not save IMAP reply state.", "protocol")
        return {"processed": 0, "errors": 1}


def imap_poll_once() -> dict[str, Any]:
    """Polls every IMAP-enabled sender once and applies replies/bounces."""
    outreach._assert_queue_backend()
    state = outreach.load_state()
    senders = [sender for sender in state["senders"] if sender.get("imap_enabled")]
    results: dict[str, dict[str, int]] = {}
    for sender in senders:
        sender_id = str(sender.get("id") or sender.get("email") or "")
        lock = _lock_for(sender_id)
        if not lock.acquire(blocking=False):
            results[sender_id] = {"processed": 0, "errors": 1, "skipped": 1}
            continue
        try:
            results[sender_id] = _poll_sender(sender)
        finally:
            lock.release()
    return {
        "senders": results,
        "processed": sum(result.get("processed", 0) for result in results.values()),
    }


def test_sender_imap(sender: dict[str, Any]) -> dict[str, Any]:
    """Runs one fetch for the Test IMAP button and never raises."""
    try:
        messages = fetch_messages(sender, None)
    except ImapAuthError as error:
        return {
            "ok": False,
            "error": _error_text(error),
            "error_kind": "auth",
            "message_count": 0,
        }
    except ImapConnectionError as error:
        return {
            "ok": False,
            "error": _error_text(error),
            "error_kind": "connection",
            "message_count": 0,
        }
    except ImapProtocolError as error:
        return {
            "ok": False,
            "error": _error_text(error),
            "error_kind": "protocol",
            "message_count": 0,
        }
    except Exception as error:  # noqa: BLE001 - the endpoint reports, never crashes
        logger.exception("Unexpected IMAP test failure")
        return {
            "ok": False,
            "error": f"Unexpected IMAP failure: {error.__class__.__name__}",
            "error_kind": "protocol",
            "message_count": 0,
        }
    return {
        "ok": True,
        "error": None,
        "error_kind": None,
        "message_count": len(messages),
    }
