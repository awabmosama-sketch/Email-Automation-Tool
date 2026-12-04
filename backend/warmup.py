"""Daily sending caps for a domain in warm-up.

The curve is intentionally conservative: a sender starts at five messages per
day and doubles roughly every few days. A sender with no ``warmup_started_at``
is treated as fully warmed rather than as day zero, so pre-migration rows keep
their existing daily limit.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

WARMUP_CURVE = [5, 8, 12, 18, 25, 35, 50, 70, 100, 150, 200, 300]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _started_at(sender: dict[str, Any]) -> datetime | None:
    value = sender.get("warmup_started_at")
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _days_elapsed(sender: dict[str, Any]) -> int | None:
    started = _started_at(sender)
    if started is None:
        return None
    return max(0, (_utcnow() - started).days)


def _daily_limit(sender: dict[str, Any]) -> int:
    try:
        return int(sender.get("daily_limit") or 0)
    except (TypeError, ValueError):
        return 0


def effective_daily_cap(sender: dict[str, Any]) -> int:
    """Returns the sender's daily cap, reduced while warm-up is active."""
    limit = _daily_limit(sender)
    if sender.get("warmup_disabled"):
        return limit
    days = _days_elapsed(sender)
    if days is None or days >= len(WARMUP_CURVE):
        return limit
    curve_value = WARMUP_CURVE[days]
    if limit == 0:
        # 0 means "no daily cap" everywhere else. During warm-up it must not
        # bypass the safety rail, so the curve supplies the cap instead.
        return curve_value
    return min(limit, curve_value)


def warmup_active(sender: dict[str, Any]) -> bool:
    """True only while a sender is inside the configured warm-up curve."""
    if sender.get("warmup_disabled"):
        return False
    days = _days_elapsed(sender)
    return days is not None and days < len(WARMUP_CURVE)


def warmup_days_remaining(sender: dict[str, Any]) -> int:
    """Days left on the warm-up curve, or zero when it does not apply."""
    if not warmup_active(sender):
        return 0
    days = _days_elapsed(sender)
    if days is None:
        return 0
    return max(0, len(WARMUP_CURVE) - days)
