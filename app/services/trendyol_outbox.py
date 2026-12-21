import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_factory
from app.models import TrendyolPushOutbox, Variant
from app.services.push_result import PushResult
from app.services.trendyol_client import sync_stock_to_trendyol

logger = logging.getLogger(__name__)

_CLAIM_LEASE = timedelta(seconds=60)
_MAX_IMMEDIATE_FLUSHES = 5
_ERROR_MAX_LEN = 2000


def retry_delay_seconds(attempts: int) -> int:
    """15s, 30s, 60s, 120s, 240s, then cap at 5 minutes."""
    return min(300, 15 * (2 ** max(0, attempts - 1)))


async def ensure_trendyol_push_outbox_table() -> None:
    async with async_session_factory() as db:
        await db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS trendyol_push_outbox (
                    id SERIAL PRIMARY KEY,
                    variant_code VARCHAR(50) NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    next_retry_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )
        await db.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_trendyol_push_outbox_variant_code "
                "ON trendyol_push_outbox (variant_code)"
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_trendyol_push_outbox_next_retry_at "
                "ON trendyol_push_outbox (next_retry_at)"
            )
        )
        await db.commit()


async def enqueue_trendyol_push(db: AsyncSession, variant_code: str) -> None:
    """Upsert a pending push in the caller's transaction (with the stock change)."""
    if not get_settings().trendyol_enabled:
        return
    now = datetime.now(UTC)
    stmt = (
        insert(TrendyolPushOutbox)
        .values(
            variant_code=variant_code,
            attempts=0,
            last_error=None,
            next_retry_at=now,
        )
        .on_conflict_do_update(
            index_elements=["variant_code"],
            set_={
                "attempts": 0,
                "last_error": None,
                "next_retry_at": now,
                "updated_at": now,
            },
        )
    )
    await db.execute(stmt)


async def pending_trendyol_variant_codes(db: AsyncSession) -> set[str]:
    result = await db.execute(select(TrendyolPushOutbox.variant_code))
    return set(result.scalars().all())


async def process_trendyol_variant_push(variant_code: str) -> None:
    if not get_settings().trendyol_enabled:
        return
    try:
        codes = await _claim_due(variant_code=variant_code, limit=1)
        if not codes:
            return
        await _flush_variant(variant_code)
    except Exception:
        logger.exception("Trendyol immediate push failed sku=%s", variant_code)


async def process_due_trendyol_outbox(limit: int = 25) -> int:
    if not get_settings().trendyol_enabled:
        return 0
    codes = await _claim_due(limit=limit)
    processed = 0
    for variant_code in codes:
        try:
            await _flush_variant(variant_code)
            processed += 1
        except Exception:
            logger.exception("Trendyol outbox flush failed sku=%s", variant_code)
    return processed


async def _claim_due(
    *, variant_code: str | None = None, limit: int = 25
) -> list[str]:
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        async with db.begin():
            stmt = select(TrendyolPushOutbox).where(
                TrendyolPushOutbox.next_retry_at <= now
            )
            if variant_code is not None:
                stmt = stmt.where(TrendyolPushOutbox.variant_code == variant_code)
            stmt = (
                stmt.order_by(TrendyolPushOutbox.next_retry_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            rows = list((await db.execute(stmt)).scalars())
            claimed: list[str] = []
            for row in rows:
                row.next_retry_at = now + _CLAIM_LEASE
                row.updated_at = now
                claimed.append(row.variant_code)
            return claimed


async def _flush_variant(variant_code: str) -> None:
    for _ in range(_MAX_IMMEDIATE_FLUSHES):
        result = await sync_stock_to_trendyol(variant_code)
        should_stop = await _ack_outbox(variant_code, result)
        if should_stop:
            return
    logger.warning(
        "Trendyol outbox still dirty after %s immediate pushes sku=%s",
        _MAX_IMMEDIATE_FLUSHES,
        variant_code,
    )


async def _ack_outbox(variant_code: str, result: PushResult) -> bool:
    """
    Persist push outcome.

    Returns True when the caller should stop (acked, missing, or backed off).
    Returns False when local stock moved during the push and should be retried now.
    """
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        async with db.begin():
            row = (
                await db.execute(
                    select(TrendyolPushOutbox)
                    .where(TrendyolPushOutbox.variant_code == variant_code)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return True

            variant = (
                await db.execute(
                    select(Variant)
                    .where(Variant.variant_code == variant_code)
                    .with_for_update()
                )
            ).scalar_one_or_none()

            if variant is None:
                await db.delete(row)
                logger.warning(
                    "Trendyol outbox dropped; local variant missing sku=%s",
                    variant_code,
                )
                return True

            if result.ok and variant.stock_amount == result.amount_pushed:
                variant.trendyol_stock_amount = result.amount_pushed
                variant.trendyol_pushed_at = now
                await db.delete(row)
                return True

            if result.ok:
                row.next_retry_at = now
                row.updated_at = now
                row.last_error = None
                logger.info(
                    "Trendyol outbox local moved during push sku=%s "
                    "pushed=%s local=%s; will push again",
                    variant_code,
                    result.amount_pushed,
                    variant.stock_amount,
                )
                return False

            row.attempts += 1
            row.last_error = (result.error or "unknown error")[:_ERROR_MAX_LEN]
            delay = retry_delay_seconds(row.attempts)
            row.next_retry_at = now + timedelta(seconds=delay)
            row.updated_at = now
            logger.error(
                "Trendyol outbox retry scheduled sku=%s attempts=%s "
                "in %ss error=%s",
                variant_code,
                row.attempts,
                delay,
                row.last_error,
            )
            return True
