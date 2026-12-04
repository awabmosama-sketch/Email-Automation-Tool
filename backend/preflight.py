"""Ordered readiness checks shown before a campaign starts.

Checks are deliberately cheap and explanatory: blocking problems prevent
sending, while warnings tell the operator which deliverability signals are
still weak. DNS results are reused from :mod:`backend.deliverability` so the
preflight view agrees with the campaign console's DNS panel.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, Literal

from . import deliverability, warmup
from .config import ConfigError, validate_sender

logger = logging.getLogger(__name__)


@dataclass
class Check:
    """One preflight result with an optional remediation hint."""

    id: str
    severity: Literal["block", "warn", "ok"]
    title: str
    detail: str
    fix_hint: str | None = None


def _text(value: Any) -> str:
    return str(value or "").strip()


def _domain(cfg: Any, sender: dict[str, Any]) -> str:
    email = _text(sender.get("email")) or _text(getattr(cfg, "SMTP_USER", ""))
    if "@" not in email:
        return ""
    return email.rsplit("@", 1)[-1].strip().lower()


def _sender_domains(sender: dict[str, Any]) -> tuple[str, str]:
    def address_domain(value: Any) -> str:
        email = _text(value)
        if "@" not in email:
            return ""
        return email.rsplit("@", 1)[-1].strip().lower()

    from_domain = address_domain(sender.get("email"))
    smtp_domain = address_domain(sender.get("username") or sender.get("email"))
    return from_domain, smtp_domain


def _dns_checks(cfg: Any, sender: dict[str, Any]) -> dict[str, Any]:
    domain = _domain(cfg, sender)
    if not domain:
        return {}
    provider = (
        _text(sender.get("provider"))
        or _text(getattr(cfg, "SMTP_PROVIDER", ""))
        or None
    )
    try:
        return deliverability.check_domain(
            domain,
            provider,
            dkim_selector=_text(sender.get("dkim_selector")),
        )
    except Exception as error:  # noqa: BLE001 - readiness must never 500 on DNS
        logger.warning("Preflight DNS check failed for %s: %s", domain, error)
        return {}


def build_preflight(
    cfg: Any,
    sender: dict[str, Any],
    contacts: list[Any],
    campaign_id: str | None = None,
) -> list[Check]:
    """Builds ordered launch-readiness checks for one sender and recipient list.

    With ``campaign_id`` the recipients are campaign-scoped, so an empty list
    blocks that campaign. Without it, zero contacts are only an informational
    note: the global list may be empty while a campaign is still importable.
    """
    sender = sender or {}
    checks: list[Check] = []

    base_url = _text(getattr(cfg, "APP_BASE_URL", ""))
    checks.append(
        Check(
            id="unsubscribe",
            severity="ok" if base_url else "block",
            title="One-click unsubscribe URL",
            detail=(
                f"Using {base_url} for List-Unsubscribe links."
                if base_url
                else (
                    "APP_BASE_URL is unset, so one-click List-Unsubscribe URLs "
                    "are omitted; Gmail penalises senders without them."
                )
            ),
            fix_hint=(
                None
                if base_url
                else "Set APP_BASE_URL to the public app origin, e.g. https://example.vercel.app."
            ),
        )
    )

    dkim_selector = _text(sender.get("dkim_selector"))
    checks.append(
        Check(
            id="dkim",
            severity="ok" if dkim_selector else "block",
            title="DKIM selector",
            detail=(
                f"Sender uses DKIM selector '{dkim_selector}'."
                if dkim_selector
                else "The sender has no DKIM selector, so outgoing mail cannot be signed reliably."
            ),
            fix_hint=(
                None
                if dkim_selector
                else "Add the selector shown by your mail provider in the sender settings."
            ),
        )
    )

    from_domain, smtp_domain = _sender_domains(sender)
    try:
        validate_sender(sender)
        aligned = True
    except ConfigError:
        aligned = False
    checks.append(
        Check(
            id="from_alignment",
            severity="ok" if aligned else "block",
            title="From domain is not aligned with SMTP account",
            detail=(
                f"From domain '{from_domain}' matches SMTP account domain "
                f"'{smtp_domain}'."
                if aligned
                else (
                    f"{from_domain} does not match {smtp_domain}. "
                    "SPF/DKIM will fail; receivers will treat this as spoofing."
                )
            ),
            fix_hint=(
                None
                if aligned
                else (
                    f"Change the From address to @{smtp_domain}, or change the "
                    f"sender's SMTP username to the @{from_domain} account."
                )
            ),
        )
    )

    if campaign_id is not None:
        recipients_severity = "ok" if contacts else "block"
        recipients_detail = (
            f"{len(contacts)} recipients available in campaign {campaign_id}."
            if contacts
            else "This campaign has no recipients yet — required before it can send."
        )
        recipients_hint = (
            None if contacts else "Sync the campaign sheet before starting this campaign."
        )
    else:
        recipients_severity = "ok"
        recipients_detail = (
            f"{len(contacts)} contacts available."
            if contacts
            else "No contacts imported yet — required before a campaign can send."
        )
        recipients_hint = None
    checks.append(
        Check(
            id="recipients",
            severity=recipients_severity,
            title="Campaign recipients",
            detail=recipients_detail,
            fix_hint=recipients_hint,
        )
    )

    dns = _dns_checks(cfg, sender)
    dmarc = dns.get("dmarc") or {}
    dmarc_status = _text(dmarc.get("status"))
    dmarc_policy = _text(dmarc.get("policy")).lower()
    dmarc_ok = dmarc_status == "pass" and dmarc_policy not in {"", "none"}
    if dmarc_status == "pass" and dmarc_policy == "none":
        dmarc_detail = (
            "DMARC is published with p=none, which only monitors and does not "
            "protect the domain."
        )
    elif not dmarc_ok:
        dmarc_detail = (
            "The DMARC lookup failed; check DNS connectivity before launching."
            if dmarc_status == "error"
            else "No DMARC record was found for the sending domain."
        )
    else:
        dmarc_detail = f"DMARC is published with p={dmarc_policy}."
    checks.append(
        Check(
            id="dmarc",
            severity="ok" if dmarc_ok else "warn",
            title="DMARC policy",
            detail=dmarc_detail,
            fix_hint=(
                None
                if dmarc_ok
                else "Publish a DMARC record and move from p=none to p=quarantine or p=reject."
            ),
        )
    )

    warmup_running = warmup.warmup_active(sender)
    if warmup_running:
        remaining = warmup.warmup_days_remaining(sender)
        cap = warmup.effective_daily_cap(sender)
        if warmup._daily_limit(sender) == 0:
            warmup_detail = (
                "Warm-up active — "
                f"{remaining} day(s) remaining, cap set to {cap}/day by the "
                "warm-up curve (sender has no explicit daily_limit)."
            )
        else:
            warmup_detail = (
                "Warm-up active — "
                f"{remaining} day(s) remaining, cap reduced to {cap}/day."
            )
    else:
        warmup_detail = "No warm-up period is pending."
    checks.append(
        Check(
            id="warmup",
            severity="warn" if warmup_running else "ok",
            title="Domain warm-up",
            detail=warmup_detail,
            fix_hint=(
                "Keep daily volume low until the warm-up period finishes."
                if warmup_running
                else None
            ),
        )
    )

    credential_key = _text(getattr(cfg, "SENDER_CREDENTIAL_KEY", ""))
    checks.append(
        Check(
            id="credential_key",
            severity="ok" if credential_key else "warn",
            title="Dedicated credential key",
            detail=(
                "SENDER_CREDENTIAL_KEY is set."
                if credential_key
                else (
                    "SENDER_CREDENTIAL_KEY is unset, so stored sender credentials "
                    "fall back to SESSION_SECRET."
                )
            ),
            fix_hint=(
                None
                if credential_key
                else (
                    "Set a dedicated SENDER_CREDENTIAL_KEY; keep "
                    "SENDER_CREDENTIAL_KEY_LEGACY only while rotating old values."
                )
            ),
        )
    )

    spf = dns.get("spf") or {}
    spf_status = _text(spf.get("status"))
    spf_ok = spf_status == "pass"
    spf_detail = (
        "An SPF record is published for the sending domain."
        if spf_ok
        else (
            "The SPF lookup failed; check DNS connectivity before launching."
            if spf_status == "error"
            else "No SPF record was found for the sending domain."
        )
    )
    checks.append(
        Check(
            id="spf",
            severity="ok" if spf_ok else "warn",
            title="SPF record",
            detail=spf_detail,
            fix_hint=(
                None
                if spf_ok
                else "Publish one SPF TXT record that includes your mail provider."
            ),
        )
    )

    return checks


def preflight_summary(checks: list[Check]) -> dict[str, Any]:
    """Serialises checks with aggregate block/warn flags for the API."""
    return {
        "blocked": any(check.severity == "block" for check in checks),
        "warned": any(check.severity == "warn" for check in checks),
        "checks": [asdict(check) for check in checks],
    }
