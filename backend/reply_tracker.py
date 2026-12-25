"""Reply and bounce detection orchestrator (IMAP IDLE, Gmail push, polling safety net).

The IMAP transport is injectable: tests monkeypatch ``fetch_messages`` (not
``_imap_fetch``) to feed fake message dicts without a live server.
All reply matching, deduplication, and durable cancellation go through
``reply_processor.apply_messages``.
"""

from __future__ import annotations

import email
import imaplib
import logging
import re
import socket
import ssl
import threading
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from . import config, gmail_watcher, outreach, reply_processor
from .imap_idle_watcher import ImapIdleManager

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

# One lock per sender: two worker ticks (or an IDLE push + poll tick) in this
# process cannot fetch from the same mailbox at once.
_sender_locks: dict[str, threading.Lock] = {}
_sender_locks_guard = threading.Lock()


class ImapAuthError(Exception):
    """The mailbox rejected the login (bad password or a plan restriction)."""


class ImapConnectionError(Exception):
    """The host could not be reached or TLS/STARTTLS failed."""


class ImapProtocolError(Exception):
    """The server answered, but the IMAP exchange was malformed or refused."""


# ---------------------------------------------------------------------------
# Message parsing (shared by IMAP and Gmail API)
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


def parse_raw_message(uid: int, raw: bytes) -> dict[str, Any]:
    """Parses RFC 5322 raw bytes into the normalized message dict."""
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
        for email_match in re.finditer(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", body):
            candidate = email_match.group(0).strip().lower()
            if candidate == from_addr or candidate.split("@", 1)[0] in {
                "mailer-daemon",
                "postmaster",
            }:
                continue
            failed_recipient = candidate
            break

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
        auto_submitted.split(";", 1)[0].strip() in {"auto-replied", "auto-generated"}
        or any(subject_lower.startswith(prefix) for prefix in AUTO_REPLY_SUBJECT_PREFIXES)
        or "auto" in precedence
        or precedence in {"bulk", "junk"}
        or bool(message.get("X-Autoreply") or message.get("X-Autorespond"))
    )

    received_at = ""
    try:
        parsed = parsedate_to_datetime(str(message.get("Date") or ""))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        received_at = outreach._iso(parsed)
    except (TypeError, ValueError, OverflowError):
        received_at = outreach._iso()

    thread_index = _decode_header(
        message.get("Thread-Index") or message.get("X-Conversation-Index")
    )

    return {
        "uid": uid,
        "message_id": _decode_header(message.get("Message-ID")),
        "in_reply_to": _decode_header(message.get("In-Reply-To")),
        "references": _decode_header(message.get("References")),
        "thread_index": thread_index,
        "from_addr": from_addr,
        "subject": subject,
        "received_at": received_at,
        "body_snippet": _plain_text_body(message),
        "is_auto_reply": is_auto_reply,
        "is_bounce": is_bounce,
        "bounce_failed_recipient": failed_recipient,
        "bounce_reason": bounce_reason,
    }


# Backwards-compatible alias for existing callers/tests.
_parse_message = parse_raw_message


# ---------------------------------------------------------------------------
# IMAP transport
# ---------------------------------------------------------------------------


SPAM_FOLDER = "\\Junk"
SPAM_FOLDER_NAMES = (
    "[gmail]/spam",
    "spam",
    "junk",
    "junk e-mail",
    "junk email",
    "bulk mail",
)
_LIST_LINE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>[^"]*)"|NIL)\s+(?P<name>.+)$')


def _quote_mailbox(name: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./-]+", name):
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _find_spam_folder(client: imaplib.IMAP4) -> str | None:
    """The server's Junk/Spam folder: the Junk flag first, then common names."""
    status, data = client.list()
    if status != "OK":
        return None
    by_name: dict[str, str] = {}
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        match = _LIST_LINE.match(line.strip())
        if not match:
            continue
        name = match.group("name").strip().strip(b'"').decode("utf-8", "ignore")
        if b"\\junk" in match.group("flags").lower():
            return name
        by_name[name.lower()] = name
    for candidate in SPAM_FOLDER_NAMES:
        if candidate in by_name:
            return by_name[candidate]
    return None


def _uidvalidity(client: imaplib.IMAP4) -> str | None:
    try:
        _, data = client.response("UIDVALIDITY")
    except (imaplib.IMAP4.error, OSError):
        return None
    value = data[0] if data else None
    if isinstance(value, bytes):
        value = value.decode("ascii", "ignore")
    return str(value).strip() if value else None


def _imap_fetch(
    sender: dict, since_uid: int | None, folder: str = "INBOX"
) -> list[dict]:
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
            raise ImapAuthError(_error_text(error)) from error
        except (OSError, ssl.SSLError, socket.timeout) as error:
            raise ImapConnectionError(_error_text(error)) from error

        try:
            mailbox = folder
            if folder == SPAM_FOLDER:
                mailbox = _find_spam_folder(client) or ""
                if not mailbox:
                    return []
            status, _ = client.select(_quote_mailbox(mailbox), readonly=True)
            if status != "OK":
                raise ImapProtocolError(f"{mailbox} could not be selected.")
            seen_validity = _uidvalidity(client)
            if seen_validity:
                sender["_imap_uidvalidity_seen"] = seen_validity
                known = sender.get("_imap_uidvalidity_known")
                if since_uid is not None and known and str(known) != seen_validity:
                    since_uid = None
            if since_uid is None:
                status, data = client.uid("search", None, "ALL")
            else:
                status, data = client.uid(
                    "search", None, f"UID {int(since_uid) + 1}:*"
                )
            if status != "OK":
                raise ImapProtocolError(f"{mailbox} search failed.")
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
        if since_uid is None:
            uids = uids[-outreach.MAX_IMAP_MESSAGES_PER_POLL :]
        else:
            # Oldest first: the cursor only advances over what was fetched, so a
            # backlog drains over several polls instead of being skipped.
            uids = uids[: outreach.MAX_IMAP_MESSAGES_PER_POLL]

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
                messages.append(parse_raw_message(uid, raw))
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


def _fetch_messages_for_folder(
    sender: dict, since_uid: int | None, folder: str = "INBOX"
) -> list[dict]:
    if folder == "INBOX":
        return fetch_messages(sender, since_uid)
    return _imap_fetch(sender, since_uid, folder=folder)


# ---------------------------------------------------------------------------
# Locking & backwards-compatible delegation to reply_processor
# ---------------------------------------------------------------------------


def _lock_for(sender_id: str) -> threading.Lock:
    with _sender_locks_guard:
        return _sender_locks.setdefault(sender_id, threading.Lock())


def _recipients_for_sender(
    state: dict[str, Any], sender: dict[str, Any]
) -> list[dict[str, Any]]:
    return reply_processor._recipients_for_sender(state, sender)


def _apply_message(
    state: dict[str, Any],
    sender: dict[str, Any],
    recipients: list[dict[str, Any]],
    message: dict[str, Any],
    now,
) -> str:
    return reply_processor.apply_message(state, sender, recipients, message, now)


def _apply_messages(sender_id: str, messages: list[dict]) -> dict[str, int]:
    return reply_processor.apply_messages(sender_id, messages, source="imap")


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


# ---------------------------------------------------------------------------
# Polling & IDLE callbacks
# ---------------------------------------------------------------------------


def _poll_sender(
    sender: dict[str, Any],
    *,
    folder: str = "INBOX",
    source: str = "imap",
    record_errors: bool = True,
) -> dict[str, int]:
    sender_id = str(sender.get("id") or sender.get("email") or "")

    def _record_error_if(enabled: bool, *args: Any) -> None:
        if enabled:
            _record_error(*args)

    try:
        account = outreach.decrypt_sender_account(dict(sender))
        if folder == "INBOX":
            since_uid = sender.get("last_imap_uid")
            account["_imap_uidvalidity_known"] = sender.get("imap_uidvalidity")
        else:
            cursor = (sender.get("imap_folder_cursors") or {}).get(folder) or {}
            since_uid = cursor.get("last_uid")
            account["_imap_uidvalidity_known"] = cursor.get("uidvalidity")
        messages = _fetch_messages_for_folder(account, since_uid, folder=folder)
        seen_validity = account.get("_imap_uidvalidity_seen")
    except ImapAuthError as error:
        text = _error_text(error)
        _record_error_if(record_errors, sender_id, text, "auth")
        logger.warning("IMAP auth failed for sender %s: %s", sender_id, text)
        return {"processed": 0, "errors": 1}
    except ImapConnectionError as error:
        text = _error_text(error)
        _record_error_if(record_errors, sender_id, text, "connection")
        logger.warning("IMAP connection failed for sender %s: %s", sender_id, text)
        return {"processed": 0, "errors": 1}
    except ImapProtocolError as error:
        text = _error_text(error)
        _record_error_if(record_errors, sender_id, text, "protocol")
        logger.warning("IMAP protocol error for sender %s: %s", sender_id, text)
        return {"processed": 0, "errors": 1}
    except Exception as error:  # noqa: BLE001 - a bad sender must not stop the poll
        logger.exception("Unexpected IMAP failure for sender %s", sender_id)
        _record_error_if(record_errors, 
            sender_id,
            f"Unexpected IMAP failure: {error.__class__.__name__}",
            "protocol",
        )
        return {"processed": 0, "errors": 1}

    try:
        if source == "imap" and folder == "INBOX" and not seen_validity:
            return _apply_messages(sender_id, messages)
        return reply_processor.apply_messages(
            sender_id,
            messages,
            source=source,
            update_imap_status=(folder == "INBOX"),
            folder=folder,
            uidvalidity=seen_validity,
        )
    except Exception:  # noqa: BLE001 - state write failure is per-sender
        logger.exception("Could not apply IMAP messages for sender %s", sender_id)
        _record_error_if(record_errors, sender_id, "Could not save IMAP reply state.", "protocol")
        return {"processed": 0, "errors": 1}


def _load_sender_by_id(sender_id: str) -> dict[str, Any] | None:
    state = outreach.load_state()
    return outreach._find(state["senders"], sender_id)


def poll_sender_by_id(
    sender_id: str, folder: str = "INBOX", *, source: str = "imap_idle"
) -> dict[str, int]:
    """Thread-safe single-sender fetch & process invoked by IMAP IDLE push."""
    sender = _load_sender_by_id(sender_id)
    if not sender or not sender.get("imap_enabled"):
        return {"processed": 0, "errors": 0, "skipped": 1}
    lock = _lock_for(sender_id)
    if not lock.acquire(blocking=False):
        return {"processed": 0, "errors": 0, "skipped": 1}
    try:
        return _poll_sender(sender, folder=folder, source=source)
    finally:
        lock.release()


_idle_manager = ImapIdleManager(
    on_new_mail=lambda sender_id, folder: poll_sender_by_id(
        sender_id, folder=folder, source="imap_idle"
    ),
    sender_loader=_load_sender_by_id,
)


def is_idle_active(sender_id: str) -> bool:
    return _idle_manager.is_active(sender_id)


def poll_interval_for_sender(
    sender: dict[str, Any], now: datetime | None = None
) -> int:
    """Adaptive safety-net polling interval (Part C).

    - Gmail with active push watch -> 10-15 min (default 720s).
    - IMAP with active IDLE -> ~3 min (default 180s).
    - Push/IDLE unavailable or failed -> 1-5 min fallback (default 120s).
    """
    moment = now or outreach._now()
    provider = str(sender.get("provider") or "").strip().lower()
    sender_id = str(sender.get("id") or sender.get("email") or "")
    if provider == "gmail":
        if gmail_watcher.is_push_active(sender, moment):
            return config.REPLY_POLL_GMAIL_ACTIVE_SECONDS
        return config.REPLY_POLL_FALLBACK_SECONDS
    if is_idle_active(sender_id):
        return config.REPLY_POLL_IMAP_ACTIVE_SECONDS
    return config.REPLY_POLL_FALLBACK_SECONDS


def should_poll_sender(
    sender: dict[str, Any], now: datetime | None = None
) -> bool:
    """True when the sender's safety-net poll interval has elapsed."""
    moment = now or outreach._now()
    interval = poll_interval_for_sender(sender, moment)
    last_checked = outreach._parse_dt(sender.get("last_imap_checked_at"))
    if last_checked is None:
        return True
    return (moment - last_checked).total_seconds() >= interval


def extra_poll_folders(sender: dict[str, Any]) -> list[str]:
    """Folders polled besides INBOX: configured ones, then the Junk/Spam folder."""
    folders: list[str] = []
    configured = sender.get("imap_folders")
    for name in configured if isinstance(configured, list) else []:
        name = str(name).strip()
        if name and name.upper() != "INBOX" and name not in folders:
            folders.append(name)
    folders.append(SPAM_FOLDER)
    return folders


def _poll_all_folders(sender: dict[str, Any], *, source: str = "imap") -> dict[str, int]:
    total = _poll_sender(sender, source=source)
    if total.get("errors"):
        return total
    for folder in extra_poll_folders(sender):
        # A broken Junk/extra folder is logged but never replaces the INBOX health line.
        extra = _poll_sender(sender, folder=folder, source=source, record_errors=False)
        total = {
            key: int(total.get(key, 0)) + int(extra.get(key, 0))
            for key in set(total) | set(extra)
        }
    return total


def poll_due_senders(*, force: bool = False) -> dict[str, Any]:
    """Runs the always-on polling safety net for senders due for a check."""
    outreach._assert_queue_backend()
    state = outreach.load_state()
    now = outreach._now()
    senders = [
        sender
        for sender in state["senders"]
        if sender.get("imap_enabled") or sender.get("gmail_push_enabled")
    ]
    results: dict[str, dict[str, int]] = {}
    for sender in senders:
        sender_id = str(sender.get("id") or sender.get("email") or "")
        if not force and not should_poll_sender(sender, now):
            continue
        lock = _lock_for(sender_id)
        if not lock.acquire(blocking=False):
            results[sender_id] = {"processed": 0, "errors": 1, "skipped": 1}
            continue
        try:
            # For Gmail senders with an active watch + history cursor, run the
            # same history sync first so missed Pub/Sub pushes are caught.
            provider = str(sender.get("provider") or "").strip().lower()
            if (
                provider == "gmail"
                and gmail_watcher.is_gmail_push_eligible(sender)
                and sender.get("gmail_history_id")
            ):
                gmail_res = gmail_watcher.sync_history(sender)
                if not sender.get("imap_enabled"):
                    results[sender_id] = gmail_res
                    continue
                imap_res = _poll_all_folders(sender, source="imap_poll")
                results[sender_id] = {
                    "processed": int(gmail_res.get("processed", 0))
                    + int(imap_res.get("processed", 0)),
                    "errors": int(gmail_res.get("errors", 0))
                    + int(imap_res.get("errors", 0)),
                }
                continue
            results[sender_id] = _poll_all_folders(sender)
        finally:
            _log_reply_check(sender, results.get(sender_id) or {})
            lock.release()
    return {
        "senders": results,
        "processed": sum(result.get("processed", 0) for result in results.values()),
    }


def _log_reply_check(sender: dict[str, Any], counts: dict[str, Any]) -> None:
    label = sender.get("email") or sender.get("id") or "?"
    logger.info(
        "[REPLY CHECK] sender=%s messages=%s matched=%s errors=%s",
        label,
        counts.get("seen", 0),
        counts.get("replied", 0),
        counts.get("errors", 0),
    )


def imap_poll_once() -> dict[str, Any]:
    """Polls every IMAP-enabled sender once and applies replies/bounces."""
    return poll_due_senders(force=True)


def check_replies() -> dict[str, Any]:
    """Runs one forced reply pass and summarises what it found."""
    per_sender = poll_due_senders(force=True)["senders"]
    checked = {
        key: value for key, value in per_sender.items() if not value.get("skipped")
    }
    return {
        "ok": not any(value.get("errors") for value in per_sender.values()),
        "senders_checked": len(checked),
        "senders_skipped": len(per_sender) - len(checked),
        "messages_seen": sum(int(v.get("seen", 0)) for v in checked.values()),
        "replies_matched": sum(int(v.get("replied", 0)) for v in checked.values()),
        "errors": sum(int(v.get("errors", 0)) for v in per_sender.values()),
        "senders": per_sender,
    }


def start_watchers(senders: list[dict[str, Any]] | None = None) -> None:
    """Starts Gmail watch scheduler (Part A) and IMAP IDLE manager (Part B)."""
    if senders is None:
        try:
            senders = outreach.load_state()["senders"]
        except Exception:
            logger.exception("Could not load senders to start reply watchers")
            senders = []
    try:
        gmail_watcher.start_scheduler()
    except Exception:
        logger.exception("Failed to start Gmail watch scheduler")
    try:
        _idle_manager.reconcile(senders)
    except Exception:
        logger.exception("Failed to start IMAP IDLE manager")


def reconcile_watchers() -> None:
    """Reconciles running IDLE watchers with current sender configuration."""
    try:
        senders = outreach.load_state()["senders"]
        _idle_manager.reconcile(senders)
    except Exception:
        logger.exception("Failed to reconcile reply watchers")


def stop_watchers() -> None:
    """Stops Gmail watch scheduler and all IMAP IDLE threads cleanly."""
    gmail_watcher.stop_scheduler()
    _idle_manager.stop_all()


def watchers_status() -> dict[str, Any]:
    """Returns live push/IDLE/polling-cadence diagnostics for every sender."""
    now = outreach._now()
    state = outreach.load_state()
    sender_statuses: list[dict[str, Any]] = []
    for sender in state["senders"]:
        sender_id = str(sender.get("id") or "")
        provider = str(sender.get("provider") or "").strip().lower()
        gmail_active = gmail_watcher.is_push_active(sender, now)
        idle_active = is_idle_active(sender_id)
        mode = (
            "gmail_push"
            if gmail_active
            else ("imap_idle" if idle_active else "polling_fallback")
        )
        sender_statuses.append(
            {
                "sender_id": sender_id,
                "email": sender.get("email", ""),
                "provider": provider,
                "mode": mode,
                "poll_interval_seconds": poll_interval_for_sender(sender, now),
                "gmail_watch_status": sender.get("gmail_watch_status"),
                "gmail_watch_expiration": sender.get("gmail_watch_expiration"),
                "gmail_history_id": sender.get("gmail_history_id"),
                "gmail_last_error": sender.get("gmail_last_error"),
                "imap_idle_active": idle_active,
                "last_imap_checked_at": sender.get("last_imap_checked_at"),
                "last_imap_error": sender.get("last_imap_error"),
            }
        )
    return {
        "senders": sender_statuses,
        "idle": _idle_manager.snapshot(),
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
