"""Global ledger of email addresses that have been pitched.

One address is pitched once, by one campaign, across the whole workspace. The
ledger is keyed by the *normalised email string* only: ``strip().lower()``.
Gmail dot-tricks and ``+`` sub-addressing are deliberately NOT unified, and
there is no person-level or domain-level dedup. Two spellings of the same
mailbox can therefore be pitched twice by design.

A bounced or replied address stays in the ledger and is still considered
pitched: the ledger answers "did we already introduce ourselves to this
mailbox?", not "is it worth writing to again?".

Storage mirrors the queue:

* ``DATABASE_URL`` set  -> the ``pitched_emails`` PostgreSQL table.
* otherwise            -> ``state["pitched_emails"]`` in the outreach document,
  mutated under ``outreach._STATE_LOCK`` by the caller.

Atomicity: ``reserve_pitch()`` is the single gate. The PostgreSQL path uses
``INSERT ... ON CONFLICT DO NOTHING`` keyed by email, and the file path does its
check-and-write inside the claim mutation. A campaign that loses the race gets
the winner's record back and marks its recipient deduplicated instead of
sending.
"""

from __future__ import annotations

import copy
from typing import Any

from . import database

LEDGER_KEY = "pitched_emails"
LEDGER_STATUSES = {"sent", "replied", "bounced"}


def normalize_email(email: Any) -> str:
    """Email-string identity: trim and lowercase only (no dot/plus folding)."""
    return str(email or "").strip().lower()


def _load_state(state: dict[str, Any] | None) -> dict[str, Any]:
    if state is not None:
        return state
    # Lazy import: outreach imports this module at startup.
    from . import outreach

    return outreach.load_state()


def _entries(state: dict[str, Any]) -> dict[str, Any]:
    entries = state.get(LEDGER_KEY)
    if not isinstance(entries, dict):
        entries = {}
        state[LEDGER_KEY] = entries
    return entries


def find_pitch(email: Any, state: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Returns the ledger entry for an address, or None when it was never pitched."""
    normalized = normalize_email(email)
    if not normalized:
        return None
    if database.is_configured():
        return database.ledger_get(normalized)
    entry = _entries(_load_state(state)).get(normalized)
    return copy.deepcopy(entry) if isinstance(entry, dict) else None


def reserve_pitch(
    email: Any,
    campaign_id: str,
    campaign_name: str,
    recipient_id: str,
    message_id: str = "",
    state: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Atomically claims an address for an initial send.

    Returns ``(True, entry)`` when this campaign won the claim, or
    ``(False, existing_entry)`` when another campaign already holds it (or when
    the same campaign already recorded it). The entry is written before the
    message leaves, so the claim and the dedupe decision can never disagree.
    """
    normalized = normalize_email(email)
    if not normalized:
        return False, None
    entry = {
        "email": normalized,
        "campaign_id": campaign_id,
        "campaign_name": campaign_name,
        "recipient_id": recipient_id,
        "sent_at": None,
        "status": "sent",
        "message_id": message_id,
    }
    if database.is_configured():
        return database.ledger_claim(entry)
    entries = _entries(_load_state(state))
    existing = entries.get(normalized)
    if isinstance(existing, dict):
        return False, copy.deepcopy(existing)
    entries[normalized] = entry
    return True, copy.deepcopy(entry)


def record_pitch(
    email: Any,
    campaign_id: str,
    campaign_name: str,
    recipient_id: str,
    sent_at: str | None,
    message_id: str = "",
    status: str = "sent",
    state: dict[str, Any] | None = None,
) -> None:
    """Confirms a successful initial send on an already-reserved address.

    The write never steals another campaign's entry: a conflicting row with a
    different ``campaign_id`` is left untouched.
    """
    normalized = normalize_email(email)
    if not normalized:
        return
    status = status if status in LEDGER_STATUSES else "sent"
    if database.is_configured():
        database.ledger_record(
            {
                "email": normalized,
                "campaign_id": campaign_id,
                "campaign_name": campaign_name,
                "recipient_id": recipient_id,
                "sent_at": sent_at,
                "status": status,
                "message_id": message_id,
            }
        )
        return
    entries = _entries(_load_state(state))
    current = entries.get(normalized)
    if not isinstance(current, dict):
        entries[normalized] = {
            "email": normalized,
            "campaign_id": campaign_id,
            "campaign_name": campaign_name,
            "recipient_id": recipient_id,
            "sent_at": sent_at,
            "status": status,
            "message_id": message_id,
        }
        return
    if current.get("campaign_id") != campaign_id:
        return
    current["sent_at"] = sent_at or current.get("sent_at")
    current["message_id"] = message_id or current.get("message_id") or ""
    current["status"] = status
    current["campaign_name"] = campaign_name or current.get("campaign_name") or ""


def mark_status(
    email: Any, status: str, state: dict[str, Any] | None = None
) -> None:
    """Phase 2 hook: carries a reply/bounce forward to future campaigns."""
    normalized = normalize_email(email)
    if not normalized or status not in LEDGER_STATUSES:
        return
    if database.is_configured():
        database.ledger_set_status(normalized, status)
        return
    entries = _entries(_load_state(state))
    entry = entries.get(normalized)
    if isinstance(entry, dict):
        entry["status"] = status


def release_pitch(
    email: Any, campaign_id: str, state: dict[str, Any] | None = None
) -> None:
    """Drops a reservation whose initial send definitively failed.

    Only an unconfirmed reservation (no ``sent_at``) owned by this campaign is
    removed, so a failed follow-up can never free an address that was already
    pitched, and another campaign's entry is never touched.
    """
    normalized = normalize_email(email)
    if not normalized:
        return
    if database.is_configured():
        database.ledger_release(normalized, campaign_id)
        return
    entries = _entries(_load_state(state))
    entry = entries.get(normalized)
    if (
        isinstance(entry, dict)
        and entry.get("campaign_id") == campaign_id
        and not entry.get("sent_at")
    ):
        entries.pop(normalized, None)
