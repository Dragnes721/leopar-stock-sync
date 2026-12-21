"""Echo / stale-read guards for marketplace stock pulls."""

from __future__ import annotations

from datetime import UTC, datetime


def in_push_cooldown(
    pushed_at: datetime | None,
    cooldown_seconds: int,
    *,
    now: datetime | None = None,
) -> bool:
    if pushed_at is None or cooldown_seconds <= 0:
        return False
    current = now or datetime.now(UTC)
    stamp = pushed_at if pushed_at.tzinfo is not None else pushed_at.replace(tzinfo=UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return (current - stamp).total_seconds() < cooldown_seconds


def pull_may_mutate_stock(*, pending_push: bool, cooldown: bool) -> bool:
    return not pending_push and not cooldown


def channel_pull_blocked(
    *,
    pending_push: bool,
    pushed_at: datetime | None,
    cooldown_seconds: int,
    now: datetime | None = None,
) -> bool:
    """True when pull must leave POS stock_amount untouched."""
    if pending_push:
        return True
    return in_push_cooldown(pushed_at, cooldown_seconds, now=now)
