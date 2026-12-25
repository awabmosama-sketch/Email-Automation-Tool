"""Gmail API push watcher (users.watch + Cloud Pub/Sub + users.history.list).

Responsibilities (Part A):
  - On startup and on a daily schedule, call ``users.watch`` for eligible Gmail
    senders with the configured Cloud Pub/Sub ``topicName`` (and ``labelIds``
    defaulting to ``["INBOX"]``).
  - Persist the returned ``expiration`` (ms epoch -> ISO timestamp) and
    ``historyId`` durably in the sender record; renew before the 7-day expiry.
  - Handle Cloud Pub/Sub push notifications (webhook) or pull messages from a
    configured subscription, then call ``users.history.list`` to fetch newly
    added messages and route them through the unified ``reply_processor``.
  - Log watch expiration and renewal failures clearly and mark the watch
    inactive so the polling safety net automatically switches to fast fallback.

All HTTP calls go through the injectable ``http_post`` / ``http_get`` helpers
(or ``httpx`` by default) so tests run completely offline.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from . import config, outreach, reply_processor

logger = logging.getLogger("email-automation.gmail-watcher")

HTTP_TIMEOUT_SECONDS = 20
_DEFAULT_HISTORY_MAX_RESULTS = 100


class GmailPushError(Exception):
    """Raised when a Gmail API or Pub/Sub call fails."""


class GmailHistoryExpiredError(GmailPushError):
    """Raised when Gmail returns 404 for a stale startHistoryId."""


def _http_get(
    url: str, *, headers: dict[str, str], params: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    try:
        response = httpx.get(
            url, headers=headers, params=params, timeout=HTTP_TIMEOUT_SECONDS
        )
        return response.status_code, response.json() if response.content else {}
    except Exception as error:
        raise GmailPushError(f"Gmail GET failed: {error}") from error


def _http_post(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    form_data: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        response = httpx.post(
            url,
            headers=headers,
            json=json_body,
            data=form_data,
            timeout=HTTP_TIMEOUT_SECONDS,
        )
        return response.status_code, response.json() if response.content else {}
    except Exception as error:
        raise GmailPushError(f"Gmail POST failed: {error}") from error


def _topic_for_sender(sender: dict[str, Any]) -> str:
    return (
        str(sender.get("gmail_pubsub_topic") or "").strip()
        or config.GMAIL_PUBSUB_TOPIC
    )


def _labels_for_sender(sender: dict[str, Any]) -> list[str]:
    configured = sender.get("gmail_watch_labels")
    if isinstance(configured, list) and configured:
        return [str(label).strip() for label in configured if str(label).strip()]
    return list(config.GMAIL_WATCH_LABELS)


def _sender_has_oauth(sender: dict[str, Any]) -> bool:
    return bool(
        sender.get("oauth_token")
        or (
            sender.get("gmail_refresh_token")
            and sender.get("gmail_client_id")
            and sender.get("gmail_client_secret")
        )
    )


def is_gmail_push_eligible(sender: dict[str, Any]) -> bool:
    """True when this sender can use Gmail API users.watch + Pub/Sub."""
    if not config.GMAIL_PUSH_ENABLED:
        return False
    if str(sender.get("provider") or "").strip().lower() != "gmail":
        return False
    if not sender.get("imap_enabled", False) and not sender.get("gmail_push_enabled", False):
        return False
    return bool(_topic_for_sender(sender) and _sender_has_oauth(sender))


def parse_watch_expiration(raw_expiration: Any) -> datetime | None:
    """Parses Gmail's ms-epoch string or an ISO timestamp to aware UTC datetime."""
    if raw_expiration is None or raw_expiration == "":
        return None
    if isinstance(raw_expiration, (int, float)) or str(raw_expiration).isdigit():
        try:
            millis = int(raw_expiration)
            return datetime.fromtimestamp(millis / 1000.0, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    return outreach._parse_dt(raw_expiration)


def is_push_active(sender: dict[str, Any], now: datetime | None = None) -> bool:
    """True when a valid, unexpired Gmail watch is active for this sender."""
    if not is_gmail_push_eligible(sender):
        return False
    if sender.get("gmail_watch_status") != "active":
        return False
    expires_at = parse_watch_expiration(sender.get("gmail_watch_expiration"))
    if expires_at is None:
        return False
    moment = now or outreach._now()
    return expires_at > moment


def watch_labels_changed(sender: dict[str, Any]) -> bool:
    """True when the registered watch labels differ from the configured ones.

    Watches created before labels were recorded count as changed, so they are
    re-registered once on the next scheduler tick.
    """
    registered = sender.get("gmail_watch_active_labels")
    if not isinstance(registered, list):
        return True
    return sorted(str(label) for label in registered) != sorted(
        _labels_for_sender(sender)
    )


def watch_needs_renewal(sender: dict[str, Any], now: datetime | None = None) -> bool:
    """True when the watch is missing, inactive, or nearing expiry."""
    if not is_gmail_push_eligible(sender):
        return False
    if sender.get("gmail_watch_status") != "active":
        return True
    if watch_labels_changed(sender):
        return True
    expires_at = parse_watch_expiration(sender.get("gmail_watch_expiration"))
    if expires_at is None:
        return True
    moment = now or outreach._now()
    renew_threshold = timedelta(seconds=config.GMAIL_WATCH_RENEW_BEFORE_SECONDS)
    return expires_at - moment <= renew_threshold


def get_access_token(sender: dict[str, Any]) -> str:
    """Returns a usable OAuth bearer token, refreshing if needed."""
    account = outreach.decrypt_sender_account(dict(sender))
    token = str(account.get("oauth_token") or "").strip()
    refresh_token = str(account.get("gmail_refresh_token") or "").strip()
    client_id = str(account.get("gmail_client_id") or "").strip()
    client_secret = str(account.get("gmail_client_secret") or "").strip()
    if refresh_token and client_id and client_secret:
        status, data = _http_post(
            config.GMAIL_OAUTH_TOKEN_URI,
            form_data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        if status == 200 and data.get("access_token"):
            return str(data["access_token"])
        if token:
            logger.warning(
                "OAuth token refresh returned %s for sender %s; falling back to stored token",
                status,
                sender.get("id"),
            )
            return token
        raise GmailPushError(
            f"OAuth token refresh failed (HTTP {status}): {data.get('error_description') or data.get('error') or 'unknown'}"
        )
    if token:
        return token
    raise GmailPushError("Sender has no Gmail OAuth access or refresh token configured.")


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _record_watch_state(
    sender_id: str,
    *,
    status: str,
    expiration: str | None = None,
    history_id: str | None = None,
    topic: str | None = None,
    error: str | None = None,
    labels: list[str] | None = None,
) -> None:
    now_iso = outreach._iso()

    def mutator(state: dict[str, Any]) -> None:
        sender = outreach._find(state["senders"], sender_id)
        if not sender:
            return
        sender["gmail_watch_status"] = status
        sender["gmail_watch_updated_at"] = now_iso
        if expiration is not None:
            sender["gmail_watch_expiration"] = expiration
        if topic is not None:
            sender["gmail_pubsub_topic"] = topic
        if labels is not None:
            sender["gmail_watch_active_labels"] = list(labels)
        if history_id and not sender.get("gmail_history_id"):
            sender["gmail_history_id"] = str(history_id)
        sender["gmail_last_error"] = error

    outreach._mutate(mutator)


def _record_gmail_error(sender_id: str, message: str, *, mark_inactive: bool = False) -> None:
    now_iso = outreach._iso()

    def mutator(state: dict[str, Any]) -> None:
        sender = outreach._find(state["senders"], sender_id)
        if not sender:
            return
        sender["gmail_last_error"] = message
        sender["gmail_watch_updated_at"] = now_iso
        if mark_inactive:
            sender["gmail_watch_status"] = "failed"

    outreach._mutate(mutator)


def start_watch(
    sender: dict[str, Any],
    *,
    topic_name: str | None = None,
    label_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Calls Gmail ``users.watch`` and persists the watch expiration & historyId."""
    sender_id = str(sender.get("id") or "")
    topic = (topic_name or _topic_for_sender(sender)).strip()
    if not topic:
        msg = "GMAIL_PUBSUB_TOPIC is not configured; falling back to polling."
        logger.warning("Gmail watch skipped for sender %s: %s", sender_id, msg)
        _record_watch_state(sender_id, status="unavailable", error=msg)
        return {"ok": False, "error": msg, "fallback_to_polling": True}

    labels = list(label_ids) if label_ids is not None else _labels_for_sender(sender)
    try:
        token = get_access_token(sender)
        body: dict[str, Any] = {"topicName": topic}
        if labels:
            body["labelIds"] = labels
        url = f"{config.GMAIL_API_BASE_URL}/users/me/watch"
        status, data = _http_post(url, headers=_auth_headers(token), json_body=body)
        if status != 200:
            err_msg = (
                data.get("error", {}).get("message")
                if isinstance(data.get("error"), dict)
                else str(data.get("error") or f"HTTP {status}")
            )
            raise GmailPushError(f"users.watch failed (HTTP {status}): {err_msg}")
    except Exception as error:
        message = str(error)
        logger.error(
            "Gmail users.watch failed for sender %s; falling back to polling: %s",
            sender_id,
            message,
        )
        _record_watch_state(
            sender_id,
            status="failed",
            topic=topic,
            error=message,
        )
        return {"ok": False, "error": message, "fallback_to_polling": True}

    expires_at = parse_watch_expiration(data.get("expiration"))
    expiration_iso = outreach._iso(expires_at) if expires_at else None
    history_id = str(data.get("historyId") or "") or None
    _record_watch_state(
        sender_id,
        status="active",
        expiration=expiration_iso,
        history_id=history_id,
        topic=topic,
        error=None,
        labels=labels,
    )
    logger.info(
        "Gmail watch active for sender %s (topic=%s labels=%s expires_at=%s history_id=%s)",
        sender_id,
        topic,
        labels,
        expiration_iso,
        history_id,
    )
    return {
        "ok": True,
        "expiration": expiration_iso,
        "history_id": history_id,
        "topic": topic,
        "label_ids": labels,
    }


def renew_due_watches() -> dict[str, Any]:
    """Renews Gmail watches on startup and daily before their 7-day expiry."""
    state = outreach.load_state()
    now = outreach._now()
    results: dict[str, Any] = {}
    for sender in state["senders"]:
        sender_id = str(sender.get("id") or "")
        if not is_gmail_push_eligible(sender):
            continue
        expires_at = parse_watch_expiration(sender.get("gmail_watch_expiration"))
        if expires_at is not None and expires_at <= now:
            logger.warning(
                "Gmail watch expired for sender %s at %s; attempting renewal",
                sender_id,
                outreach._iso(expires_at),
            )
        if not watch_needs_renewal(sender, now):
            results[sender_id] = {"ok": True, "skipped": True}
            continue
        results[sender_id] = start_watch(sender)
    return results


def _fetch_history_records(
    token: str, start_history_id: str, label_id: str | None = "INBOX"
) -> tuple[list[dict[str, Any]], str]:
    """Calls Gmail ``users.history.list`` handling pagination."""
    url = f"{config.GMAIL_API_BASE_URL}/users/me/history"
    params: dict[str, Any] = {
        "startHistoryId": start_history_id,
        "historyTypes": "messageAdded",
        "maxResults": _DEFAULT_HISTORY_MAX_RESULTS,
    }
    if label_id:
        params["labelId"] = label_id

    history_items: list[dict[str, Any]] = []
    latest_history_id = start_history_id
    page_token: str | None = None

    while True:
        req_params = dict(params)
        if page_token:
            req_params["pageToken"] = page_token
        status, data = _http_get(
            url, headers=_auth_headers(token), params=req_params
        )
        if status == 404:
            raise GmailHistoryExpiredError(
                f"Gmail startHistoryId {start_history_id} expired (HTTP 404)."
            )
        if status != 200:
            raise GmailPushError(f"users.history.list failed (HTTP {status}).")
        if data.get("historyId"):
            latest_history_id = str(data["historyId"])
        history_items.extend(data.get("history") or [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return history_items, latest_history_id


def _fetch_raw_message(token: str, gmail_message_id: str) -> bytes | None:
    """Fetches a single Gmail message in ``format=raw`` and decodes RFC 822 bytes."""
    url = f"{config.GMAIL_API_BASE_URL}/users/me/messages/{gmail_message_id}"
    status, data = _http_get(
        url, headers=_auth_headers(token), params={"format": "raw"}
    )
    if status == 404:
        # Message deleted between notification and fetch.
        return None
    if status != 200:
        raise GmailPushError(
            f"users.messages.get({gmail_message_id}) failed (HTTP {status})."
        )
    raw_b64 = data.get("raw")
    if not raw_b64:
        return None
    padded = raw_b64 + "=" * (-len(raw_b64) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def sync_history(
    sender: dict[str, Any], incoming_history_id: str | None = None
) -> dict[str, Any]:
    """Fetches Gmail history changes since the persisted ``gmail_history_id``."""
    from . import reply_tracker

    sender_id = str(sender.get("id") or "")
    start_history_id = str(sender.get("gmail_history_id") or "").strip()
    if not start_history_id:
        if incoming_history_id:
            # First push before any cursor existed: persist cursor and let the
            # next poll safety-net sweep catch anything already in INBOX.
            def _save_cursor(state: dict[str, Any]) -> None:
                row = outreach._find(state["senders"], sender_id)
                if row:
                    row["gmail_history_id"] = str(incoming_history_id)

            outreach._mutate(_save_cursor)
        return {"processed": 0, "skipped": True, "reason": "no_history_cursor"}

    try:
        token = get_access_token(sender)
        labels = _labels_for_sender(sender)
        label_id = labels[0] if len(labels) == 1 else None
        wanted_labels = set(labels)
        history_items, latest_history_id = _fetch_history_records(
            token, start_history_id, label_id=label_id
        )
    except GmailHistoryExpiredError as error:
        logger.warning(
            "Gmail history cursor expired for sender %s (%s); renewing watch and falling back to polling",
            sender_id,
            error,
        )
        _record_gmail_error(sender_id, str(error), mark_inactive=True)
        if incoming_history_id:
            def _reset_cursor(state: dict[str, Any]) -> None:
                row = outreach._find(state["senders"], sender_id)
                if row:
                    row["gmail_history_id"] = str(incoming_history_id)

            outreach._mutate(_reset_cursor)
        return {"processed": 0, "errors": 1, "history_expired": True}
    except Exception as error:
        logger.warning(
            "Gmail history sync failed for sender %s: %s", sender_id, error
        )
        _record_gmail_error(sender_id, str(error))
        return {"processed": 0, "errors": 1}

    added_ids: list[str] = []
    seen_ids: set[str] = set()
    for record in history_items:
        for added in record.get("messagesAdded") or []:
            msg = added.get("message") or {}
            msg_labels = msg.get("labelIds")
            if (
                label_id is None
                and wanted_labels
                and isinstance(msg_labels, list)
                and not wanted_labels.intersection(msg_labels)
            ):
                continue
            msg_id = str(msg.get("id") or "").strip()
            if msg_id and msg_id not in seen_ids:
                seen_ids.add(msg_id)
                added_ids.append(msg_id)

    parsed_messages: list[dict[str, Any]] = []
    fetch_errors = 0
    for msg_id in added_ids:
        try:
            raw_bytes = _fetch_raw_message(token, msg_id)
        except Exception as error:
            fetch_errors += 1
            logger.warning(
                "Could not fetch Gmail message %s for sender %s: %s",
                msg_id,
                sender_id,
                error,
            )
            continue
        if not raw_bytes:
            continue
        parsed = reply_tracker.parse_raw_message(0, raw_bytes)
        parsed["gmail_message_id"] = msg_id
        parsed_messages.append(parsed)

    new_cursor = str(incoming_history_id or latest_history_id or start_history_id)
    if latest_history_id and latest_history_id.isdigit() and new_cursor.isdigit():
        if int(latest_history_id) > int(new_cursor):
            new_cursor = latest_history_id

    counts = reply_processor.apply_messages(
        sender_id,
        parsed_messages,
        source="gmail_push",
        # Hold the cursor when a fetch failed so the next sync retries it
        # (already-processed messages are deduplicated by Message-ID).
        history_id=None if fetch_errors else new_cursor,
        update_imap_status=False,
    )
    counts["errors"] += fetch_errors
    counts["history_id"] = new_cursor
    counts["fetched"] = len(parsed_messages)
    return counts


def decode_pubsub_notification(payload: dict[str, Any]) -> dict[str, str]:
    """Extracts ``emailAddress`` and ``historyId`` from a Pub/Sub push payload."""
    if not isinstance(payload, dict):
        return {}
    if "emailAddress" in payload or "historyId" in payload:
        return {
            "email_address": str(payload.get("emailAddress") or "").strip().lower(),
            "history_id": str(payload.get("historyId") or "").strip(),
        }
    message = payload.get("message")
    if not isinstance(message, dict):
        return {}
    raw_data = message.get("data")
    if not raw_data:
        return {}
    try:
        padded = str(raw_data) + "=" * (-len(str(raw_data)) % 4)
        decoded = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        )
    except (ValueError, UnicodeDecodeError):
        logger.warning("Could not decode Pub/Sub message.data payload")
        return {}
    if not isinstance(decoded, dict):
        return {}
    return {
        "email_address": str(decoded.get("emailAddress") or "").strip().lower(),
        "history_id": str(decoded.get("historyId") or "").strip(),
    }


def handle_pubsub_notification(payload: dict[str, Any]) -> dict[str, Any]:
    """Processes one Cloud Pub/Sub push notification for a Gmail mailbox."""
    info = decode_pubsub_notification(payload)
    email_address = info.get("email_address", "")
    history_id = info.get("history_id", "")
    if not email_address:
        logger.warning("Ignoring Gmail Pub/Sub notification without emailAddress")
        return {"ok": False, "reason": "missing_email"}

    state = outreach.load_state()
    sender = next(
        (
            item
            for item in state["senders"]
            if (item.get("email") or "").strip().lower() == email_address
            or (item.get("imap_username") or "").strip().lower() == email_address
        ),
        None,
    )
    if not sender:
        logger.info("Gmail Pub/Sub notification for unknown sender %s", email_address)
        return {"ok": True, "ignored": True, "reason": "unknown_sender"}

    result = sync_history(sender, incoming_history_id=history_id or None)
    return {"ok": True, "sender_id": sender.get("id"), **result}


def pull_pubsub_messages(
    subscription: str | None = None, *, max_messages: int = 10
) -> dict[str, Any]:
    """Optional Pub/Sub pull consumer for deployments without a public webhook."""
    sub = (subscription or config.GMAIL_PUBSUB_SUBSCRIPTION).strip()
    if not sub:
        return {"ok": False, "reason": "no_subscription"}
    state = outreach.load_state()
    eligible = [s for s in state["senders"] if is_gmail_push_eligible(s)]
    if not eligible:
        return {"ok": False, "reason": "no_eligible_senders"}
    token = get_access_token(eligible[0])
    pull_url = f"{config.PUBSUB_API_BASE_URL}/{sub}:pull"
    status, data = _http_post(
        pull_url,
        headers=_auth_headers(token),
        json_body={"maxMessages": max_messages},
    )
    if status != 200:
        raise GmailPushError(f"Pub/Sub pull failed (HTTP {status}).")

    received = data.get("receivedMessages") or []
    ack_ids: list[str] = []
    processed = 0
    for item in received:
        ack_id = item.get("ackId")
        message = item.get("message") or {}
        outcome = handle_pubsub_notification({"message": message})
        if outcome.get("ok") and not outcome.get("errors"):
            if ack_id:
                ack_ids.append(ack_id)
            processed += int(outcome.get("processed") or 0)

    if ack_ids:
        ack_url = f"{config.PUBSUB_API_BASE_URL}/{sub}:acknowledge"
        _http_post(ack_url, headers=_auth_headers(token), json_body={"ackIds": ack_ids})

    return {"ok": True, "received": len(received), "acked": len(ack_ids), "processed": processed}


class GmailWatchScheduler:
    """Runs daily users.watch renewal (plus startup check) in a daemon thread."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if not config.GMAIL_PUSH_ENABLED:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="gmail-watch-scheduler", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        self._thread = None

    def _loop(self) -> None:
        logger.info("Gmail watch scheduler started")
        while not self._stop.is_set():
            try:
                renew_due_watches()
            except Exception:
                logger.exception("Gmail watch renewal tick failed")
            if self._stop.wait(config.GMAIL_WATCH_CHECK_INTERVAL_SECONDS):
                break


_scheduler = GmailWatchScheduler()


def start_scheduler() -> None:
    _scheduler.start()


def stop_scheduler() -> None:
    _scheduler.stop()
