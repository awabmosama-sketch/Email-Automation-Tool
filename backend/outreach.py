"""Multi-campaign outreach: senders, brands, templates, campaigns, and queue.

The queue is a durable document (Neon app_meta JSONB when DATABASE_URL is set,
otherwise .local-data/outreach.json). It replaces a Celery/Redis stack for this
single-workspace workload: every claim is atomic (row lock or process lock), so
parallel workers, parallel campaigns, and parallel serverless invocations can
never send the same recipient twice.

Campaigns are fully isolated: each one has its own sheet, mapping, template,
sender, hourly cap, daily cap, working hours, and randomized delay window.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import random
import re
import secrets
import threading
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import (
    config,
    credential_crypto,
    database,
    message_id_store,
    pitch_ledger,
    suppressions,
    warmup,
)
from .sender import send_account_email, wrap_in_html
from .sheets import TARGET_FIELDS
from .unsubscribe import build_unsubscribe_url
from .verifier import is_valid_format

logger = logging.getLogger(__name__)

STATE_KEY = "outreach"
MAX_EVENTS = 500
# The wake-up catch-up runs at most once per minute per document so a
# burst of dashboard reloads cannot claim the queue several times.
WAKE_MIN_INTERVAL_SECONDS = 60
WAKE_MAX_SENDS = 5
MAX_RECIPIENTS = 20000
# Two-phase stale handling. A send that has not been recorded as finished is not
# proof of failure: the SMTP handoff may have completed before the tick died.
# 45 minutes covers a worst-case connect + TLS + DATA + provider ack with one
# retry (a few minutes) and still leaves ~10x margin for provider throttling;
# after 3 hours total the result is treated as never confirmed and the row is
# reported failed so the operator can decide whether to retry.
STALE_CLAIM_MINUTES = 45
UNCONFIRMED_CLAIM_MINUTES = 180
MAX_FOLLOWUP_STEPS = 5
MIN_FOLLOWUP_DELAY_DAYS = 1
MAX_FOLLOWUP_DELAY_DAYS = 60
FOLLOWUP_SUPPRESSING_STATUSES = {
    "bounced",
    "failed",
    "unsubscribed",
    "skipped",
    "replied",
}
# "awaiting_followup" still counts as a successful send (it has a sent_at and
# counts against every cap), but it is deliberately not terminal: the campaign
# is not finished while a follow-up is still pending.
SENT_STATUSES = {"sent", "inboxed", "spam_alert", "awaiting_followup"}
TERMINAL_STATUSES = (SENT_STATUSES - {"awaiting_followup"}) | {
    "failed",
    "bounced",
    "skipped",
    # Never sent: another campaign already pitched this address. It is neither
    # a success nor a failure, and it is terminal for the campaign.
    "deduped",
}
# A retry re-sends the message, so it is only allowed for rows known not to have
# been delivered. "stale" and "sending" may already be in the recipient's inbox.
RETRYABLE_STATUSES = {"failed", "bounced"}
# A reply is terminal for the follow-up sequence, but it is not part of
# SENT_STATUSES/TERMINAL_STATUSES: the initial send already happened and the
# campaign may still have other recipients in flight.
REPLIED_STATUS = "replied"
DEDUPED_STATUS = "deduped"
CAMPAIGN_DONE_STATUSES = TERMINAL_STATUSES | {REPLIED_STATUS}
# IMAP defaults used when a sender leaves imap_host/imap_port/imap_security
# blank. Outlook is legacy and deliberately has no entry.
IMAP_PROVIDER_DEFAULTS = {
    "gmail": ("imap.gmail.com", 993, "ssl"),
    "zoho": ("imap.zoho.com", 993, "ssl"),
    "smtp": ("", 0, "ssl"),
}
MAX_IMAP_PROCESSED_IDS = 1000
MAX_IMAP_MESSAGES_PER_POLL = 100

DEFAULT_MAPPING = {
    "first_name": "First Name",
    "position": "Position",
    "company_name": "Company Name",
    "personal_email": "Personal Email",
    "business_email": "Business Email",
}

FIRST_TOUCH_TEMPLATE_NAME = "first_touch"
FIRST_TOUCH_SUBJECT = "{{First Name}} — quick question about {{Company Name}}"
FIRST_TOUCH_BODY = (
    "Hi {{First Name}},\n"
    "\n"
    "I saw you're {{Position}} at {{Company Name}} — {{one specific observation}}.\n"
    "\n"
    "{{one sentence about the single service most relevant to your role}}.\n"
    "\n"
    "Worth a 10-minute chat this week?\n"
    "\n"
    "{{signature}}"
)

_EMPTY_STATE = {
    "senders": [],
    "brands": [],
    "templates": [],
    "campaigns": [],
    "recipients": [],
    "events": [],
}

_STATE_LOCK = threading.RLock()
_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_startup_audit_done = False
_worker_stop = threading.Event()
_reply_thread: threading.Thread | None = None
_reply_stop = threading.Event()


class OutreachError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime | None = None) -> str:
    return (moment or _now()).astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


def has_replied(recipient: dict) -> bool:
    """True once IMAP detection (or a manual status update) recorded a human reply.

    Auto-replies deliberately do not set replied_at, so an out-of-office message
    never stops the sequence.
    """
    return recipient.get("status") == REPLIED_STATUS or bool(recipient.get("replied_at"))


def _record_replied_claim(recipient_id: str) -> bool:
    """Revalidates a claimed message immediately before handing it to SMTP."""
    now = _iso()

    def mutator(state: dict[str, Any]) -> bool:
        recipient = _find(state["recipients"], recipient_id)
        if not recipient or not has_replied(recipient):
            return False
        recipient["status"] = REPLIED_STATUS
        recipient["sequence_complete"] = True
        recipient["next_followup_at"] = None
        recipient["sequence_stop_reason"] = (
            recipient.get("sequence_stop_reason")
            or "Follow-up sequence stopped: reply detected."
        )
        recipient["updated_at"] = now
        pitch_ledger.mark_status(recipient.get("email", ""), REPLIED_STATUS, state=state)
        return True

    return _mutate(mutator)


def imap_config(sender: dict[str, Any]) -> dict[str, Any]:
    """Resolves the effective IMAP endpoint, applying provider defaults."""
    provider = str(sender.get("provider") or "smtp").strip().lower()
    default_host, default_port, default_security = IMAP_PROVIDER_DEFAULTS.get(
        provider, IMAP_PROVIDER_DEFAULTS["smtp"]
    )
    host = str(sender.get("imap_host") or "").strip() or default_host
    try:
        configured_port = int(sender.get("imap_port") or 0)
    except (TypeError, ValueError):
        configured_port = 0
    port = configured_port or default_port
    security = str(sender.get("imap_security") or "").strip().lower()
    if security not in {"ssl", "starttls", "none"}:
        security = default_security
    username = (
        str(sender.get("imap_username") or "").strip()
        or str(sender.get("username") or sender.get("email") or "").strip()
    )
    return {
        "host": host,
        "port": port,
        "security": security,
        "username": username,
        "password": str(sender.get("password") or ""),
    }


def _message_id_for(sender: dict[str, Any]) -> str:
    """Builds an RFC 5322 Message-ID in the sender's From-domain."""
    domain = str(sender.get("email") or "").rsplit("@", 1)[-1].strip().lower()
    if not domain or any(not (ch.isalnum() or ch in ".-") for ch in domain):
        domain = "localhost"
    return f"<{uuid.uuid4().hex}@{domain}>"


def _recipient_defaults(recipient: dict[str, Any]) -> dict[str, Any]:
    recipient.setdefault("message_id", "")
    recipient.setdefault("thread_index", "")
    recipient.setdefault("thread_index_prefix", "")
    references = recipient.get("thread_references")
    if not isinstance(references, list):
        references = []
    recipient["thread_references"] = [str(item) for item in references if item]
    try:
        step = int(recipient.get("followup_step") or 0)
    except (TypeError, ValueError):
        step = 0
    recipient["followup_step"] = max(0, step)
    recipient.setdefault("next_followup_at", None)
    recipient["sequence_complete"] = bool(recipient.get("sequence_complete"))
    recipient.setdefault("sequence_stop_reason", "")
    recipient.setdefault("replied_at", None)
    recipient.setdefault("reply_message_id", None)
    recipient.setdefault("reply_snippet", None)
    recipient.setdefault("reply_kind", None)
    recipient.setdefault("reply_match_method", None)
    recipient.setdefault("bounce_reason", "")
    recipient.setdefault("deduped_by_campaign", None)
    recipient.setdefault("deduped_by_campaign_name", "")
    recipient.setdefault("deduped_by_status", "sent")
    recipient.setdefault("deduped_at", None)
    return recipient


def _followup_steps(campaign: dict[str, Any]) -> list[dict[str, Any]]:
    if campaign.get("followup_enabled") is False:
        return []
    steps = campaign.get("followups")
    return steps if isinstance(steps, list) else []


def _clean_followup_steps(
    value: Any, templates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Validates the ordered follow-up steps submitted with a campaign."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise OutreachError("Follow-ups must be a list of steps.", 422)
    if len(value) > MAX_FOLLOWUP_STEPS:
        raise OutreachError(
            f"A campaign can have at most {MAX_FOLLOWUP_STEPS} follow-up steps.",
            422,
        )
    cleaned: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            raise OutreachError("Each follow-up step must be an object.", 422)
        try:
            delay = int(raw.get("delay_days"))
        except (TypeError, ValueError):
            raise OutreachError("Follow-up delay_days must be a whole number.", 422)
        if not MIN_FOLLOWUP_DELAY_DAYS <= delay <= MAX_FOLLOWUP_DELAY_DAYS:
            raise OutreachError(
                "Follow-up delay_days must be between "
                f"{MIN_FOLLOWUP_DELAY_DAYS} and {MAX_FOLLOWUP_DELAY_DAYS}.",
                422,
            )
        template_id = str(raw.get("template_id") or "").strip()
        if not template_id:
            raise OutreachError("Each follow-up step needs a template.", 422)
        if not _find(templates, template_id):
            raise OutreachError("Selected follow-up template does not exist.", 422)
        cleaned.append({"delay_days": delay, "template_id": template_id})
    return cleaned


def _normalise(state: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(state, dict):
        state = {}
    for key, default in _EMPTY_STATE.items():
        if not isinstance(state.get(key), list):
            state[key] = copy.deepcopy(default)
    _sending_limits(state)
    state["serverless_catchup_enabled"] = _bool(
        state.get("serverless_catchup_enabled"), True
    )
    tick = state.get("last_catchup_tick")
    state["last_catchup_tick"] = str(tick) if tick else ""
    # The pitched-email ledger rides along in the same document in file mode.
    if not isinstance(state.get(pitch_ledger.LEDGER_KEY), dict):
        state[pitch_ledger.LEDGER_KEY] = {}
    message_id_store.ensure_stores(state)
    for campaign in state["campaigns"]:
        _campaign_defaults(campaign)
    for recipient in state["recipients"]:
        _recipient_defaults(recipient)
    return state


def _load_raw_state() -> dict[str, Any]:
    if database.is_configured():
        raw = database.get_meta(STATE_KEY)
        try:
            return json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return {}
    path = config.OUTREACH_FILE
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.exception("Could not read outreach state from %s", path)
        return {}


def _read_state() -> dict[str, Any]:
    return _normalise(_load_raw_state())


def _needs_gid_repair(raw: dict[str, Any]) -> bool:
    campaigns = raw.get("campaigns") if isinstance(raw, dict) else None
    if not isinstance(campaigns, list):
        return False
    return any(
        isinstance(campaign, dict) and not campaign.get("sheet_gid_repaired")
        for campaign in campaigns
    )


def _write_state(state: dict[str, Any]) -> None:
    path = config.OUTREACH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def _mutate(mutator: Callable[[dict[str, Any]], Any]) -> Any:
    if database.is_configured():
        return database.mutate_meta(
            STATE_KEY, lambda raw: mutator(_normalise(raw))
        )
    with _STATE_LOCK:
        state = _read_state()
        result = mutator(state)
        _write_state(state)
        return result


def load_state() -> dict[str, Any]:
    with _STATE_LOCK:
        raw = _load_raw_state()
        # Check before _normalise mutates the document in place and adds the marker.
        needs_repair = _needs_gid_repair(raw)
        state = _normalise(raw)
        if needs_repair:
            # Persist the one-time gid repair on the read that performs it, so
            # it survives a restart even if no other write happens. Re-running
            # is idempotent because the marker is written with the repair.
            if database.is_configured():
                database.set_meta(STATE_KEY, json.dumps(state))
            else:
                _write_state(state)
        return copy.deepcopy(state)


def _find(items: list[dict], item_id: str) -> dict | None:
    return next((item for item in items if item.get("id") == item_id), None)


def _require(items: list[dict], item_id: str, label: str) -> dict:
    item = _find(items, item_id)
    if not item:
        raise OutreachError(f"{label} not found.", 404)
    return item


def _default_template_id(templates: list[dict]) -> str:
    """Prefers first_touch, then the first existing template as a fallback."""
    first_touch = next(
        (item for item in templates if item.get("name") == FIRST_TOUCH_TEMPLATE_NAME),
        None,
    )
    if first_touch:
        return str(first_touch.get("id") or "")
    return str(templates[0].get("id") or "") if templates else ""


def seed_default_templates() -> dict[str, Any]:
    """Ensures first_touch exists; never overwrites an existing template.

    The check and insert run inside one storage mutation, so concurrent
    startups cannot create a duplicate and a user-edited first_touch is
    returned untouched.
    """

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        existing = next(
            (
                item
                for item in state["templates"]
                if item.get("name") == FIRST_TOUCH_TEMPLATE_NAME
            ),
            None,
        )
        if existing:
            return existing
        now = _iso()
        template = {
            "id": _new_id("tpl"),
            "name": FIRST_TOUCH_TEMPLATE_NAME,
            "brand_id": "",
            "subject": FIRST_TOUCH_SUBJECT,
            "body": FIRST_TOUCH_BODY,
            "prompt": "",
            "created_at": now,
            "updated_at": now,
        }
        state["templates"].append(template)
        return template

    return _mutate(mutator)


# ---------------------------------------------------------------------------
# Campaign defaults
# ---------------------------------------------------------------------------

def _int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def _float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(maximum, number))


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _warmup_timestamp(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    parsed = _parse_dt(value)
    if parsed is None:
        raise OutreachError("warmup_started_at must be a valid ISO timestamp.")
    return _iso(parsed)


def _sending_limits(state: dict[str, Any]) -> dict[str, int]:
    """Global hourly/daily ceiling shared by every running campaign."""
    limits = state.get("settings")
    if not isinstance(limits, dict):
        limits = {}
    limits["hourly_limit"] = _int(
        limits.get("hourly_limit"), config.CAMPAIGN_DEFAULT_HOURLY_LIMIT, 1, 100
    )
    limits["daily_limit"] = _int(
        limits.get("daily_limit"), config.CAMPAIGN_DEFAULT_DAILY_LIMIT, 1, 500
    )
    state["settings"] = limits
    return limits


SEND_STAMP_KEEP_HOURS = 48


def _send_times(recipients: list[dict[str, Any]]) -> list[datetime]:
    """Every successful send time (initial and follow-up) for cap accounting.

    ``sent_at`` only holds a row's latest send, so follow-ups would hide the
    earlier ones; ``send_stamps`` keeps each. Rows from before that field fall
    back to ``sent_at``. Replied rows still count: the mail was sent.
    """
    times: list[datetime] = []
    for recipient in recipients:
        raw = set(recipient.get("send_stamps") or [])
        if recipient.get("sent_at") and recipient.get("status") in (
            SENT_STATUSES | {REPLIED_STATUS}
        ):
            raw.add(recipient["sent_at"])
        for value in raw:
            parsed = _parse_dt(value)
            if parsed:
                times.append(parsed)
    return times


def _sending_usage(state: dict[str, Any], now: datetime | None = None) -> dict[str, int]:
    """Counts successful campaign sends in the rolling hour and the UTC day."""
    moment = now or _now()
    stamps = _send_times(state["recipients"])
    return {
        "sent_last_hour": sum(1 for stamp in stamps if stamp > moment - timedelta(hours=1)),
        "sent_today": sum(1 for stamp in stamps if stamp.date() == moment.date()),
    }


def update_limits(payload: dict[str, Any]) -> dict[str, Any]:
    """Persists the global campaign sending limits."""

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        limits = _sending_limits(state)
        if "hourly_limit" in payload and payload.get("hourly_limit") is not None:
            limits["hourly_limit"] = _int(payload["hourly_limit"], limits["hourly_limit"], 1, 100)
        if "daily_limit" in payload and payload.get("daily_limit") is not None:
            limits["daily_limit"] = _int(payload["daily_limit"], limits["daily_limit"], 1, 500)
        return {"limits": dict(limits), "usage": _sending_usage(state)}

    return _mutate(mutator)


def serverless_settings(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Returns the wake-up catch-up flag and the last tick timestamp."""
    current = state if state is not None else load_state()
    return {
        "serverless_catchup_enabled": bool(
            current.get("serverless_catchup_enabled", True)
        ),
        "last_catchup_tick": str(current.get("last_catchup_tick") or ""),
    }


def update_serverless_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Persists the Settings toggle for the wake-up catch-up."""

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if "serverless_catchup_enabled" in payload:
            state["serverless_catchup_enabled"] = _bool(
                payload.get("serverless_catchup_enabled"), True
            )
        return serverless_settings(state)

    return _mutate(mutator)


def request_wake() -> dict[str, Any]:
    """Records a wake-up tick and decides whether the queue should run.

    ``dispatch`` is true only when the feature is enabled and the last
    tick is older than ``WAKE_MIN_INTERVAL_SECONDS``. The caller then
    processes the queue in the background and returns immediately.
    """
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        settings = serverless_settings(state)
        if not settings["serverless_catchup_enabled"]:
            return {**settings, "dispatch": False, "reason": "disabled"}
        last = _parse_dt(settings["last_catchup_tick"])
        if last and now - last < timedelta(seconds=WAKE_MIN_INTERVAL_SECONDS):
            return {**settings, "dispatch": False, "reason": "throttled"}
        state["last_catchup_tick"] = _iso(now)
        return {
            "serverless_catchup_enabled": True,
            "last_catchup_tick": state["last_catchup_tick"],
            "dispatch": True,
            "reason": "ok",
        }

    return _mutate(mutator)


def _reschedule_outside_window(
    state: dict[str, Any], campaign: dict[str, Any], now: datetime
) -> None:
    """Moves overdue scheduled rows to the next open sending window.

    A recipient whose ``scheduled_at`` is already in the past must not be
    sent outside the window, and leaving the old timestamp in place would
    make the report look permanently overdue.
    """
    start = _window_start(campaign, now)
    campaign_id = campaign.get("id")
    moved = 0
    for recipient in state["recipients"]:
        if recipient.get("campaign_id") != campaign_id:
            continue
        if recipient.get("status") != "scheduled":
            continue
        scheduled_at = _parse_dt(recipient.get("scheduled_at"))
        if scheduled_at and scheduled_at > now:
            continue
        recipient["scheduled_at"] = _iso(start)
        recipient["updated_at"] = _iso(now)
        moved += 1
    if moved:
        local = start.astimezone(_timezone(campaign)).strftime(
            "%Y-%m-%d %H:%M"
        )
        _add_event(
            state,
            campaign,
            None,
            "rescheduled",
            f"{moved} overdue send(s) moved to the next window: {local}.",
            now,
        )


def _repair_fabricated_gid(campaign: dict[str, Any]) -> None:
    """One-time repair for campaigns saved by an older app version.

    That version prefilled the gid field with "0", so a pasted URL such as
    ``.../edit?gid=679250682`` was stored with the fabricated 0 and the URL's
    real gid was never read. Only a stored "0" that was never confirmed by the
    operator is repaired, and only once per campaign (the marker below): after
    that, an operator who deliberately sets 0 keeps it. gid 0 itself stays a
    valid value everywhere -- it is only the *fabricated* 0 that is dropped.

    * URL has an explicit gid -> adopt it (the value the user actually pasted).
    * URL has no gid -> None, so the first tab is read instead of a 0 that the
      old form invented and that may not even exist on the sheet.
    * URL says ``gid=0`` -> 0 was deliberate, keep it.
    """
    if campaign.get("sheet_gid_repaired"):
        return
    campaign["sheet_gid_repaired"] = True
    if str(campaign.get("sheet_gid") or "") != "0":
        return
    url = str(campaign.get("sheet_url") or "")
    if not url:
        return
    try:
        from .sheets import parse_sheet_url

        _, url_gid = parse_sheet_url(url)
    except Exception:
        return
    if url_gid and url_gid != "0":
        logger.info(
            "Campaign %s: replacing fabricated gid 0 with gid %s from its sheet URL",
            campaign.get("id", "?"),
            url_gid,
        )
        campaign["sheet_gid"] = url_gid
    elif not url_gid:
        logger.info(
            "Campaign %s: dropping fabricated gid 0 (its sheet URL has no gid); "
            "the first tab will be used",
            campaign.get("id", "?"),
        )
        campaign["sheet_gid"] = None


def _sheet_gid(value: Any) -> str | None:
    """Normalises a submitted gid: blank means "not set" (None), never 0.

    An explicit 0 is preserved because gid 0 is a real first tab.
    """
    text = str(value or "").strip()[:20]
    return text or None


def _resolve_sheet_gid(value: Any, sheet_url: str) -> str | None:
    """Resolves the gid a campaign targets, at write time.

    A gid typed into the form wins. Otherwise the gid in the pasted URL
    (``?gid=`` or ``#gid=``) is stored on the campaign, so the record states
    which tab it targets instead of every read re-parsing the URL. No gid
    anywhere means None (first tab).
    """
    explicit = _sheet_gid(value)
    if explicit:
        return explicit
    url = str(sheet_url or "")
    if not url:
        return None
    try:
        from .sheets import parse_sheet_url

        _, url_gid = parse_sheet_url(url)
    except Exception:
        return None
    return url_gid or None


def _campaign_defaults(campaign: dict[str, Any]) -> dict[str, Any]:
    campaign.setdefault("id", _new_id("cmp"))
    campaign.setdefault("status", "draft")
    campaign.setdefault("sheet_url", "")
    # A missing gid means "use whatever the sheet URL points at" (the URL's
    # ?gid=/#gid= is parsed later). 0 is a real gid, so never invent it here.
    campaign.setdefault("sheet_gid", None)
    _repair_fabricated_gid(campaign)
    campaign.setdefault("sheet_tab", "")
    campaign.setdefault("mapping", dict(DEFAULT_MAPPING))
    campaign.setdefault("sender_id", "")
    campaign.setdefault("template_id", "")
    campaign.setdefault("brand_id", "")
    campaign.setdefault("timezone", "UTC")
    campaign.setdefault("use_ai", False)
    campaign.setdefault("ai_prompt", "")
    campaign.setdefault("weekdays_only", False)
    campaign.setdefault("auto_complete", True)
    campaign.setdefault("unsubscribe_base_url", "")
    followups = campaign.get("followups")
    if not isinstance(followups, list):
        followups = []
    campaign["followups"] = followups
    campaign["followup_enabled"] = _bool(
        campaign.get("followup_enabled"), bool(followups)
    )
    campaign.setdefault("created_at", _iso())
    campaign["hourly_limit"] = _int(
        campaign.get("hourly_limit"), config.CAMPAIGN_DEFAULT_HOURLY_LIMIT, 1, 100
    )
    campaign["daily_limit"] = _int(
        campaign.get("daily_limit"), config.CAMPAIGN_DEFAULT_DAILY_LIMIT, 1, 500
    )
    campaign["delay_min_minutes"] = _float(
        campaign.get("delay_min_minutes"), float(config.CAMPAIGN_DEFAULT_DELAY_MIN), 1, 240
    )
    campaign["delay_max_minutes"] = max(
        campaign["delay_min_minutes"],
        _float(
            campaign.get("delay_max_minutes"),
            float(config.CAMPAIGN_DEFAULT_DELAY_MAX),
            1,
            240,
        ),
    )
    campaign["work_start_hour"] = _int(
        campaign.get("work_start_hour"), 9, 0, 23
    )
    campaign["work_end_hour"] = _int(
        campaign.get("work_end_hour"), 18, 1, 24
    )
    if campaign["work_end_hour"] <= campaign["work_start_hour"]:
        campaign["work_end_hour"] = min(24, campaign["work_start_hour"] + 1)
    mapping = campaign.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        mapping = dict(DEFAULT_MAPPING)
    campaign["mapping"] = {
        field: str(mapping.get(field) or "") for field in TARGET_FIELDS
    }
    return campaign


def _timezone(campaign: dict[str, Any]) -> ZoneInfo:
    name = str(campaign.get("timezone") or "UTC").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def _within_working_hours(campaign: dict[str, Any], moment: datetime) -> bool:
    local = moment.astimezone(_timezone(campaign))
    if campaign.get("weekdays_only") and local.weekday() >= 5:
        return False
    start = int(campaign.get("work_start_hour", 9))
    end = int(campaign.get("work_end_hour", 18))
    return start <= local.hour < end


def _window_start(campaign: dict[str, Any], moment: datetime) -> datetime:
    """Returns the next moment inside the campaign's working window."""
    if _within_working_hours(campaign, moment):
        return moment
    tz = _timezone(campaign)
    local = moment.astimezone(tz)
    start_hour = int(campaign.get("work_start_hour", 9))
    for day_offset in range(0, 9):
        day = (local + timedelta(days=day_offset)).replace(
            hour=start_hour, minute=random.randint(0, 9), second=0, microsecond=0
        )
        if day_offset == 0 and day <= local:
            continue
        if campaign.get("weekdays_only") and day.weekday() >= 5:
            continue
        return day.astimezone(timezone.utc)
    return moment


def _next_send_time(campaign: dict[str, Any], base: datetime) -> datetime:
    # An overdue base (for example after a serverless sleep) must not push the
    # send further into the future. Clamp it to now so the window check below
    # decides whether the message can go out immediately.
    now = _now()
    if base < now:
        base = now
    low = float(campaign.get("delay_min_minutes", 4))
    high = float(campaign.get("delay_max_minutes", 12))
    delay = random.uniform(low, high)
    candidate = base + timedelta(minutes=delay)
    if not _within_working_hours(campaign, candidate):
        candidate = _window_start(campaign, candidate) + timedelta(
            minutes=random.randint(0, 5)
        )
    return candidate


def _initial_send_time(campaign: dict[str, Any]) -> datetime:
    now = _now()
    # The first message of a campaign can go out immediately; subsequent
    # messages get the randomized delay window.
    return now if _within_working_hours(campaign, now) else _window_start(campaign, now)


# ---------------------------------------------------------------------------
# Public views
# ---------------------------------------------------------------------------

def public_sender(sender: dict[str, Any]) -> dict[str, Any]:
    secret_keys = {
        "password",
        "oauth_token",
        "gmail_refresh_token",
        "gmail_client_secret",
    }
    view = {key: value for key, value in sender.items() if key not in secret_keys}
    view["has_password"] = bool(sender.get("password"))
    view["has_oauth_token"] = bool(
        sender.get("oauth_token") or sender.get("gmail_refresh_token")
    )
    view["domain"] = (sender.get("email") or "").rsplit("@", 1)[-1].lower()
    # Older JSON rows have no warm-up fields; expose the defaults without
    # writing them back, so a pre-migration sender keeps full volume.
    view.setdefault("warmup_started_at", None)
    view.setdefault("warmup_disabled", False)
    # Older JSON rows predate IMAP tracking; expose the defaults without
    # writing them back so the sender editor and health line render cleanly.
    view.setdefault("imap_host", "")
    view.setdefault("imap_port", 0)
    view.setdefault("imap_security", "")
    view.setdefault("imap_username", "")
    view.setdefault("imap_enabled", False)
    view.setdefault("imap_folders", [])
    view.setdefault("reply_inbox_sender_id", "")
    view.setdefault("last_imap_checked_at", None)
    view.setdefault("last_imap_error", None)
    view.setdefault("last_imap_error_kind", None)
    view.setdefault("last_imap_uid", None)
    view.setdefault("imap_processed_ids", [])
    view.setdefault("gmail_push_enabled", False)
    view.setdefault("gmail_pubsub_topic", "")
    view.setdefault("gmail_watch_labels", [])
    view.setdefault("gmail_watch_status", None)
    view.setdefault("gmail_watch_expiration", None)
    view.setdefault("gmail_watch_updated_at", None)
    view.setdefault("gmail_history_id", None)
    view.setdefault("gmail_last_synced_at", None)
    view.setdefault("gmail_last_error", None)
    # Keep the curve in one place: clients render these values instead of
    # re-deriving the cap, so the API and the queue can never disagree.
    view["warmup_active"] = warmup.warmup_active(sender)
    view["warmup_days_remaining"] = warmup.warmup_days_remaining(sender)
    view["effective_daily_cap"] = warmup.effective_daily_cap(sender)
    return view


def _sender_caps_allow(
    state: dict[str, Any], sender: dict[str, Any], now: datetime
) -> bool:
    hourly_cap = int(sender.get("hourly_limit") or 0)
    daily_cap = warmup.effective_daily_cap(sender)
    if not hourly_cap and not daily_cap:
        return True
    sender_id = sender.get("id")
    stamps = _send_times(
        [item for item in state["recipients"] if item.get("sender_id") == sender_id]
    )
    if hourly_cap and sum(1 for stamp in stamps if stamp > now - timedelta(hours=1)) >= hourly_cap:
        return False
    if daily_cap:
        zone = _timezone({"timezone": sender.get("timezone") or "UTC"})
        local_today = now.astimezone(zone).date()
        todays = [stamp for stamp in stamps if stamp.astimezone(zone).date() == local_today]
        if len(todays) >= daily_cap:
            return False
    return True


def _campaign_counts(state: dict[str, Any], campaign: dict[str, Any]) -> dict[str, int]:
    counts = Counter(
        recipient.get("status", "queued")
        for recipient in state["recipients"]
        if recipient.get("campaign_id") == campaign.get("id")
    )
    sent = sum(counts[status] for status in SENT_STATUSES)
    pending_followup = counts["awaiting_followup"]
    replied = counts[REPLIED_STATUS]
    total = sum(counts.values())
    return {
        "total": total,
        "queued": counts["queued"],
        "scheduled": counts["scheduled"],
        "sending": counts["sending"],
        "stale": counts["stale"],
        # "sent" is the successful-send total; awaiting_followup rows already
        # had their initial send. "fully_sent" excludes those still pending a
        # follow-up and adds replied rows back in (they also received the
        # initial email), so the reply rate cannot exceed 100%.
        "sent": sent,
        "fully_sent": sent - pending_followup + replied,
        "delivered": counts["sent"],
        "awaiting_followup": pending_followup,
        "pending_followup": pending_followup,
        "replied": replied,
        "inboxed": counts["inboxed"],
        "spam_alert": counts["spam_alert"],
        "bounced": counts["bounced"],
        "failed": counts["failed"],
        "skipped": counts["skipped"],
        # Deduplicated rows were never sent and never failed; they get their own
        # bucket so the report tile and the failed count stay honest.
        "deduped": counts[DEDUPED_STATUS],
        "remaining": counts["queued"] + counts["scheduled"],
    }


def campaign_summary(state: dict[str, Any], campaign: dict[str, Any]) -> dict[str, Any]:
    sender = _find(state["senders"], campaign.get("sender_id", ""))
    template = _find(state["templates"], campaign.get("template_id", ""))
    brand = _find(state["brands"], campaign.get("brand_id", ""))
    recipients = [
        recipient
        for recipient in state["recipients"]
        if recipient.get("campaign_id") == campaign.get("id")
    ]
    scheduled = [
        recipient
        for recipient in recipients
        if recipient.get("status") == "scheduled" and recipient.get("scheduled_at")
    ]
    scheduled.sort(key=lambda recipient: recipient.get("scheduled_at", ""))
    counts = _campaign_counts(state, campaign)
    recent = [
        event
        for event in state["events"]
        if event.get("campaign_id") == campaign.get("id")
    ][-5:]
    summary = copy.deepcopy(campaign)
    summary["mapping"] = dict(campaign.get("mapping") or {})
    summary["stats"] = counts
    summary["sender_email"] = sender.get("email", "") if sender else ""
    summary["sender_name"] = sender.get("name", "") if sender else ""
    summary["template_name"] = template.get("name", "") if template else ""
    summary["brand_name"] = brand.get("name", "") if brand else ""
    summary["next_send_at"] = scheduled[0].get("scheduled_at") if scheduled else ""
    summary["recent_events"] = recent
    return summary


def list_campaigns() -> list[dict[str, Any]]:
    state = load_state()
    return [campaign_summary(state, campaign) for campaign in state["campaigns"]]


# ---------------------------------------------------------------------------
# Send-level helpers
# ---------------------------------------------------------------------------

PLACEHOLDER_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
PLACEHOLDER_LABELS = {
    "firstname": "first_name",
    "first": "first_name",
    "name": "first_name",
    "position": "position",
    "jobtitle": "position",
    "title": "position",
    "role": "position",
    "companyname": "company_name",
    "company": "company_name",
    "organization": "company_name",
    "personalemail": "personal_email",
    "businessemail": "business_email",
    "email": "email",
    "brandname": "brand_name",
    "brand": "brand_name",
    "branddomain": "brand_domain",
    "website": "brand_website",
    "sendername": "sender_name",
    "senderemail": "sender_email",
}


def _placeholder_key(raw: str) -> str:
    compact = re.sub(r"[^a-z0-9]", "", raw.lower())
    return PLACEHOLDER_LABELS.get(compact, compact)


def render_template(
    template: str,
    recipient: dict[str, Any],
    campaign: dict[str, Any],
    brand: dict[str, Any] | None = None,
    sender: dict[str, Any] | None = None,
) -> str:
    brand = brand or {}
    sender = sender or {}
    values = {
        "first_name": recipient.get("first_name") or "there",
        "position": recipient.get("position", ""),
        "company_name": recipient.get("company_name", ""),
        "personal_email": recipient.get("personal_email", ""),
        "business_email": recipient.get("business_email", ""),
        "email": recipient.get("email", ""),
        "brand_name": brand.get("name") or campaign.get("name", ""),
        "brand_domain": brand.get("domain", ""),
        "brand_website": brand.get("website", ""),
        "sender_name": sender.get("name") or config.SENDER_NAME,
        "sender_email": sender.get("email", ""),
    }

    def replace(match: re.Match) -> str:
        return str(values.get(_placeholder_key(match.group(1)), ""))

    rendered = PLACEHOLDER_RE.sub(replace, template or "")
    # Collapse the double spaces left by empty optional values.
    return re.sub(r"[ \t]{2,}", " ", rendered).strip()


def _unsubscribe_base(campaign: dict[str, Any]) -> str:
    return (campaign.get("unsubscribe_base_url") or config.APP_BASE_URL or "").rstrip("/")


def followup_subject(original: str) -> str:
    """Prefixes exactly one "Re:" so every follow-up stays in one thread."""
    original = (original or "").strip()
    if original.lower().startswith("re:"):
        return original
    return f"Re: {original}" if original else "Re:"


# ---------------------------------------------------------------------------
# Queue: claim, send, finish
# ---------------------------------------------------------------------------

def _assert_queue_backend() -> None:
    """Refuses to run the queue without a shared backend outside development.

    The file fallback keeps state in one process-local file with a threading lock,
    so two instances (or two cron invocations) would claim the same recipient and
    send it twice. That is safe for a single local process only.
    """
    if config.IS_DEVELOPMENT or config.DATABASE_URL:
        return
    raise RuntimeError(
        "DATABASE_URL is required outside development: the file-backed queue "
        f"({config.OUTREACH_FILE}) cannot coordinate claims between processes, so "
        "concurrent workers or cron ticks would double-send the same recipient. "
        "Set DATABASE_URL to a shared PostgreSQL database, or run with "
        "APP_ENV=development for a single local process."
    )


def _mark_deduped(
    state: dict[str, Any],
    campaign: dict[str, Any],
    recipient: dict[str, Any],
    existing: dict[str, Any],
    now: datetime,
) -> None:
    """Terminally skips a recipient another campaign already pitched.

    The row is never sent, never consumes a cap, and is not counted as failed.
    ``deduped_by_campaign`` keeps the winner's identity for the report tooltip.
    """
    pitched_at = str(existing.get("sent_at") or "")
    # A same-tick reservation has no sent_at yet; the dedup date is still today.
    pitched_date = pitched_at[:10] if len(pitched_at) >= 10 else _iso(now)[:10]
    winner_name = (
        str(existing.get("campaign_name") or "")
        or str(existing.get("campaign_id") or "")
        or "another campaign"
    )
    recipient["status"] = DEDUPED_STATUS
    recipient["deduped_by_campaign"] = existing.get("campaign_id") or ""
    recipient["deduped_by_campaign_name"] = winner_name
    recipient["deduped_by_status"] = existing.get("status") or "sent"
    recipient["deduped_at"] = _iso(now)
    recipient["scheduled_at"] = ""
    recipient["sequence_complete"] = True
    recipient["next_followup_at"] = None
    recipient["updated_at"] = _iso(now)
    _add_event(
        state,
        campaign,
        recipient,
        DEDUPED_STATUS,
        f"Deduplicated: already pitched in {winner_name} on {pitched_date}",
        now,
    )
    logger.info(
        "Deduplicated %s in campaign %s: already pitched by %s",
        recipient.get("email", "?"),
        campaign.get("id", "?"),
        existing.get("campaign_id", "?"),
    )


def claim_due(
    per_campaign: int = 1, max_claims: int | None = None
) -> list[dict[str, Any]]:
    """Atomically claims due recipients and marks them as sending."""
    now = _now()

    def mutator(state: dict[str, Any]) -> list[dict[str, Any]]:
        claims: list[dict[str, Any]] = []
        limits = _sending_limits(state)
        usage = _sending_usage(state, now)
        remaining = min(
            limits["hourly_limit"] - usage["sent_last_hour"],
            limits["daily_limit"] - usage["sent_today"],
        )
        if max_claims is not None:
            # Claims beyond what this tick will send would sit in "sending"
            # (holding a ledger reservation) until they go stale.
            remaining = min(remaining, max_claims)
        if remaining <= 0:
            return claims
        for campaign in state["campaigns"]:
            if len(claims) >= remaining:
                break
            if campaign.get("status") != "running":
                continue
            if not _within_working_hours(campaign, now):
                # Overdue rows wait for the window instead of sending early;
                # moving them forward also keeps the report's next-send honest.
                _reschedule_outside_window(state, campaign, now)
                continue
            sender = _find(state["senders"], campaign.get("sender_id", ""))
            template = _find(state["templates"], campaign.get("template_id", ""))
            if not sender or not template:
                continue
            if not _sender_caps_allow(state, sender, now):
                continue
            brand = _find(state["brands"], campaign.get("brand_id", "")) or {}

            recipients = [
                recipient
                for recipient in state["recipients"]
                if recipient.get("campaign_id") == campaign.get("id")
            ]
            for recipient in recipients:
                if recipient.get("status") != "sending":
                    continue
                claimed_at = _parse_dt(recipient.get("claimed_at"))
                if not claimed_at:
                    continue
                age = now - claimed_at
                if age > timedelta(minutes=UNCONFIRMED_CLAIM_MINUTES):
                    if int(recipient.get("followup_step") or 0) > 0:
                        # The pitch was delivered earlier; only the follow-up is
                        # unconfirmed, so the row must not become retryable.
                        recipient["status"] = "sent"
                        recipient["sequence_complete"] = True
                        recipient["next_followup_at"] = None
                        recipient["sequence_stop_reason"] = (
                            "Follow-up send was never confirmed; sequence stopped."
                        )
                    else:
                        recipient["status"] = "failed"
                    recipient["error"] = "unconfirmed"
                    recipient["updated_at"] = _iso(now)
                    _add_event(
                        state,
                        campaign,
                        recipient,
                        "failed",
                        "Send result was never confirmed after the second window; "
                        "reported failed as unconfirmed (it may still have been delivered).",
                        now,
                    )
                elif age > timedelta(minutes=STALE_CLAIM_MINUTES):
                    # Not failed yet: hold the row out of retry and out of the
                    # failed count until the second window expires.
                    recipient["status"] = "stale"
                    recipient["error"] = "Awaiting send confirmation."
                    recipient["updated_at"] = _iso(now)
                    _add_event(
                        state,
                        campaign,
                        recipient,
                        "stale",
                        "Send is unconfirmed past the first window; not reported "
                        "as failed until the second window expires.",
                        now,
                    )

            sent_stamps = _send_times(recipients)
            tz = _timezone(campaign)
            today = now.astimezone(tz).date()
            hour_count = sum(1 for stamp in sent_stamps if stamp > now - timedelta(hours=1))
            day_count = sum(1 for stamp in sent_stamps if stamp.astimezone(tz).date() == today)
            if hour_count >= int(campaign.get("hourly_limit", 1)):
                continue
            if day_count >= int(campaign.get("daily_limit", 1)):
                continue

            followups = _followup_steps(campaign)
            # Each candidate is (due_at, recipient, is_followup). Follow-ups
            # and initial sends share one claim path, so every send consumes the
            # same campaign/sender budget and pacing.
            candidates: list[tuple[datetime, dict[str, Any], bool]] = []
            # Follow-ups wait out the same random gap as initial sends.
            pace_gate = _parse_dt(campaign.get("next_send_not_before"))
            for recipient in recipients:
                if recipient.get("sequence_complete"):
                    continue
                step = int(recipient.get("followup_step") or 0)
                if step >= len(followups):
                    if recipient.get("status") == "awaiting_followup":
                        recipient["status"] = "sent"
                        recipient["sequence_complete"] = True
                        recipient["next_followup_at"] = None
                        recipient["updated_at"] = _iso(now)
                    continue
                next_at = _parse_dt(recipient.get("next_followup_at"))
                if not next_at or next_at > now:
                    continue
                status_now = recipient.get("status")
                if status_now in {"sending", "stale"}:
                    continue
                replied = has_replied(recipient)
                if replied or status_now in FOLLOWUP_SUPPRESSING_STATUSES:
                    reason = "reply detected" if replied else f"status {status_now}"
                    recipient["sequence_complete"] = True
                    recipient["next_followup_at"] = None
                    recipient["sequence_stop_reason"] = (
                        f"Follow-up sequence stopped: {reason}."
                    )
                    recipient["updated_at"] = _iso(now)
                    _add_event(
                        state,
                        campaign,
                        recipient,
                        "followup_suppressed",
                        recipient["sequence_stop_reason"],
                        now,
                    )
                    logger.info(
                        "Follow-up suppressed for %s in campaign %s: %s",
                        recipient.get("email", "?"),
                        campaign.get("id", "?"),
                        reason,
                    )
                    continue
                if status_now not in SENT_STATUSES:
                    continue
                if pace_gate and pace_gate > now:
                    continue
                candidates.append((next_at, recipient, True))

            scheduled = [
                recipient
                for recipient in recipients
                if recipient.get("status") == "scheduled"
            ]
            # Past-due rows are due, not deferred: the working-window check
            # above already guarantees the queue is open right now.
            due = [
                recipient
                for recipient in scheduled
                if (_parse_dt(recipient.get("scheduled_at")) or now) <= now
            ]
            due.sort(key=lambda recipient: recipient.get("scheduled_at", ""))
            if not due:
                if scheduled or any(
                    recipient.get("status") == "sending" for recipient in recipients
                ):
                    # A future send is already planned, or one is in flight.
                    pass
                else:
                    queued = [
                        recipient
                        for recipient in recipients
                        if recipient.get("status") == "queued"
                    ]
                    queued.sort(
                        key=lambda recipient: (
                            recipient.get("created_at", ""),
                            recipient.get("id", ""),
                        )
                    )
                    if not queued:
                        if campaign.get("auto_complete") and recipients and all(
                            recipient.get("status") in CAMPAIGN_DONE_STATUSES
                            for recipient in recipients
                        ):
                            campaign["status"] = "completed"
                            campaign["completed_at"] = _iso(now)
                    else:
                        due = [queued[0]]
                        due[0]["status"] = "scheduled"
                        due[0]["scheduled_at"] = _iso(now)

            for recipient in due:
                candidates.append(
                    ((_parse_dt(recipient.get("scheduled_at")) or now), recipient, False)
                )
            candidates.sort(key=lambda item: item[0])
            if not candidates:
                continue

            # A deduplicated recipient never sends, so it must not consume the
            # campaign's send slot: the next candidate gets its turn instead.
            claimed_here = 0
            guard = 0
            guard_limit = len(candidates) + per_campaign
            while candidates and len(claims) < remaining and claimed_here < per_campaign:
                guard += 1
                if guard > guard_limit:
                    break
                _, recipient, is_followup = candidates.pop(0)
                if is_followup:
                    step = int(recipient.get("followup_step") or 0)
                    if step >= len(followups):
                        continue
                    step_config = followups[step]
                    claim_template = _find(
                        state["templates"], str(step_config.get("template_id") or "")
                    )
                    if not claim_template:
                        recipient["sequence_complete"] = True
                        recipient["next_followup_at"] = None
                        recipient["sequence_stop_reason"] = (
                            "Follow-up template no longer exists; sequence stopped."
                        )
                        recipient["updated_at"] = _iso(now)
                        _add_event(
                            state,
                            campaign,
                            recipient,
                            "followup_suppressed",
                            recipient["sequence_stop_reason"],
                            now,
                        )
                        continue
                    claim_sender = (
                        _find(state["senders"], str(recipient.get("sender_id") or ""))
                        or sender
                    )
                    previous_message_id = str(recipient.get("message_id") or "")
                    references = [
                        str(item)
                        for item in recipient.get("thread_references") or []
                        if item
                    ]
                    new_message_id = _message_id_for(claim_sender)
                    thread_index = str(
                        recipient.get("thread_index") or ""
                    ) or message_id_store.generate_thread_index()
                    references.append(new_message_id)
                    recipient["followup_step"] = step + 1
                    recipient["thread_references"] = references
                    recipient["message_id"] = new_message_id
                    recipient["thread_index"] = thread_index
                    recipient["thread_index_prefix"] = (
                        message_id_store.thread_index_guid_prefix(thread_index)
                    )
                    original_subject = str(recipient.get("subject") or "").strip()
                    if not original_subject:
                        original_subject = render_template(
                            template.get("subject", ""),
                            recipient,
                            campaign,
                            brand,
                            sender,
                        )
                    claim_subject = followup_subject(original_subject)
                    in_reply_to = previous_message_id
                    references_header = " ".join(references)
                else:
                    claim_sender = sender
                    claim_template = template
                    new_message_id = _message_id_for(sender)
                    thread_index = str(
                        recipient.get("thread_index") or ""
                    ) or message_id_store.generate_thread_index()
                    recipient["message_id"] = new_message_id
                    recipient["thread_index"] = thread_index
                    recipient["thread_index_prefix"] = (
                        message_id_store.thread_index_guid_prefix(thread_index)
                    )
                    if not recipient.get("thread_references"):
                        recipient["thread_references"] = [new_message_id]
                    recipient["followup_step"] = int(
                        recipient.get("followup_step") or 0
                    )
                    recipient["sequence_complete"] = False
                    recipient["next_followup_at"] = None
                    recipient["sequence_stop_reason"] = ""
                    claim_subject = ""
                    in_reply_to = ""
                    references_header = ""

                # Cross-campaign dedup applies only to the initial email. A
                # follow-up belongs to the campaign that won the address, so the
                # ledger is never consulted for step > 0.
                if not is_followup and int(recipient.get("followup_step") or 0) == 0:
                    normalized = pitch_ledger.normalize_email(recipient.get("email"))
                    existing_pitch = (
                        pitch_ledger.find_pitch(normalized, state=state)
                        if normalized
                        else None
                    )
                    if (
                        existing_pitch
                        and existing_pitch.get("campaign_id") != campaign.get("id")
                    ):
                        _mark_deduped(state, campaign, recipient, existing_pitch, now)
                        continue
                    if not existing_pitch and normalized:
                        # Reserve before the message leaves: the INSERT/state
                        # write is the atomic gate, so two campaigns cannot
                        # both claim this address.
                        won, existing_pitch = pitch_ledger.reserve_pitch(
                            normalized,
                            campaign.get("id", ""),
                            campaign.get("name", ""),
                            recipient.get("id", ""),
                            new_message_id,
                            state=state,
                        )
                        if (
                            not won
                            and existing_pitch
                            and existing_pitch.get("campaign_id") != campaign.get("id")
                        ):
                            _mark_deduped(
                                state, campaign, recipient, existing_pitch, now
                            )
                            continue

                recipient["status"] = "sending"
                recipient["sender_id"] = claim_sender.get("id", "")
                recipient["reply_inbox_sender_id"] = (reply_inbox_sender(state, claim_sender) or claim_sender).get("id", "")
                recipient["claimed_at"] = _iso(now)
                recipient["attempts"] = int(recipient.get("attempts") or 0) + 1
                recipient["updated_at"] = _iso(now)
                campaign["last_activity_at"] = _iso(now)
                # Persist the outbound Message-ID + Thread-Index before SMTP handoff
                # so even a reply arriving mid-send matches via thread headers.
                message_id_store.record_sent_message(
                    state,
                    message_id=new_message_id,
                    recipient_id=str(recipient.get("id") or ""),
                    campaign_id=str(campaign.get("id") or ""),
                    sender_id=str(claim_sender.get("id") or ""),
                    email=str(recipient.get("email") or ""),
                    subject=claim_subject,
                    sent_at=_iso(now),
                    thread_index=thread_index,
                    references=list(recipient.get("thread_references") or []),
                )
                claims.append(
                    {
                        "campaign": copy.deepcopy(campaign),
                        "recipient": copy.deepcopy(recipient),
                        "sender": copy.deepcopy(claim_sender),
                        "reply_to": reply_inbox_email(state, claim_sender),
                        "template": copy.deepcopy(claim_template),
                        "brand": copy.deepcopy(brand),
                        "subject": claim_subject,
                        "message_id": new_message_id,
                        "in_reply_to": in_reply_to,
                        "references": references_header,
                        "thread_index": thread_index,
                        "is_followup": is_followup,
                        "followup_step": recipient["followup_step"],
                    }
                )
                claimed_here += 1
        return claims

    return _mutate(mutator)


def _add_event(
    state: dict[str, Any],
    campaign: dict[str, Any] | None,
    recipient: dict[str, Any] | None,
    event_type: str,
    message: str,
    moment: datetime | None = None,
) -> None:
    event = {
        "id": _new_id("evt"),
        "campaign_id": (campaign or {}).get("id", ""),
        "recipient_id": (recipient or {}).get("id", ""),
        "email": (recipient or {}).get("email", ""),
        "type": event_type,
        "message": (message or "")[:500],
        "at": _iso(moment),
    }
    state["events"].append(event)
    if len(state["events"]) > MAX_EVENTS:
        state["events"] = state["events"][-MAX_EVENTS:]


def finish_send(
    campaign_id: str,
    recipient_id: str,
    status: str,
    error: str = "",
    subject: str = "",
    message_id: str = "",
    thread_references: list[str] | None = None,
    thread_index: str = "",
) -> dict[str, Any]:
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        campaign = _find(state["campaigns"], campaign_id)
        recipient = _find(state["recipients"], recipient_id)
        if not campaign or not recipient:
            return {"ok": False}
        logger.info(
            "[SEND] recipient=%s message_id=%s status=%s campaign=%s",
            recipient.get("email", "?"),
            message_id or recipient.get("message_id") or "-",
            status,
            campaign_id,
        )
        reply_detected = has_replied(recipient)
        followup_failed = (
            status == "failed" and int(recipient.get("followup_step") or 0) > 0
        )
        recipient["status"] = REPLIED_STATUS if reply_detected else status
        if followup_failed and not reply_detected:
            # The pitch itself was delivered; "failed" would make requeue()
            # restart the sequence and pitch the address a second time.
            recipient["status"] = "sent"
        recipient["updated_at"] = _iso(now)
        recipient["error"] = "" if reply_detected else (error or "")[:500]
        if status in SENT_STATUSES:
            recipient["sent_at"] = _iso(now)
            cutoff = now - timedelta(hours=SEND_STAMP_KEEP_HOURS)
            recipient["send_stamps"] = [
                stamp
                for stamp in (recipient.get("send_stamps") or [])
                if (_parse_dt(stamp) or cutoff) > cutoff
            ] + [_iso(now)]
        if subject:
            recipient["subject"] = subject[:300]
        if message_id:
            recipient["message_id"] = message_id
        if thread_references is not None:
            recipient["thread_references"] = list(thread_references)
        if thread_index:
            recipient["thread_index"] = thread_index
            recipient["thread_index_prefix"] = (
                message_id_store.thread_index_guid_prefix(thread_index)
            )
        if status in SENT_STATUSES and (message_id or recipient.get("message_id")):
            message_id_store.record_sent_message(
                state,
                message_id=str(message_id or recipient.get("message_id") or ""),
                recipient_id=recipient_id,
                campaign_id=campaign_id,
                sender_id=str(recipient.get("sender_id") or ""),
                email=str(recipient.get("email") or ""),
                subject=str(recipient.get("subject") or subject or ""),
                sent_at=str(recipient.get("sent_at") or _iso(now)),
                thread_index=str(recipient.get("thread_index") or thread_index or ""),
                references=list(recipient.get("thread_references") or []),
            )

        if reply_detected:
            recipient["sequence_complete"] = True
            recipient["next_followup_at"] = None
            recipient["sequence_stop_reason"] = (
                recipient.get("sequence_stop_reason")
                or "Follow-up sequence stopped: reply detected."
            )
        elif status in SENT_STATUSES:
            followups = _followup_steps(campaign)
            step = int(recipient.get("followup_step") or 0)
            if followups and step < len(followups):
                try:
                    delay_days = int(followups[step].get("delay_days") or 0)
                except (AttributeError, TypeError, ValueError):
                    delay_days = 0
                if delay_days > 0:
                    recipient["next_followup_at"] = _iso(now + timedelta(days=delay_days))
                    recipient["sequence_complete"] = False
                    # The last send succeeded, but another step is queued.
                    recipient["status"] = "awaiting_followup"
                else:
                    recipient["sequence_complete"] = True
                    recipient["next_followup_at"] = None
            else:
                recipient["sequence_complete"] = True
                recipient["next_followup_at"] = None
        elif status in FOLLOWUP_SUPPRESSING_STATUSES:
            # A bounce/failure on step k cancels every later step.
            recipient["sequence_complete"] = True
            recipient["next_followup_at"] = None
            if _followup_steps(campaign):
                reason = (error or "").strip() or f"status {status}"
                recipient["sequence_stop_reason"] = (
                    f"Follow-up sequence stopped: {reason}."
                )

        # Cross-campaign ledger: confirm the initial send, carry a bounce
        # forward for future campaigns, and release a failed reservation so
        # another campaign can still pitch the address.
        initial_send = int(recipient.get("followup_step") or 0) == 0
        ledger_email = recipient.get("email", "")
        if reply_detected:
            if status in SENT_STATUSES and initial_send:
                pitch_ledger.record_pitch(
                    ledger_email,
                    campaign_id,
                    campaign.get("name", ""),
                    recipient_id,
                    recipient.get("sent_at"),
                    message_id=str(recipient.get("message_id") or ""),
                    status="sent",
                    state=state,
                )
            pitch_ledger.mark_status(ledger_email, REPLIED_STATUS, state=state)
        elif status in SENT_STATUSES and initial_send:
            pitch_ledger.record_pitch(
                ledger_email,
                campaign_id,
                campaign.get("name", ""),
                recipient_id,
                recipient.get("sent_at"),
                message_id=str(recipient.get("message_id") or ""),
                status="sent",
                state=state,
            )
        elif status == "bounced":
            pitch_ledger.mark_status(ledger_email, "bounced", state=state)
            if initial_send and not recipient.get("sent_at"):
                pitch_ledger.release_pitch(ledger_email, campaign_id, state=state)
        elif status == "skipped" and initial_send:
            pitch_ledger.release_pitch(ledger_email, campaign_id, state=state)
        elif status == "failed" and initial_send:
            pitch_ledger.release_pitch(ledger_email, campaign_id, state=state)

        campaign["last_activity_at"] = _iso(now)

        recipients = [
            item
            for item in state["recipients"]
            if item.get("campaign_id") == campaign_id
        ]
        pace_gate: datetime | None = None
        if status in SENT_STATUSES and not reply_detected:
            pace_gate = _next_send_time(campaign, now)
            campaign["next_send_not_before"] = _iso(pace_gate)
            for item in recipients:
                scheduled_for = _parse_dt(item.get("scheduled_at"))
                if (
                    item.get("status") == "scheduled"
                    and scheduled_for
                    and scheduled_for < pace_gate
                ):
                    item["scheduled_at"] = _iso(pace_gate)
        if not any(item.get("status") == "scheduled" for item in recipients):
            queued = [
                item for item in recipients if item.get("status") == "queued"
            ]
            queued.sort(key=lambda item: (item.get("created_at", ""), item.get("id", "")))
            if queued and campaign.get("status") == "running":
                next_time = pace_gate or _next_send_time(campaign, now)
                queued[0]["status"] = "scheduled"
                queued[0]["scheduled_at"] = _iso(next_time)
                queued[0]["updated_at"] = _iso(now)
            elif (
                campaign.get("auto_complete")
                and recipients
                and all(item.get("status") in CAMPAIGN_DONE_STATUSES for item in recipients)
            ):
                campaign["status"] = "completed"
                campaign["completed_at"] = _iso(now)
        if not reply_detected:
            _add_event(state, campaign, recipient, status, error or subject, now)
        return {"ok": True, "status": recipient["status"]}

    return _mutate(mutator)


def process_queue(max_sends: int = 10) -> dict[str, Any]:
    """Sends every due message once. Safe to call from a worker or a cron."""
    _assert_queue_backend()
    if os.getenv("VERCEL") or not config.QUEUE_WORKER_ENABLED:
        # No resident reply watcher here, so apply pending replies before any
        # claim; otherwise a follow-up can go to someone who already answered.
        from . import reply_tracker

        try:
            reply_tracker.poll_due_senders()
        except Exception:
            logger.exception("Reply poll before queue run failed; continuing")
    claims = claim_due(max_claims=max_sends)
    results: list[dict[str, Any]] = []
    for claim in claims[:max_sends]:
        campaign = claim["campaign"]
        recipient = claim["recipient"]
        sender = claim["sender"]
        template = claim["template"]
        brand = claim["brand"]
        email = (recipient.get("email") or "").strip().lower()
        is_followup = bool(claim.get("is_followup"))
        message_id = claim.get("message_id") or _message_id_for(sender)
        in_reply_to = claim.get("in_reply_to") or ""
        references = claim.get("references") or ""
        thread_index = str(
            claim.get("thread_index") or recipient.get("thread_index") or ""
        )
        thread_references = list(
            recipient.get("thread_references") or [message_id]
        )
        if message_id not in thread_references:
            thread_references.append(message_id)

        try:
            if not email or not is_valid_format(email):
                finish_send(campaign["id"], recipient["id"], "skipped", "Invalid email address.")
                results.append({"email": email, "status": "skipped"})
                continue
            try:
                if suppressions.is_suppressed(email):
                    finish_send(
                        campaign["id"],
                        recipient["id"],
                        "skipped",
                        "Recipient is on the suppression list.",
                    )
                    results.append({"email": email, "status": "skipped"})
                    continue
            except Exception:
                logger.exception("Suppression lookup failed for %s", email)
                finish_send(
                    campaign["id"],
                    recipient["id"],
                    "failed",
                    "Could not verify the suppression list, so the send was skipped.",
                )
                results.append({"email": email, "status": "failed"})
                continue

            subject = claim.get("subject") or render_template(
                template.get("subject", ""), recipient, campaign, brand, sender
            )
            body = render_template(
                template.get("body", ""), recipient, campaign, brand, sender
            )
            # Follow-ups keep the original thread subject, so AI may only
            # personalise an initial send.
            if campaign.get("use_ai") and not is_followup:
                try:
                    from .llm import generate_campaign_email

                    generated = generate_campaign_email(
                        recipient, campaign, template, brand, sender
                    )
                    subject = generated.get("subject") or subject
                    body = generated.get("body") or body
                except Exception as error:
                    logger.warning("AI personalization failed for %s: %s", email, error)

            if not subject.strip() or not body.strip():
                finish_send(
                    campaign["id"],
                    recipient["id"],
                    "failed",
                    "Template produced an empty subject or body.",
                )
                results.append({"email": email, "status": "failed"})
                continue

            unsubscribe_url = ""
            base_url = _unsubscribe_base(campaign)
            if base_url:
                try:
                    unsubscribe_url = build_unsubscribe_url(email, base_url)
                except Exception:
                    logger.exception("Could not build unsubscribe link for %s", email)

            html = wrap_in_html(
                body, sender.get("name") or config.SENDER_NAME, unsubscribe_url or None
            )
            sending_account = decrypt_sender_account(sender)
            if claim.get("reply_to"):
                sending_account["reply_to"] = claim["reply_to"]
            if _record_replied_claim(recipient["id"]):
                results.append({"email": email, "status": REPLIED_STATUS})
                continue
            sent, send_error, kind = send_account_email(
                sending_account,
                email,
                subject,
                html,
                body,
                unsubscribe_url=unsubscribe_url or None,
                message_id=message_id,
                in_reply_to=in_reply_to or None,
                references=references or None,
                thread_index=thread_index or None,
            )
            status = "sent" if sent else ("bounced" if kind == "bounced" else "failed")
            finished = finish_send(
                campaign["id"],
                recipient["id"],
                status,
                "" if sent else send_error,
                subject,
                message_id=message_id if sent else "",
                thread_references=thread_references if sent else None,
                thread_index=thread_index if sent else "",
            )
            result_status = (
                finished.get("status", status)
                if isinstance(finished, dict)
                else status
            )
            results.append(
                {
                    "email": email,
                    "status": result_status,
                    "error": send_error,
                }
            )
        except Exception as error:
            logger.exception("Campaign send crashed for %s", email)
            try:
                finish_send(
                    campaign["id"],
                    recipient["id"],
                    "failed",
                    f"Unexpected send error: {error}",
                )
            except Exception:
                logger.exception("Could not record failed send for %s", email)
            results.append({"email": email, "status": "failed", "error": str(error)})
    return {"processed": len(results), "results": results}


# ---------------------------------------------------------------------------
# Campaign lifecycle
# ---------------------------------------------------------------------------

def _schedule_first(campaign: dict[str, Any], state: dict[str, Any], now: datetime) -> None:
    if not _within_working_hours(campaign, now):
        # Nothing can be claimed before the window opens, so leave rows queued:
        # "scheduled" would imply a send that is about to happen. claim_due()
        # promotes the first queued row once the window is open.
        return
    recipients = [
        recipient
        for recipient in state["recipients"]
        if recipient.get("campaign_id") == campaign.get("id")
    ]
    if any(
        recipient.get("status") in {"scheduled", "sending"} for recipient in recipients
    ):
        return
    queued = [recipient for recipient in recipients if recipient.get("status") == "queued"]
    queued.sort(key=lambda recipient: (recipient.get("created_at", ""), recipient.get("id", "")))
    if queued:
        queued[0]["status"] = "scheduled"
        queued[0]["scheduled_at"] = _iso(_initial_send_time(campaign))
        queued[0]["updated_at"] = _iso(now)


def start_campaign(campaign_id: str) -> dict[str, Any]:
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        campaign = _require(state["campaigns"], campaign_id, "Campaign")
        sender = _find(state["senders"], campaign.get("sender_id", ""))
        if not sender:
            raise OutreachError("Assign a sender account before starting the campaign.")
        if not _find(state["templates"], campaign.get("template_id", "")):
            raise OutreachError("Assign an email template before starting the campaign.")
        recipients = [
            recipient
            for recipient in state["recipients"]
            if recipient.get("campaign_id") == campaign_id
        ]
        if not recipients:
            raise OutreachError("This campaign has no leads yet. Sync the Google Sheet first.")
        if not any(recipient.get("status") == "queued" for recipient in recipients) and not any(
            recipient.get("status") == "scheduled" for recipient in recipients
        ):
            raise OutreachError("There are no queued leads left to send. Sync the sheet or requeue failed leads.")
        campaign["status"] = "running"
        campaign["started_at"] = campaign.get("started_at") or _iso(now)
        campaign["paused_at"] = ""
        campaign["last_activity_at"] = _iso(now)
        _schedule_first(campaign, state, now)
        return campaign_summary(state, campaign)

    return _mutate(mutator)


def pause_campaign(campaign_id: str) -> dict[str, Any]:
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        campaign = _require(state["campaigns"], campaign_id, "Campaign")
        if campaign.get("status") != "draft":
            campaign["status"] = "paused"
            campaign["paused_at"] = _iso(now)
        return campaign_summary(state, campaign)

    return _mutate(mutator)


def requeue(campaign_id: str, statuses: set[str] | None = None) -> dict[str, Any]:
    # Never retry rows that may already have been delivered: a retry would send
    # a second copy. "stale" rows are excluded until they become "failed".
    statuses = (
        set(RETRYABLE_STATUSES)
        if statuses is None
        else {status for status in statuses if status in RETRYABLE_STATUSES}
    )
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        campaign = _require(state["campaigns"], campaign_id, "Campaign")
        moved = 0
        for recipient in state["recipients"]:
            if recipient.get("campaign_id") == campaign_id and recipient.get("status") in statuses:
                recipient["status"] = "queued"
                recipient["error"] = ""
                recipient["scheduled_at"] = ""
                recipient["attempts"] = 0
                recipient["message_id"] = ""
                recipient["thread_references"] = []
                # Requeuing is a fresh attempt, so it restarts the whole
                # follow-up sequence rather than resuming at the failed step.
                recipient["followup_step"] = 0
                recipient["next_followup_at"] = None
                recipient["sequence_complete"] = False
                recipient["sequence_stop_reason"] = ""
                recipient["updated_at"] = _iso(now)
                moved += 1
        _schedule_first(campaign, state, now)
        return {"requeued": moved, "campaign": campaign_summary(state, campaign)}

    return _mutate(mutator)


def list_campaign_recipients(campaign_id: str) -> list[dict[str, Any]]:
    """Returns every recipient for a campaign in insertion order."""
    state = load_state()
    _require(state["campaigns"], campaign_id, "Campaign")
    return [
        recipient
        for recipient in state["recipients"]
        if recipient.get("campaign_id") == campaign_id
    ]


def import_recipients(
    campaign_id: str, contacts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Appends validated contacts to a campaign without scheduling sends.

    Import never starts, pauses, or otherwise changes the campaign status and
    never calls the scheduler; rows are stored as ``queued`` only.
    """
    now = _now()

    def mutator(state: dict[str, Any]) -> list[dict[str, Any]]:
        campaign = _require(state["campaigns"], campaign_id, "Campaign")
        existing = {
            (recipient.get("email") or "").lower()
            for recipient in state["recipients"]
            if recipient.get("campaign_id") == campaign_id
        }
        if len(state["recipients"]) + len(contacts) > MAX_RECIPIENTS:
            raise OutreachError(
                f"This workspace can hold at most {MAX_RECIPIENTS} leads. "
                "Archive or delete an old campaign first.",
                409,
            )
        added: list[dict[str, Any]] = []
        for contact in contacts:
            email = str(contact.get("email") or "").strip().lower()
            if not email or email in existing:
                continue
            existing.add(email)
            recipient = {
                "id": _new_id("rcp"),
                "campaign_id": campaign_id,
                "sender_id": campaign.get("sender_id", ""),
                "first_name": str(contact.get("first_name") or "")[:100],
                "position": str(contact.get("position") or "")[:150],
                "company_name": str(contact.get("company_name") or "")[:150],
                "personal_email": str(contact.get("personal_email") or "")[:320],
                "business_email": str(contact.get("business_email") or "")[:320],
                "email": email,
                "source_row": contact.get("source_row"),
                "status": "queued",
                "scheduled_at": "",
                "sent_at": "",
                "attempts": 0,
                "error": "",
                "subject": "",
                "message_id": "",
                "thread_references": [],
                "followup_step": 0,
                "next_followup_at": None,
                "sequence_complete": False,
                "created_at": _iso(now),
                "updated_at": _iso(now),
            }
            state["recipients"].append(recipient)
            added.append(recipient)
        return added

    return _mutate(mutator)


def add_leads(campaign_id: str, leads: list[dict[str, Any]]) -> dict[str, Any]:
    """Adds mapped sheet leads to a campaign, skipping duplicates and invalid rows."""
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        campaign = _require(state["campaigns"], campaign_id, "Campaign")
        sender = _find(state["senders"], campaign.get("sender_id", ""))
        if sender:
            try:
                config.validate_sender(sender)
            except config.ConfigError as error:
                raise OutreachError(str(error), 400) from error
        existing = {
            (recipient.get("email") or "").lower()
            for recipient in state["recipients"]
            if recipient.get("campaign_id") == campaign_id
        }
        if len(state["recipients"]) + len(leads) > MAX_RECIPIENTS:
            raise OutreachError(
                f"This workspace can hold at most {MAX_RECIPIENTS} leads. "
                "Archive or delete an old campaign first.",
                409,
            )
        added = 0
        duplicates = 0
        invalid = 0
        for lead in leads:
            email = (lead.get("email") or "").strip().lower()
            if not is_valid_format(email):
                invalid += 1
                continue
            if email in existing:
                duplicates += 1
                continue
            existing.add(email)
            state["recipients"].append(
                {
                    "id": _new_id("rcp"),
                    "campaign_id": campaign_id,
                    "sender_id": campaign.get("sender_id", ""),
                    "first_name": str(lead.get("first_name") or "")[:100],
                    "position": str(lead.get("position") or "")[:150],
                    "company_name": str(lead.get("company_name") or "")[:150],
                    "personal_email": str(lead.get("personal_email") or "")[:320],
                    "business_email": str(lead.get("business_email") or "")[:320],
                    "email": email,
                    "source_row": lead.get("source_row"),
                    "status": "queued",
                    "scheduled_at": "",
                    "sent_at": "",
                    "attempts": 0,
                    "error": "",
                    "subject": "",
                    "message_id": "",
                    "thread_references": [],
                    "followup_step": 0,
                    "next_followup_at": None,
                    "sequence_complete": False,
                    "created_at": _iso(now),
                    "updated_at": _iso(now),
                }
            )
            added += 1
        campaign["last_sync_at"] = _iso(now)
        campaign["last_sync_added"] = added
        if campaign.get("status") == "running":
            _schedule_first(campaign, state, now)
        return {
            "added": added,
            "duplicates": duplicates,
            "invalid": invalid,
            "campaign": campaign_summary(state, campaign),
        }

    return _mutate(mutator)


# ---------------------------------------------------------------------------
# CRUD: senders, brands, templates, campaigns
# ---------------------------------------------------------------------------

SENDER_PROVIDERS = {"smtp", "gmail", "zoho"}
# Microsoft disabled basic SMTP auth for Exchange Online, so Outlook/M365 needs
# OAuth, which is not implemented. Existing rows stay editable and testable but
# no new outlook sender can be created.
LEGACY_SENDER_PROVIDERS = {"outlook"}
SENDER_SPF_INCLUDES = {
    "gmail": "include:_spf.google.com",
    "zoho": "include:zoho.com",
    "outlook": "include:spf.protection.outlook.com",
    "smtp": "",
}
DMARC_POLICIES = {"none", "quarantine", "reject"}
# Underscores are required by real includes such as include:_spf.google.com.
SPF_INCLUDE_RE = re.compile(r"^include:[A-Za-z0-9._-]+$")


def _sender_dns_value(
    payload: dict[str, Any],
    existing: dict[str, Any],
    key: str,
    provider: str,
) -> str:
    """Resolve a per-domain DNS field without collapsing "absent" into "empty".

    A key that is absent (or explicitly null) leaves the stored value alone; an
    explicit "" clears the value. Using `or` here would resurrect the provider
    default on the next partial update.
    """
    if key in payload and payload[key] is not None:
        return str(payload[key])
    stored = existing.get(key)
    if stored is not None:
        return str(stored)
    return SENDER_SPF_INCLUDES.get(provider, "") if key == "spf_include" else "none"


def _clean_sender(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    existing = existing or {}
    email = str(payload.get("email") or existing.get("email") or "").strip().lower()
    if not email or not is_valid_format(email):
        raise OutreachError("Enter a valid sender email address.")
    provider = str(payload.get("provider") or existing.get("provider") or "smtp").strip().lower()
    if provider in LEGACY_SENDER_PROVIDERS:
        if existing.get("provider") != provider:
            raise OutreachError(
                "Microsoft 365 disabled basic SMTP auth, so new Outlook senders need OAuth, "
                "which is not supported yet. Use a Gmail/Zoho account or a custom SMTP host.",
                422,
            )
    elif provider not in SENDER_PROVIDERS:
        provider = "smtp"
    name = str(payload.get("name") or existing.get("name") or email.split("@")[0]).strip()[:100]
    host = str(payload.get("host", existing.get("host", "")) or "").strip()
    if provider == "gmail":
        host = host or "smtp.gmail.com"
    elif provider == "zoho":
        host = host or "smtp.zoho.com"
    elif provider == "outlook":
        host = host or "smtp.office365.com"
    if not host:
        raise OutreachError("SMTP host is required for a custom account.")
    try:
        port = int(payload.get("port", existing.get("port", 465)) or 465)
    except (TypeError, ValueError):
        port = 465
    security = str(payload.get("security", existing.get("security", "ssl")) or "ssl").lower()
    if security not in {"ssl", "starttls"}:
        security = "ssl"
    password = payload.get("password")
    if password is None or password == "":
        # Keep the stored ciphertext when the dashboard submits an empty
        # password field (the API never returns the secret).
        password = existing.get("password", "")
    else:
        password = credential_crypto.encrypt(str(password))
    username = str(
        payload.get("username", existing.get("username", email)) or email
    ).strip()
    # DNS authentication is configured per sending domain (see _sender_dns_value).
    spf_include = _sender_dns_value(payload, existing, "spf_include", provider).strip()[:255]
    if spf_include and not SPF_INCLUDE_RE.match(spf_include):
        raise OutreachError(
            "SPF include must be a single include:provider.tld entry; "
            "ip4:/ip6: tokens and multiple includes are not supported.",
            422,
        )
    dmarc_policy = _sender_dns_value(payload, existing, "dmarc_policy", provider).strip().lower()
    if dmarc_policy and dmarc_policy not in DMARC_POLICIES:
        dmarc_policy = "none"
    warmup_disabled = _bool(
        payload.get("warmup_disabled", existing.get("warmup_disabled", False))
    )
    if "warmup_started_at" in payload:
        warmup_started_at = _warmup_timestamp(payload.get("warmup_started_at"))
    else:
        warmup_started_at = existing.get("warmup_started_at")
    # IMAP settings are user-editable; the last-check status fields are
    # server-managed and preserved across edits so saving the sender form never
    # hides the Zoho plan error.
    imap_host = str(payload.get("imap_host", existing.get("imap_host", "")) or "").strip()[:255]
    try:
        imap_port = int(payload.get("imap_port", existing.get("imap_port", 0)) or 0)
    except (TypeError, ValueError):
        imap_port = 0
    imap_security = str(
        payload.get("imap_security", existing.get("imap_security", "")) or ""
    ).strip().lower()
    if imap_security not in {"ssl", "starttls", "none"}:
        imap_security = ""
    imap_username = str(
        payload.get("imap_username", existing.get("imap_username", "")) or ""
    ).strip()[:320]
    imap_enabled = _bool(
        payload.get("imap_enabled", existing.get("imap_enabled", False))
    )
    processed_ids = existing.get("imap_processed_ids")
    if not isinstance(processed_ids, list):
        processed_ids = []
    raw_folders = payload.get("imap_folders", existing.get("imap_folders", []))
    imap_folders = (
        [str(item).strip()[:120] for item in raw_folders if str(item).strip()]
        if isinstance(raw_folders, list)
        else []
    )
    raw_watch_labels = payload.get(
        "gmail_watch_labels", existing.get("gmail_watch_labels", [])
    )
    gmail_watch_labels = (
        [str(item).strip()[:60] for item in raw_watch_labels if str(item).strip()]
        if isinstance(raw_watch_labels, list)
        else []
    )

    def _keep_or_encrypt(field: str) -> str:
        val = payload.get(field)
        if val is None or val == "":
            return str(existing.get(field, "") or "")
        return credential_crypto.encrypt(str(val))

    return {
        "email": email,
        "name": name,
        "provider": provider,
        "host": host,
        "port": max(1, min(65535, port)),
        "security": security,
        "username": username,
        "password": str(password or ""),
        "oauth_token": _keep_or_encrypt("oauth_token"),
        "gmail_refresh_token": _keep_or_encrypt("gmail_refresh_token"),
        "gmail_client_secret": _keep_or_encrypt("gmail_client_secret"),
        "gmail_client_id": str(
            payload.get("gmail_client_id", existing.get("gmail_client_id", "")) or ""
        ).strip()[:255],
        "gmail_push_enabled": _bool(
            payload.get("gmail_push_enabled", existing.get("gmail_push_enabled", False))
        ),
        "gmail_pubsub_topic": str(
            payload.get("gmail_pubsub_topic", existing.get("gmail_pubsub_topic", "")) or ""
        ).strip()[:255],
        "gmail_watch_labels": gmail_watch_labels,
        "gmail_watch_status": existing.get("gmail_watch_status"),
        "gmail_watch_expiration": existing.get("gmail_watch_expiration"),
        "gmail_watch_updated_at": existing.get("gmail_watch_updated_at"),
        "gmail_history_id": existing.get("gmail_history_id"),
        "gmail_last_synced_at": existing.get("gmail_last_synced_at"),
        "gmail_last_error": existing.get("gmail_last_error"),
        "brand": str(payload.get("brand", existing.get("brand", "")) or "").strip()[:100],
        "dkim_selector": str(
            payload.get("dkim_selector", existing.get("dkim_selector", "")) or ""
        ).strip().lower()[:100],
        "spf_include": spf_include,
        "dmarc_policy": dmarc_policy,
        "warmup_started_at": warmup_started_at,
        "warmup_disabled": warmup_disabled,
        "timezone": str(payload.get("timezone", existing.get("timezone", "UTC")) or "UTC"),
        "hourly_limit": _int(payload.get("hourly_limit", existing.get("hourly_limit", 0)), 0, 0, 100),
        "daily_limit": _int(payload.get("daily_limit", existing.get("daily_limit", 0)), 0, 0, 1000),
        "imap_host": imap_host,
        "imap_port": max(0, min(65535, imap_port)),
        "imap_security": imap_security,
        "imap_username": imap_username,
        "imap_enabled": imap_enabled,
        "imap_folders": imap_folders,
        "reply_inbox_sender_id": str(
            payload.get(
                "reply_inbox_sender_id", existing.get("reply_inbox_sender_id", "")
            )
            or ""
        ).strip()[:40],
        "last_imap_checked_at": existing.get("last_imap_checked_at"),
        "last_imap_error": existing.get("last_imap_error"),
        "last_imap_error_kind": existing.get("last_imap_error_kind"),
        "last_imap_uid": existing.get("last_imap_uid"),
        "imap_uidvalidity": existing.get("imap_uidvalidity"),
        "imap_folder_cursors": existing.get("imap_folder_cursors") or {},
        "imap_processed_ids": [str(item) for item in processed_ids][
            -MAX_IMAP_PROCESSED_IDS:
        ],
    }


def reply_inbox_sender(
    state: dict[str, Any], sender: dict[str, Any]
) -> dict[str, Any] | None:
    """The connected account whose mailbox receives replies to ``sender``."""
    inbox_id = str(sender.get("reply_inbox_sender_id") or "")
    if not inbox_id or inbox_id == sender.get("id"):
        return None
    return _find(state["senders"], inbox_id)


def reply_inbox_email(state: dict[str, Any], sender: dict[str, Any]) -> str:
    inbox = reply_inbox_sender(state, sender)
    return str(inbox.get("email") or "").strip() if inbox else ""


def _validate_reply_inbox(
    state: dict[str, Any], sender: dict[str, Any], sender_id: str = ""
) -> None:
    inbox_id = sender.get("reply_inbox_sender_id") or ""
    if not inbox_id:
        return
    if inbox_id == sender_id:
        sender["reply_inbox_sender_id"] = ""
        return
    inbox = _find(state["senders"], inbox_id)
    if not inbox:
        raise OutreachError("The reply inbox account no longer exists.", 422)
    if not (inbox.get("imap_enabled") or inbox.get("gmail_push_enabled")):
        raise OutreachError(
            "Turn on reply tracking (IMAP or Gmail push) for the reply inbox account first.",
            422,
        )


def create_sender(payload: dict[str, Any]) -> dict[str, Any]:
    sender = _clean_sender(payload)
    if not sender["password"]:
        raise OutreachError("An app password is required for the sender account.")
    now = _iso()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if any(item.get("email") == sender["email"] for item in state["senders"]):
            raise OutreachError("A sender with this email already exists.", 409)
        _validate_reply_inbox(state, sender)
        # New senders start the warm-up clock unless the caller explicitly
        # disables warm-up. Existing rows are never backfilled: a missing
        # warmup_started_at means "already warmed".
        if not sender.get("warmup_started_at") and not sender.get("warmup_disabled"):
            sender["warmup_started_at"] = now
        sender.update({"id": _new_id("snd"), "created_at": now, "updated_at": now})
        state["senders"].append(sender)
        return public_sender(sender)

    return _mutate(mutator)


def update_sender(sender_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    now = _iso()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        existing = _require(state["senders"], sender_id, "Sender")
        cleaned = _clean_sender(payload, existing)
        if any(
            item.get("email") == cleaned["email"] and item.get("id") != sender_id
            for item in state["senders"]
        ):
            raise OutreachError("Another sender already uses this email.", 409)
        _validate_reply_inbox(state, cleaned, sender_id)
        if not (cleaned.get("imap_enabled") or cleaned.get("gmail_push_enabled")) and any(
            item.get("reply_inbox_sender_id") == sender_id for item in state["senders"]
        ):
            raise OutreachError(
                "Other senders send replies to this mailbox. Keep reply tracking on "
                "or point them elsewhere first.",
                409,
            )
        cleaned.update(
            {"id": sender_id, "created_at": existing.get("created_at", now), "updated_at": now}
        )
        existing.clear()
        existing.update(cleaned)
        return public_sender(existing)

    return _mutate(mutator)


def delete_sender(sender_id: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        _require(state["senders"], sender_id, "Sender")
        if any(campaign.get("sender_id") == sender_id for campaign in state["campaigns"]):
            raise OutreachError(
                "This sender is assigned to a campaign. Reassign or delete that campaign first.",
                409,
            )
        if any(item.get("reply_inbox_sender_id") == sender_id for item in state["senders"]):
            raise OutreachError(
                "Other senders send replies to this mailbox. Point them elsewhere first.",
                409,
            )
        state["senders"] = [item for item in state["senders"] if item.get("id") != sender_id]
        return {"deleted": sender_id}

    return _mutate(mutator)


def get_sender(sender_id: str) -> dict[str, Any]:
    state = load_state()
    return public_sender(_require(state["senders"], sender_id, "Sender"))


def get_campaign(campaign_id: str) -> dict[str, Any]:
    state = load_state()
    return campaign_summary(state, _require(state["campaigns"], campaign_id, "Campaign"))


def _persist_migrated_password(sender_id: str, ciphertext: str) -> None:
    """Writes a re-encrypted credential back so the legacy key is no longer needed."""
    def mutator(state: dict[str, Any]) -> None:
        sender = _find(state["senders"], sender_id)
        if sender and sender.get("password") != ciphertext:
            sender["password"] = ciphertext
            sender["updated_at"] = _iso()

    try:
        _mutate(mutator)
    except Exception:
        logger.exception(
            "Could not persist the re-encrypted credential for sender %s; it will be "
            "migrated again on the next send.",
            sender_id,
        )


def decrypt_sender_account(
    account: dict[str, Any], *, persist: bool = True
) -> dict[str, Any]:
    """Returns a copy with the stored secret decrypted for SMTP use only.

    A value that only decoded under SENDER_CREDENTIAL_KEY_LEGACY is re-encrypted
    under the current key and written back, so the legacy key can be removed
    after one deploy. Raises CredentialDecryptError naming the sender when no
    configured key works, instead of sending with an empty password.
    """
    sender_id = str(account.get("id") or account.get("email") or "unknown")
    decrypted = copy.deepcopy(account)
    plaintext, migrated = credential_crypto.decrypt_and_migrate(
        account.get("password"), sender_id
    )
    decrypted["password"] = plaintext
    if migrated and persist and account.get("id"):
        _persist_migrated_password(str(account["id"]), migrated)
    for secret_field in ("oauth_token", "gmail_refresh_token", "gmail_client_secret"):
        raw_secret = account.get(secret_field)
        if not raw_secret:
            continue
        if credential_crypto.is_encrypted(raw_secret):
            value, _ = credential_crypto.decrypt_and_migrate(raw_secret, sender_id)
            decrypted[secret_field] = value
    return decrypted


def audit_sender_credentials() -> dict[str, list[str]]:
    """Logs (never the secrets) which senders still need a legacy key or are unreadable."""
    if credential_crypto.legacy_key_is_public():
        # Deliberately a warning, not a refusal: an operator mid-migration must
        # still be able to start the app and rotate credentials.
        logger.error(
            "SECURITY: SENDER_CREDENTIAL_KEY_LEGACY is set to the pre-hardening built-in "
            "fallback secret, which is public in this repository's git history. This is a "
            "compromise path, not a recovery path: anything decrypted with it was never "
            "protected. Unset SENDER_CREDENTIAL_KEY_LEGACY, rotate every sender password at "
            "the provider, and save the new passwords in the campaign console. See README "
            "'Upgrading from a pre-SESSION_SECRET deploy' (Case B)."
        )
    state = load_state()
    items = [
        (str(sender.get("id") or ""), sender.get("password"))
        for sender in state["senders"]
    ]
    legacy_ids = credential_crypto.legacy_encrypted_ids(items)
    broken_ids = credential_crypto.undecryptable_ids(items)
    if legacy_ids:
        logger.warning(
            "%s sender credential(s) are still encrypted with a legacy key and will be "
            "re-encrypted on their next send: %s. Keep SENDER_CREDENTIAL_KEY_LEGACY set "
            "until this list is empty, then unset it.",
            len(legacy_ids),
            ", ".join(legacy_ids),
        )
    if broken_ids:
        logger.error(
            "%s sender credential(s) cannot be decrypted with the current key or any "
            "legacy key and must be re-entered: %s.",
            len(broken_ids),
            ", ".join(broken_ids),
        )
    return {"legacy": legacy_ids, "undecryptable": broken_ids}


def get_sender_account(sender_id: str) -> dict[str, Any]:
    """Internal use only: includes decrypted credentials for SMTP actions."""
    state = load_state()
    sender = _require(state["senders"], sender_id, "Sender")
    return decrypt_sender_account(sender)


def create_brand(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise OutreachError("Brand name is required.")
    now = _iso()
    brand = {
        "id": _new_id("brd"),
        "name": name[:100],
        "domain": str(payload.get("domain") or "").strip().lower()[:200],
        "website": str(payload.get("website") or "").strip()[:300],
        "description": str(payload.get("description") or "").strip()[:1000],
        "signature": str(payload.get("signature") or "").strip()[:2000],
        "created_at": now,
        "updated_at": now,
    }

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if any(item.get("name", "").lower() == name.lower() for item in state["brands"]):
            raise OutreachError("A brand with this name already exists.", 409)
        state["brands"].append(brand)
        return brand

    return _mutate(mutator)


def update_brand(brand_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        brand = _require(state["brands"], brand_id, "Brand")
        name = str(payload.get("name", brand.get("name")) or "").strip()
        if not name:
            raise OutreachError("Brand name is required.")
        brand.update(
            {
                "name": name[:100],
                "domain": str(payload.get("domain", brand.get("domain", "")) or "").strip().lower()[:200],
                "website": str(payload.get("website", brand.get("website", "")) or "").strip()[:300],
                "description": str(payload.get("description", brand.get("description", "")) or "").strip()[:1000],
                "signature": str(payload.get("signature", brand.get("signature", "")) or "").strip()[:2000],
                "updated_at": _iso(),
            }
        )
        return brand

    return _mutate(mutator)


def delete_brand(brand_id: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        _require(state["brands"], brand_id, "Brand")
        if any(campaign.get("brand_id") == brand_id for campaign in state["campaigns"]):
            raise OutreachError(
                "This brand is used by a campaign. Reassign or delete that campaign first.",
                409,
            )
        state["brands"] = [item for item in state["brands"] if item.get("id") != brand_id]
        return {"deleted": brand_id}

    return _mutate(mutator)


def create_template(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    subject = str(payload.get("subject") or "").strip()
    body = str(payload.get("body") or "").strip()
    if not name:
        raise OutreachError("Template name is required.")
    if not subject or not body:
        raise OutreachError("Template subject and body are required.")
    now = _iso()
    template = {
        "id": _new_id("tpl"),
        "name": name[:100],
        "brand_id": str(payload.get("brand_id") or ""),
        "subject": subject[:300],
        "body": body[:20000],
        "prompt": str(payload.get("prompt") or "").strip()[:5000],
        "created_at": now,
        "updated_at": now,
    }

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        state["templates"].append(template)
        return template

    return _mutate(mutator)


def update_template(template_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        template = _require(state["templates"], template_id, "Template")
        name = str(payload.get("name", template.get("name")) or "").strip()
        subject = str(payload.get("subject", template.get("subject")) or "").strip()
        body = str(payload.get("body", template.get("body")) or "").strip()
        if not name or not subject or not body:
            raise OutreachError("Template name, subject, and body are required.")
        template.update(
            {
                "name": name[:100],
                "brand_id": str(payload.get("brand_id", template.get("brand_id", "")) or ""),
                "subject": subject[:300],
                "body": body[:20000],
                "prompt": str(payload.get("prompt", template.get("prompt", "")) or "").strip()[:5000],
                "updated_at": _iso(),
            }
        )
        return template

    return _mutate(mutator)


def delete_template(template_id: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        _require(state["templates"], template_id, "Template")
        if any(campaign.get("template_id") == template_id for campaign in state["campaigns"]):
            raise OutreachError(
                "This template is used by a campaign. Reassign or delete that campaign first.",
                409,
            )
        state["templates"] = [item for item in state["templates"] if item.get("id") != template_id]
        return {"deleted": template_id}

    return _mutate(mutator)


def create_campaign(payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise OutreachError("Campaign name is required.")
    now = _iso()
    sheet_url = str(payload.get("sheet_url") or "").strip()[:1000]
    campaign = {
        "id": _new_id("cmp"),
        "name": name[:120],
        "sheet_url": sheet_url,
        "sheet_gid": _resolve_sheet_gid(payload.get("sheet_gid"), sheet_url),
        "sheet_tab": str(payload.get("sheet_tab") or "").strip()[:100],
        "sender_id": str(payload.get("sender_id") or ""),
        "template_id": str(payload.get("template_id") or ""),
        "brand_id": str(payload.get("brand_id") or ""),
        "timezone": str(payload.get("timezone") or "UTC").strip()[:80],
        "hourly_limit": payload.get("hourly_limit"),
        "daily_limit": payload.get("daily_limit"),
        "delay_min_minutes": payload.get("delay_min_minutes"),
        "delay_max_minutes": payload.get("delay_max_minutes"),
        "work_start_hour": payload.get("work_start_hour"),
        "work_end_hour": payload.get("work_end_hour"),
        "weekdays_only": bool(payload.get("weekdays_only")),
        "use_ai": bool(payload.get("use_ai")),
        "ai_prompt": str(payload.get("ai_prompt") or "").strip()[:5000],
        "auto_complete": bool(payload.get("auto_complete", True)),
        "unsubscribe_base_url": str(payload.get("unsubscribe_base_url") or "").strip()[:500],
        "mapping": payload.get("mapping") or dict(DEFAULT_MAPPING),
        "followups": payload.get("followups") or [],
        "followup_enabled": bool(payload.get("followup_enabled", True)),
        "status": "draft",
        "created_at": now,
        "updated_at": now,
    }
    _campaign_defaults(campaign)

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        if not campaign["template_id"]:
            campaign["template_id"] = _default_template_id(state["templates"])
        if campaign["sender_id"] and not _find(state["senders"], campaign["sender_id"]):
            raise OutreachError("Selected sender account does not exist.")
        if campaign["template_id"] and not _find(state["templates"], campaign["template_id"]):
            raise OutreachError("Selected template does not exist.")
        campaign["followups"] = _clean_followup_steps(
            campaign.get("followups"), state["templates"]
        )
        state["campaigns"].append(campaign)
        return campaign_summary(state, campaign)

    return _mutate(mutator)


def update_campaign(campaign_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        campaign = _require(state["campaigns"], campaign_id, "Campaign")
        if campaign.get("status") == "running":
            locked = {
                "hourly_limit",
                "daily_limit",
                "delay_min_minutes",
                "delay_max_minutes",
                "work_start_hour",
                "work_end_hour",
                "timezone",
            }
            if locked & set(payload):
                raise OutreachError(
                    "Pause the campaign before changing its rate limits or schedule.", 409
                )
        for field in (
            "name",
            "sheet_url",
            "sheet_tab",
            "sender_id",
            "template_id",
            "brand_id",
            "timezone",
            "ai_prompt",
            "unsubscribe_base_url",
        ):
            if field in payload:
                campaign[field] = str(payload.get(field) or "")[:5000]
        # Resolve after sheet_url is written so a changed URL is honoured.
        if "sheet_gid" in payload:
            campaign["sheet_gid"] = _resolve_sheet_gid(
                payload.get("sheet_gid"), campaign.get("sheet_url", "")
            )
        elif "sheet_url" in payload:
            campaign["sheet_gid"] = _resolve_sheet_gid(
                None, campaign.get("sheet_url", "")
            )
        for field in ("weekdays_only", "use_ai", "auto_complete"):
            if field in payload:
                campaign[field] = bool(payload.get(field))
        for field in (
            "hourly_limit",
            "daily_limit",
            "delay_min_minutes",
            "delay_max_minutes",
            "work_start_hour",
            "work_end_hour",
        ):
            if field in payload:
                campaign[field] = payload.get(field)
        if "mapping" in payload:
            campaign["mapping"] = payload.get("mapping") or {}
        if "followups" in payload:
            campaign["followups"] = _clean_followup_steps(
                payload.get("followups"), state["templates"]
            )
        if "followup_enabled" in payload:
            campaign["followup_enabled"] = bool(payload.get("followup_enabled"))
        campaign["updated_at"] = _iso()
        _campaign_defaults(campaign)
        return campaign_summary(state, campaign)

    return _mutate(mutator)


MANUAL_PITCH_CAMPAIGN_ID = "manual"


def reserve_manual_pitch(email: str) -> dict[str, Any] | None:
    """Claims an address for a one-off pitch; returns the holder if already pitched."""

    def mutator(state: dict[str, Any]) -> dict[str, Any] | None:
        won, existing = pitch_ledger.reserve_pitch(
            email,
            MANUAL_PITCH_CAMPAIGN_ID,
            "Manual pitch",
            "",
            state=state,
        )
        return None if won else (existing or {"campaign_name": "another campaign"})

    return _mutate(mutator)


def settle_manual_pitch(email: str, sent: bool) -> None:
    def mutator(state: dict[str, Any]) -> None:
        if sent:
            pitch_ledger.record_pitch(
                email,
                MANUAL_PITCH_CAMPAIGN_ID,
                "Manual pitch",
                "",
                _iso(_now()),
                state=state,
            )
        else:
            pitch_ledger.release_pitch(email, MANUAL_PITCH_CAMPAIGN_ID, state=state)

    _mutate(mutator)


def delete_campaign(campaign_id: str) -> dict[str, Any]:
    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        _require(state["campaigns"], campaign_id, "Campaign")
        # Reserved-but-never-sent addresses would otherwise stay locked to a
        # campaign that no longer exists; confirmed pitches are untouched.
        for recipient in state["recipients"]:
            if recipient.get("campaign_id") == campaign_id:
                pitch_ledger.release_pitch(
                    recipient.get("email", ""), campaign_id, state=state
                )
        state["campaigns"] = [
            item for item in state["campaigns"] if item.get("id") != campaign_id
        ]
        state["recipients"] = [
            item for item in state["recipients"] if item.get("campaign_id") != campaign_id
        ]
        state["events"] = [
            item for item in state["events"] if item.get("campaign_id") != campaign_id
        ]
        return {"deleted": campaign_id}

    return _mutate(mutator)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def campaign_report(campaign_id: str, limit: int = 100) -> dict[str, Any]:
    state = load_state()
    campaign = _require(state["campaigns"], campaign_id, "Campaign")
    recipients = [
        recipient
        for recipient in state["recipients"]
        if recipient.get("campaign_id") == campaign_id
    ]
    recipients.sort(key=lambda recipient: recipient.get("updated_at", ""), reverse=True)
    events = [
        event for event in state["events"] if event.get("campaign_id") == campaign_id
    ][-50:][::-1]
    counts = _campaign_counts(state, campaign)
    attempted = counts["sent"] + counts["bounced"] + counts["failed"]
    deliverability = {
        "bounce_rate": round(counts["bounced"] / attempted * 100, 1) if attempted else 0.0,
        "failure_rate": round(counts["failed"] / attempted * 100, 1) if attempted else 0.0,
        "inbox_rate": round(counts["inboxed"] / attempted * 100, 1) if attempted else 0.0,
        "spam_rate": round(counts["spam_alert"] / attempted * 100, 1) if attempted else 0.0,
    }
    daily: dict[str, int] = {}
    for recipient in recipients:
        sent_at = _parse_dt(recipient.get("sent_at"))
        if recipient.get("status") in SENT_STATUSES and sent_at:
            key = sent_at.date().isoformat()
            daily[key] = daily.get(key, 0) + 1
    series = [
        {"date": key, "sent": daily.get(key, 0)}
        for key in sorted(daily)
    ][-14:]
    return {
        "campaign": campaign_summary(state, campaign),
        "counts": counts,
        "deliverability": deliverability,
        "recipients": recipients[: max(1, min(500, limit))],
        "events": events,
        "series": series,
    }


def overview() -> dict[str, Any]:
    state = load_state()
    campaigns = [campaign_summary(state, campaign) for campaign in state["campaigns"]]
    counts = Counter(recipient.get("status", "queued") for recipient in state["recipients"])
    now = _now()
    today = now.date()
    sent_today = sum(
        1
        for recipient in state["recipients"]
        if recipient.get("status") in SENT_STATUSES
        and (_parse_dt(recipient.get("sent_at")) or now).date() == today
    )
    attempted = sum(counts[status] for status in SENT_STATUSES) + counts["bounced"] + counts["failed"]
    return {
        "campaigns": campaigns,
        "totals": {
            "campaigns": len(campaigns),
            "running": sum(1 for campaign in campaigns if campaign["status"] == "running"),
            "leads": sum(counts.values()),
            "queued": counts["queued"] + counts["scheduled"],
            "sending": counts["sending"],
            "stale": counts["stale"],
            "sent": sum(counts[status] for status in SENT_STATUSES),
            "sent_today": sent_today,
            "replied": counts[REPLIED_STATUS],
            "bounced": counts["bounced"],
            "failed": counts["failed"],
            "skipped": counts["skipped"],
            "deduped": counts[DEDUPED_STATUS],
            "inboxed": counts["inboxed"],
            "spam_alert": counts["spam_alert"],
            "bounce_rate": round(counts["bounced"] / attempted * 100, 1) if attempted else 0.0,
            "spam_rate": round(counts["spam_alert"] / attempted * 100, 1) if attempted else 0.0,
        },
        "limits": dict(_sending_limits(state)),
        "campaign_defaults": {
            "hourly_limit": config.CAMPAIGN_DEFAULT_HOURLY_LIMIT,
            "daily_limit": config.CAMPAIGN_DEFAULT_DAILY_LIMIT,
            "delay_min_minutes": config.CAMPAIGN_DEFAULT_DELAY_MIN,
            "delay_max_minutes": config.CAMPAIGN_DEFAULT_DELAY_MAX,
        },
        "limits_usage": _sending_usage(state, now),
        "senders": [public_sender(sender) for sender in state["senders"]],
        "brands": state["brands"],
        "templates": state["templates"],
        "recent_events": state["events"][-30:][::-1],
        "queue_worker": bool(_worker_thread and _worker_thread.is_alive()),
        "google_sheets_configured": bool(
            config.GOOGLE_SHEETS_API_KEY
            or config.GOOGLE_SERVICE_ACCOUNT_JSON
            or config.GOOGLE_SERVICE_ACCOUNT_FILE
        ),
        "queue_tick_secret_configured": bool(config.QUEUE_TICK_SECRET),
    }


def mark_recipient(
    recipient_id: str, status: str, campaign_id: str = ""
) -> dict[str, Any]:
    """Records inbox/spam feedback coming from a webhook or manual review."""
    allowed = {"inboxed", "spam_alert", "bounced", "sent", "failed", REPLIED_STATUS}
    if status not in allowed:
        raise OutreachError("Unsupported status update.")
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        recipient = _require(state["recipients"], recipient_id, "Recipient")
        if campaign_id and recipient.get("campaign_id") != campaign_id:
            raise OutreachError("Recipient not found.", 404)
        if recipient.get("status") == DEDUPED_STATUS:
            return {"ok": True, "recipient": recipient}
        recipient["status"] = status
        recipient["updated_at"] = _iso(now)
        campaign = _find(state["campaigns"], recipient.get("campaign_id", ""))
        if status == REPLIED_STATUS and not recipient.get("replied_at"):
            recipient["replied_at"] = _iso(now)
            recipient["reply_kind"] = "human"
        if status in FOLLOWUP_SUPPRESSING_STATUSES:
            recipient["sequence_complete"] = True
            recipient["next_followup_at"] = None
            if campaign and _followup_steps(campaign):
                recipient["sequence_stop_reason"] = (
                    f"Follow-up sequence stopped: status {status} from reporting."
                )
        if status in {REPLIED_STATUS, "bounced"}:
            pitch_ledger.mark_status(recipient.get("email", ""), status, state=state)
        _add_event(
            state,
            campaign,
            recipient,
            status,
            f"Marked {status} from reporting.",
            now,
        )
        return {"ok": True, "recipient": recipient}

    return _mutate(mutator)


def mark_by_email(
    email: str, status: str, campaign_id: str = ""
) -> dict[str, Any]:
    """Applies provider feedback (inbox/spam/bounce) by recipient address."""
    allowed = {
        "inboxed",
        "spam_alert",
        "bounced",
        "sent",
        "failed",
        "skipped",
        REPLIED_STATUS,
    }
    if status not in allowed:
        raise OutreachError("Unsupported status update.")
    target = (email or "").strip().lower()
    if not target:
        raise OutreachError("An email address is required.")
    now = _now()

    def mutator(state: dict[str, Any]) -> dict[str, Any]:
        matches = [
            recipient
            for recipient in state["recipients"]
            if (recipient.get("email") or "").lower() == target
            and (not campaign_id or recipient.get("campaign_id") == campaign_id)
        ]
        if not matches:
            raise OutreachError("No campaign recipient matches that address.", 404)
        matches.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
        matches = [m for m in matches if m.get("status") != DEDUPED_STATUS] or matches
        recipient = matches[0]
        if recipient.get("status") == DEDUPED_STATUS:
            return {"ok": True, "recipient": recipient}
        recipient["status"] = status
        recipient["updated_at"] = _iso(now)
        campaign = _find(state["campaigns"], recipient.get("campaign_id", ""))
        if status in FOLLOWUP_SUPPRESSING_STATUSES:
            recipient["sequence_complete"] = True
            recipient["next_followup_at"] = None
            if campaign and _followup_steps(campaign):
                recipient["sequence_stop_reason"] = (
                    f"Follow-up sequence stopped: provider reported {status}."
                )
        _add_event(
            state,
            campaign,
            recipient,
            status,
            f"Provider feedback received: {status}.",
            now,
        )
        return {"ok": True, "recipient": recipient}

    return _mutate(mutator)


# ---------------------------------------------------------------------------
# Queue worker
# ---------------------------------------------------------------------------

def _audit_sheets_credentials() -> None:
    """One-time startup sanity check for the Google Sheets import path.

    When a service account is configured the operator can copy its
    ``client_email`` into the sheet's share dialog; otherwise the app falls
    back to the public CSV export and the sheet must be shared with
    "Anyone with the link".
    """
    from .sheets import _service_account_info

    info = _service_account_info()
    if info and info.get("client_email"):
        logger.info(
            "Google Sheets: service account configured for private sheets. "
            "Share the sheet with %s (client_email) and use the sheet URL or tab name in the campaign.",
            info["client_email"],
        )
        return
    logger.info(
        "Google Sheets: no service account configured. The app is using the public CSV export path, "
        "so every imported sheet must be shared as 'Anyone with the link' (View). "
        "If the sheet contains personal emails, share it with a Google service account instead "
        "and set GOOGLE_SERVICE_ACCOUNT_JSON (or GOOGLE_SERVICE_ACCOUNT_FILE) — the public CSV path sends PII over the open export URL."
    )


def _worker_loop() -> None:
    logger.info("Outreach queue worker started")
    while not _worker_stop.wait(5):
        try:
            result = process_queue()
            if result.get("processed"):
                logger.info("Outreach queue processed %s messages", result["processed"])
        except Exception:
            logger.exception("Outreach queue tick failed")
        _worker_stop.wait(max(5, config.QUEUE_TICK_SECONDS - 5))


def _reply_loop() -> None:
    # Imported lazily: reply_tracker imports outreach at module load, so a
    # top-level import here would be circular.
    from . import reply_tracker

    loop_sleep = max(15, min(30, config.REPLY_POLL_FALLBACK_SECONDS))
    logger.info(
        "Reply safety-net poller started (tick=%ss; active_gmail=%ss active_imap=%ss fallback=%ss)",
        loop_sleep,
        config.REPLY_POLL_GMAIL_ACTIVE_SECONDS,
        config.REPLY_POLL_IMAP_ACTIVE_SECONDS,
        config.REPLY_POLL_FALLBACK_SECONDS,
    )
    while not _reply_stop.is_set():
        try:
            reply_tracker.reconcile_watchers()
            reply_tracker.poll_due_senders()
        except Exception:
            # poll_due_senders() already isolates per-sender failures; this is a
            # last-resort guard so the poller thread can never die.
            logger.exception("Reply safety-net poll failed")
        if _reply_stop.wait(loop_sleep):
            break


def start_worker() -> None:
    global _worker_thread, _reply_thread, _startup_audit_done
    # The audit is read-only, so it runs even where the worker is disabled (Vercel
    # uses the cron tick) and every operator still sees legacy or compromised
    # credentials. It runs at most once per process.
    if not _startup_audit_done:
        _startup_audit_done = True
        try:
            audit_sender_credentials()
        except Exception:
            logger.exception("Sender credential audit failed; continuing with startup")
        _audit_sheets_credentials()
    if not config.QUEUE_WORKER_ENABLED or os.getenv("VERCEL"):
        return
    # Only guard a worker that will actually run in-process: a Vercel deploy with
    # the worker disabled must serve every route instead of failing at startup,
    # and its cron path is guarded in process_queue().
    _assert_queue_backend()
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        _worker_stop.clear()
        _worker_thread = threading.Thread(
            target=_worker_loop, name="outreach-queue", daemon=True
        )
        _worker_thread.start()
        # Start Gmail push watch scheduler + persistent IMAP IDLE watchers,
        # alongside the always-on adaptive polling safety net.
        from . import reply_tracker

        reply_tracker.start_watchers()
        if _reply_thread is None or not _reply_thread.is_alive():
            _reply_stop.clear()
            _reply_thread = threading.Thread(
                target=_reply_loop, name="reply-tracker", daemon=True
            )
            _reply_thread.start()


def stop_worker() -> None:
    global _worker_thread, _reply_thread
    _worker_stop.set()
    _reply_stop.set()
    try:
        from . import reply_tracker

        reply_tracker.stop_watchers()
    except Exception:
        logger.exception("Error stopping reply watchers")
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            _worker_thread.join(timeout=2)
        _worker_thread = None
        if _reply_thread and _reply_thread.is_alive():
            _reply_thread.join(timeout=2)
        _reply_thread = None
