import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.ecommerce_outbox import (
    enqueue_ecommerce_push,
    process_due_ecommerce_outbox,
)
from app.services.pull_stats import PullStats
from app.services.stock_echo import channel_pull_blocked
from app.services.trendyol_client import fetch_trendyol_stock_by_barcode
from app.services.trendyol_outbox import pending_trendyol_variant_codes

logger = logging.getLogger(__name__)

_pull_lock = asyncio.Lock()


async def apply_trendyol_stock_deltas(
    db: AsyncSession, remote_by_barcode: dict[str, int]
) -> PullStats:
    """
    Observe Trendyol quantities.

    Default (TRENDYOL_PULL_OVERWRITE_STOCK=false): never overwrite POS
    stock_amount and never enqueue a Ticimax push. Sale/cancel quantity is
    owned by trendyol_orders. First sighting may still record the mirror
    baseline.

    Legacy overwrite mode applies marketplace deltas, but pending/in-flight
    outbox rows and the post-push cooldown still block stock mutation so a
    stale listing cannot echo POS back.
    """
    stats = PullStats(remote_skus=len(remote_by_barcode))
    if not remote_by_barcode:
        return stats

    settings = get_settings()
    pending_push = await pending_trendyol_variant_codes(db)
    result = await db.execute(
        select(Variant)
        .where(Variant.barcode.in_(remote_by_barcode.keys()))
        .with_for_update()
    )
    variants = list(result.scalars())
    seen = {variant.barcode for variant in variants}
    stats.missing_locally = len(remote_by_barcode) - len(seen)
    now = datetime.now(UTC)

    for variant in variants:
        remote = remote_by_barcode[variant.barcode]
        blocked = channel_pull_blocked(
            pending_push=variant.variant_code in pending_push,
            pushed_at=getattr(variant, "trendyol_pushed_at", None),
            cooldown_seconds=settings.trendyol_pull_cooldown_seconds,
            now=now,
        )
        if blocked:
            stats.skipped_pending_push += 1
            continue

        if not settings.trendyol_pull_overwrite_stock:
            if variant.trendyol_stock_amount is None:
                variant.trendyol_stock_amount = remote
                stats.baselined += 1
            else:
                stats.unchanged += 1
            continue

        if variant.trendyol_stock_amount is None:
            variant.trendyol_stock_amount = remote
            stats.baselined += 1
            continue

        delta = remote - variant.trendyol_stock_amount
        if delta == 0:
            stats.unchanged += 1
            continue

        previous = variant.stock_amount
        variant.stock_amount = max(0, variant.stock_amount + delta)
        variant.trendyol_stock_amount = remote
        stats.applied += 1
        await enqueue_ecommerce_push(db, variant.barcode)
        logger.info(
            "Trendyol inbound delta sku=%s barcode=%s delta=%s local %s→%s trendyol=%s",
            variant.variant_code,
            variant.barcode,
            delta,
            previous,
            variant.stock_amount,
            remote,
        )

    return stats


async def pull_trendyol_stock() -> PullStats:
    async with _pull_lock:
        remote_by_barcode = await fetch_trendyol_stock_by_barcode()
        async with async_session_factory() as db:
            async with db.begin():
                stats = await apply_trendyol_stock_deltas(db, remote_by_barcode)
        if stats.applied:
            await process_due_ecommerce_outbox()
        return stats


async def ensure_trendyol_stock_column() -> None:
    async with async_session_factory() as db:
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS trendyol_stock_amount INTEGER"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS trendyol_pushed_at TIMESTAMPTZ"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS ticimax_pushed_at TIMESTAMPTZ"
            )
        )
        await db.commit()
