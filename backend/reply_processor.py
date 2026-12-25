"""Unified reply & bounce processor shared by Gmail push, IMAP IDLE, and polling.

Matching priority (strict):
  1. Bounce / NDR reports (multipart/report delivery-status or postmaster@).
  2. Thread headers: check ALL tokens in In-Reply-To AND References against
     persisted sent Message-IDs (plus legacy recipient message_id/thread_references).
     When matched, the reply is attributed to that recipient regardless of From
     address (alias, forward, or colleague replying on their behalf).
     If thread headers are PRESENT but match nothing, we do NOT fall back to
     sender-address matching (avoiding false positives from unrelated threads).
  3. Gateway-stripped fallback: when thread headers are completely absent,
     match Thread-Index / conversationIndex 22-byte GUID prefix against sent
     emails and log an anomaly warning for review.
  4. Unthreaded sender-address fallback: only when thread headers are completely
     absent and Thread-Index did not match, fall back to matching From address
     against recipient email (with Re: or original-subject match after sent_at).

Stop logic & durability:
  - On any human reply, durably mark the recipient AND cancel all queued,
    scheduled, or awaiting_followup records for that recipient email across
    the persisted state document.
  - Auto-replies (out-of-office) are recorded for visibility without stopping
    the sequence.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from . import message_id_store, outreach, pitch_ledger

logger = logging.getLogger("email-automation.reply-processor")


def _collapse(text: str, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _recipients_for_sender(
    state: dict[str, Any], sender: dict[str, Any]
) -> list[dict[str, Any]]:
    """Recipients tracked through ``sender``'s mailbox.

    That is everything this account sent (bounces return here) plus everyone
    whose reply inbox was resolved to this account at send time. Recipients
    sent before that snapshot existed fall back to the senders currently
    linked to this inbox.
    """
    sender_id = sender.get("id")
    linked_ids = {sender_id} | {
        other.get("id")
        for other in state["senders"]
        if other.get("reply_inbox_sender_id") == sender_id
    }
    legacy_campaign_ids = {
        campaign.get("id")
        for campaign in state["campaigns"]
        if campaign.get("sender_id") in linked_ids
    }

    def tracked(recipient: dict[str, Any]) -> bool:
        if recipient.get("sender_id") == sender_id:
            return True
        snapshot = recipient.get("reply_inbox_sender_id")
        if snapshot:
            return snapshot == sender_id
        return (
            recipient.get("sender_id") in linked_ids
            or recipient.get("campaign_id") in legacy_campaign_ids
        )

    return [recipient for recipient in state["recipients"] if tracked(recipient)]


def _thread_header_tokens(message: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Returns ``(in_reply_to_tokens, references_tokens)``."""
    in_reply_to = message_id_store.extract_thread_tokens(message.get("in_reply_to"))
    references = message_id_store.extract_thread_tokens(message.get("references"))
    return in_reply_to, references


def match_by_threading(
    state: dict[str, Any],
    recipients: list[dict[str, Any]],
    message: dict[str, Any],
) -> tuple[dict[str, Any] | None, str, str]:
    """Matches a message using In-Reply-To and References headers.

    Returns ``(recipient_or_none, match_method, matched_message_id)`` where
    ``match_method`` is ``"in_reply_to"``, ``"references"``, or ``""``.
    """
    in_reply_to, references = _thread_header_tokens(message)
    if in_reply_to:
        recipient, matched = message_id_store.lookup_by_message_id(
            state, in_reply_to, recipients=recipients
        )
        if recipient is not None:
            return recipient, "in_reply_to", matched or ""
    if references:
        recipient, matched = message_id_store.lookup_by_message_id(
            state, references, recipients=recipients
        )
        if recipient is not None:
            return recipient, "references", matched or ""
    return None, "", ""


def match_by_thread_index(
    state: dict[str, Any],
    recipients: list[dict[str, Any]],
    message: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Gateway-stripped header fallback via Thread-Index / conversationIndex."""
    header_value = (
        message.get("thread_index")
        or message.get("conversation_index")
        or ""
    )
    if not header_value:
        return None, ""
    recipient, prefix = message_id_store.lookup_by_thread_index(
        state, header_value, recipients=recipients
    )
    if recipient is not None:
        return recipient, prefix or ""
    return None, ""


def _strip_reply_prefixes(subject: str) -> str:
    cleaned = str(subject or "").strip().lower()
    while True:
        updated = re.sub(r"^(re|fwd|fw)\s*:\s*", "", cleaned, flags=re.IGNORECASE)
        if updated == cleaned:
            return cleaned.strip()
        cleaned = updated


def match_by_sender_fallback(
    recipients: list[dict[str, Any]], message: dict[str, Any]
) -> dict[str, Any] | None:
    """Fallback ONLY when thread headers are completely absent."""
    from_addr = str(message.get("from_addr") or "").strip().lower()
    subject = str(message.get("subject") or "").strip().lower()
    received_at = outreach._parse_dt(message.get("received_at"))
    if not from_addr or not received_at:
        return None
    normalized_subject = _strip_reply_prefixes(subject)
    is_re_subject = subject.startswith("re:")

    candidates: list[dict[str, Any]] = []
    for recipient in recipients:
        if (recipient.get("email") or "").strip().lower() != from_addr:
            continue
        sent_at = outreach._parse_dt(recipient.get("sent_at"))
        if not sent_at or received_at <= sent_at:
            continue
        original_subject = _strip_reply_prefixes(str(recipient.get("subject") or ""))
        if is_re_subject or (
            original_subject and original_subject == normalized_subject
        ):
            candidates.append(recipient)
    if not candidates:
        return None
    candidates.sort(key=lambda item: item.get("sent_at") or "", reverse=True)
    return candidates[0]


def match_bounce_recipient(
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


def resolve_reply_recipient(
    state: dict[str, Any],
    recipients: list[dict[str, Any]],
    message: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Resolves the target recipient for a non-bounce message.

    Returns ``(recipient_or_none, match_method)`` where ``match_method`` is one
    of ``"in_reply_to"``, ``"references"``, ``"conversation_index"``,
    ``"sender_fallback"``, or ``""``.
    """
    in_reply_to, references = _thread_header_tokens(message)
    has_thread_headers = bool(in_reply_to or references)

    if has_thread_headers:
        recipient, method, matched_id = match_by_threading(state, recipients, message)
        if recipient is not None:
            from_addr = str(message.get("from_addr") or "").strip().lower()
            recipient_email = (recipient.get("email") or "").strip().lower()
            if from_addr and recipient_email and from_addr != recipient_email:
                logger.info(
                    "Alias/proxy reply matched via %s (%s): from=%s recipient=%s",
                    method,
                    matched_id,
                    from_addr,
                    recipient_email,
                )
            return recipient, method
        # Thread headers are present, so this message belongs to another thread.
        # Do NOT fall back to sender-address matching.
        logger.debug(
            "Thread headers present but matched no sent Message-ID (msg=%s in_reply_to=%s refs=%s)",
            message.get("message_id"),
            in_reply_to,
            references,
        )
        return None, ""

    # Thread headers are completely absent: try gateway-stripped fallback first.
    recipient, prefix = match_by_thread_index(state, recipients, message)
    if recipient is not None:
        logger.warning(
            "Anomaly: thread headers stripped on message %s (from=%s subject=%r); "
            "matched recipient %s via conversationIndex/Thread-Index prefix %s",
            message.get("message_id"),
            message.get("from_addr"),
            message.get("subject"),
            recipient.get("email"),
            prefix,
        )
        return recipient, "conversation_index"

    # Last resort: unthreaded sender-address matching.
    recipient = match_by_sender_fallback(recipients, message)
    if recipient is not None:
        logger.warning(
            "Anomaly: unthreaded reply %s (from=%s subject=%r) had no "
            "In-Reply-To/References headers; matched recipient %s via sender fallback",
            message.get("message_id"),
            message.get("from_addr"),
            message.get("subject"),
            recipient.get("email"),
        )
        return recipient, "sender_fallback"

    return None, ""


def _cancel_all_pending_for_email(
    state: dict[str, Any],
    recipient_email: str,
    primary_recipient_id: str,
    received_at: str,
    stop_reason: str,
    now,
) -> int:
    """Cancels all queued, scheduled, or awaiting_followup records for an address."""
    target = (recipient_email or "").strip().lower()
    if not target:
        return 0
    now_iso = outreach._iso(now)
    cancelled = 0
    pending_statuses = {"queued", "scheduled", "awaiting_followup"}
    for row in state.get("recipients") or []:
        if row.get("id") == primary_recipient_id:
            continue
        if (row.get("email") or "").strip().lower() != target:
            continue
        status = row.get("status")
        if status in pending_statuses or (
            not row.get("sequence_complete") and row.get("next_followup_at")
        ):
            row["status"] = outreach.REPLIED_STATUS
            row["replied_at"] = row.get("replied_at") or received_at
            row["reply_kind"] = row.get("reply_kind") or "human"
            row["sequence_complete"] = True
            row["next_followup_at"] = None
            row["scheduled_at"] = ""
            row["sequence_stop_reason"] = stop_reason
            row["updated_at"] = now_iso
            cancelled += 1
            campaign = outreach._find(state["campaigns"], row.get("campaign_id", ""))
            outreach._add_event(
                state,
                campaign,
                row,
                "followup_suppressed",
                stop_reason,
                now,
            )
    return cancelled


def apply_message(
    state: dict[str, Any],
    sender: dict[str, Any],
    recipients: list[dict[str, Any]],
    message: dict[str, Any],
    now,
) -> str:
    """Applies one normalized incoming message dict to ``state`` in-place."""
    now_iso = outreach._iso(now)
    if message.get("is_bounce"):
        reason = str(message.get("bounce_reason") or "").strip() or "unparseable NDR"
        recipient = match_bounce_recipient(
            recipients, str(message.get("bounce_failed_recipient") or "")
        )
        if not recipient:
            return "unrelated"
        recipient["status"] = "bounced"
        recipient["bounce_reason"] = reason
        recipient["sequence_complete"] = True
        recipient["next_followup_at"] = None
        recipient["scheduled_at"] = ""
        recipient["updated_at"] = now_iso
        campaign = outreach._find(
            state["campaigns"], recipient.get("campaign_id", "")
        )
        pitch_ledger.mark_status(
            recipient.get("email", ""), "bounced", state=state
        )
        outreach._add_event(
            state, campaign, recipient, "bounced", f"Bounced: {reason}", now
        )
        return "bounced"

    recipient, match_method = resolve_reply_recipient(state, recipients, message)
    if not recipient:
        return "unrelated"

    if outreach.has_replied(recipient):
        # A later auto-reply or second answer must not overwrite the human
        # reply that already stopped the sequence.
        return "duplicates"

    received_at = str(message.get("received_at") or "").strip() or now_iso
    recipient["reply_message_id"] = str(message.get("message_id") or "").strip()
    recipient["reply_snippet"] = _collapse(str(message.get("body_snippet") or ""))
    recipient["reply_match_method"] = match_method
    recipient["updated_at"] = now_iso
    campaign = outreach._find(state["campaigns"], recipient.get("campaign_id", ""))

    if message.get("is_auto_reply"):
        # Out-of-office auto-replies are logged for visibility but never stop the sequence.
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

    stop_reason = "Follow-up sequence stopped: reply detected."
    recipient["reply_kind"] = "human"
    recipient["replied_at"] = received_at
    recipient["status"] = outreach.REPLIED_STATUS
    recipient["sequence_complete"] = True
    recipient["next_followup_at"] = None
    recipient["scheduled_at"] = ""
    recipient["sequence_stop_reason"] = stop_reason

    _cancel_all_pending_for_email(
        state,
        str(recipient.get("email") or ""),
        str(recipient.get("id") or ""),
        received_at,
        stop_reason,
        now,
    )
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


def apply_messages(
    sender_id: str,
    messages: list[dict[str, Any]],
    *,
    source: str = "imap",
    history_id: str | None = None,
    update_imap_status: bool = True,
    folder: str = "INBOX",
    uidvalidity: str | int | None = None,
) -> dict[str, int]:
    """Durably applies a batch of normalized messages for ``sender_id``.

    Shared entry point used by IMAP polling, IMAP IDLE, and Gmail push/history.
    """
    now = outreach._now()

    def mutator(state: dict[str, Any]) -> dict[str, int]:
        counts = {
            "seen": len(messages),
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
        if folder == "INBOX":
            stored_uid = sender.get("last_imap_uid")
            stored_validity = sender.get("imap_uidvalidity")
        else:
            cursor = (sender.get("imap_folder_cursors") or {}).get(folder) or {}
            stored_uid = cursor.get("last_uid")
            stored_validity = cursor.get("uidvalidity")
        # A new UIDVALIDITY means the server renumbered the folder, so the old
        # cursor would skip every message below it.
        validity_changed = bool(
            uidvalidity not in (None, "")
            and stored_validity not in (None, "")
            and str(stored_validity) != str(uidvalidity)
        )
        if validity_changed:
            logger.warning(
                "IMAP UIDVALIDITY changed for sender %s folder %s; resetting cursor",
                sender_id,
                folder,
            )
        highest_uid = 0 if validity_changed else int(stored_uid or 0)
        first_failed_uid = 0
        recipients = _recipients_for_sender(state, sender)

        for message in messages:
            uid = int(message.get("uid") or 0)
            if uid > highest_uid:
                highest_uid = uid
            message_id = str(message.get("message_id") or "").strip()
            if not message_id:
                gmail_id = str(message.get("gmail_message_id") or "").strip()
                message_id = (
                    f"<gmail-{gmail_id}>" if gmail_id else f"<imap-uid-{uid}>"
                )
            if message_id in processed_set:
                counts["duplicates"] += 1
                continue
            try:
                outcome = apply_message(state, sender, recipients, message, now)
            except Exception:
                logger.exception(
                    "Could not process %s message %s for sender %s",
                    source,
                    message_id,
                    sender_id,
                )
                counts["errors"] += 1
                # Leave it unprocessed and hold the cursor so the next poll retries.
                if uid and (not first_failed_uid or uid < first_failed_uid):
                    first_failed_uid = uid
                continue
            processed.append(message_id)
            processed_set.add(message_id)
            counts["processed"] += 1
            if outcome in counts:
                counts[outcome] += 1

        if first_failed_uid:
            highest_uid = min(highest_uid, first_failed_uid - 1)
        sender["imap_processed_ids"] = processed[-outreach.MAX_IMAP_PROCESSED_IDS :]
        new_validity = str(uidvalidity) if uidvalidity not in (None, "") else None
        if folder == "INBOX":
            if highest_uid or validity_changed:
                sender["last_imap_uid"] = highest_uid or None
            if new_validity:
                sender["imap_uidvalidity"] = new_validity
        elif highest_uid or validity_changed or new_validity:
            cursors = sender.setdefault("imap_folder_cursors", {})
            entry = cursors.setdefault(folder, {})
            if highest_uid or validity_changed:
                entry["last_uid"] = highest_uid or None
            if new_validity:
                entry["uidvalidity"] = new_validity
        if update_imap_status:
            sender["last_imap_checked_at"] = outreach._iso(now)
            sender["last_imap_error"] = None
            sender["last_imap_error_kind"] = None
        if history_id:
            sender["gmail_history_id"] = str(history_id)
        if source.startswith("gmail"):
            sender["gmail_last_synced_at"] = outreach._iso(now)
            sender["gmail_last_error"] = None
        return counts

    return outreach._mutate(mutator)
