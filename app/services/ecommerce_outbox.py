import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_factory
from app.models import EcommercePushOutbox, Variant
from app.providers.dto import normalize_barcode
from app.providers.runtime import get_ecommerce_provider
from app.services.push_result import PushResult

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_DEAD = "dead"

_CLAIM_LEASE = timedelta(seconds=60)
_MAX_IMMEDIATE_FLUSHES = 5
_MAX_ATTEMPTS = 15
_ERROR_MAX_LEN = 2000


def retry_delay_seconds(attempts: int) -> int:
    """15s, 30s, 60s, 120s, 240s, then cap at 5 minutes."""
    return min(300, 15 * (2 ** max(0, attempts - 1)))


async def ensure_ecommerce_push_outbox_table() -> None:
    async with async_session_factory() as db:
        await db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS ecommerce_push_outbox (
                    id SERIAL PRIMARY KEY,
                    barcode VARCHAR(50) NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',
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
                "ALTER TABLE ecommerce_push_outbox "
                "ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'pending'"
            )
        )
        await db.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_ecommerce_push_outbox_barcode "
                "ON ecommerce_push_outbox (barcode)"
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_ecommerce_push_outbox_next_retry_at "
                "ON ecommerce_push_outbox (next_retry_at)"
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_ecommerce_push_outbox_status_retry "
                "ON ecommerce_push_outbox (status, next_retry_at)"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS ticimax_stock_amount INTEGER"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS ticimax_variation_id INTEGER"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS list_price NUMERIC(12, 2)"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS sale_price NUMERIC(12, 2)"
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS "
                "ix_variants_ticimax_variation_id "
                "ON variants (ticimax_variation_id)"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE products "
                "ADD COLUMN IF NOT EXISTS ticimax_product_card_id INTEGER"
            )
        )
        await db.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_products_ticimax_product_card_id "
                "ON products (ticimax_product_card_id)"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE products "
                "ADD COLUMN IF NOT EXISTS discount_percent NUMERIC(5, 2)"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE products "
                "ADD COLUMN IF NOT EXISTS tax_included BOOLEAN "
                "NOT NULL DEFAULT false"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE products "
                "ADD COLUMN IF NOT EXISTS image_url VARCHAR(500)"
            )
        )
        await db.commit()


async def enqueue_ecommerce_push(db: AsyncSession, barcode: str) -> None:
    """Upsert pending Ticimax push (coalesce by barcode) in caller's transaction."""
    if not get_settings().ticimax_enabled:
        return
    code = normalize_barcode(barcode)
    if not code:
        return
    now = datetime.now(UTC)
    stmt = (
        insert(EcommercePushOutbox)
        .values(
            barcode=code,
            status=STATUS_PENDING,
            attempts=0,
            last_error=None,
            next_retry_at=now,
        )
        .on_conflict_do_update(
            index_elements=["barcode"],
            set_={
                "status": STATUS_PENDING,
                "attempts": 0,
                "last_error": None,
                "next_retry_at": now,
                "updated_at": now,
            },
        )
    )
    await db.execute(stmt)


async def pending_ecommerce_barcodes(db: AsyncSession) -> set[str]:
    """Barcodes with an active (non-dead) outbox row — pull skips stock delta for these."""
    result = await db.execute(
        select(EcommercePushOutbox.barcode).where(
            EcommercePushOutbox.status == STATUS_PENDING
        )
    )
    return set(result.scalars().all())


async def process_ecommerce_barcode_push(barcode: str) -> None:
    code = normalize_barcode(barcode)
    if not code:
        return
    try:
        codes = await _claim_due(barcode=code, limit=1)
        if not codes:
            return
        await _flush_barcode(code)
    except Exception:
        logger.exception("Ecommerce immediate push failed barcode=%s", code)


async def process_due_ecommerce_outbox(limit: int = 25) -> int:
    codes = await _claim_due(limit=limit)
    processed = 0
    for barcode in codes:
        try:
            await _flush_barcode(barcode)
            processed += 1
        except Exception:
            logger.exception("Ecommerce outbox flush failed barcode=%s", barcode)
    return processed


async def _claim_due(*, barcode: str | None = None, limit: int = 25) -> list[str]:
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        async with db.begin():
            stmt = select(EcommercePushOutbox).where(
                EcommercePushOutbox.status == STATUS_PENDING,
                EcommercePushOutbox.next_retry_at <= now,
            )
            if barcode is not None:
                stmt = stmt.where(EcommercePushOutbox.barcode == barcode)
            stmt = (
                stmt.order_by(EcommercePushOutbox.next_retry_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            rows = list((await db.execute(stmt)).scalars())
            claimed: list[str] = []
            for row in rows:
                # Lease only this row; others remain claimable (no head-of-line block).
                row.next_retry_at = now + _CLAIM_LEASE
                row.updated_at = now
                claimed.append(row.barcode)
            return claimed


async def _flush_barcode(barcode: str) -> None:
    for _ in range(_MAX_IMMEDIATE_FLUSHES):
        async with async_session_factory() as db:
            async with db.begin():
                variant = (
                    await db.execute(
                        select(Variant)
                        .where(Variant.barcode == barcode)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if variant is None:
                    row = (
                        await db.execute(
                            select(EcommercePushOutbox).where(
                                EcommercePushOutbox.barcode == barcode
                            )
                        )
                    ).scalar_one_or_none()
                    if row is not None:
                        await db.delete(row)
                    logger.warning(
                        "Ecommerce outbox dropped; local variant missing barcode=%s",
                        barcode,
                    )
                    return
                snapshot_qty = max(0, int(variant.stock_amount))
                variation_id = variant.ticimax_variation_id

        result = await _push_stock_snapshot(barcode, snapshot_qty, variation_id)
        should_stop = await _ack_outbox(barcode, result)
        if should_stop:
            return
    logger.warning(
        "Ecommerce outbox still dirty after %s immediate pushes barcode=%s",
        _MAX_IMMEDIATE_FLUSHES,
        barcode,
    )


_BARCODE_NOT_ON_TICIMAX = "Barkod Ticimax'ta bulunamadı"


async def _push_stock_snapshot(
    barcode: str,
    qty: int,
    variation_id: int | None,
) -> PushResult:
    provider = get_ecommerce_provider()
    if provider is None:
        return PushResult(ok=False, amount_pushed=0, error="Ticimax provider not ready")
    try:
        # Orphan / store-only barcode: resolve once; empty SelectVaryasyon → dead.
        if variation_id is None:
            found = await provider.get_variation_by_barcode(barcode)
            if found is None or found.external_id is None:
                logger.warning(
                    "Ecommerce outbox permanent miss barcode=%s (%s)",
                    barcode,
                    _BARCODE_NOT_ON_TICIMAX,
                )
                return PushResult(
                    ok=False,
                    amount_pushed=qty,
                    error=_BARCODE_NOT_ON_TICIMAX,
                    permanent=True,
                )
            variation_id = int(found.external_id)

        resolved_id = await provider.push_stock(
            barcode,
            qty,
            variation_id=variation_id,
        )
        return PushResult(
            ok=True,
            amount_pushed=qty,
            error=None,
            external_id=resolved_id,
        )
    except LookupError as exc:
        message = str(exc).strip() or _BARCODE_NOT_ON_TICIMAX
        logger.warning(
            "Ecommerce outbox permanent miss barcode=%s error=%s",
            barcode,
            message,
        )
        return PushResult(
            ok=False,
            amount_pushed=qty,
            error=message[:_ERROR_MAX_LEN],
            permanent=True,
        )
    except Exception as exc:
        logger.exception("Ticimax push_stock failed barcode=%s", barcode)
        return PushResult(ok=False, amount_pushed=qty, error=str(exc)[:_ERROR_MAX_LEN])


async def _ack_outbox(barcode: str, result: PushResult) -> bool:
    """
    Persist push outcome.

    On success with matching local stock: set ticimax_stock_amount = pushed_qty
    and drop the outbox row. Failures use exponential backoff; after
    _MAX_ATTEMPTS the row is marked dead so it no longer blocks the queue/pull.
    """
    now = datetime.now(UTC)
    async with async_session_factory() as db:
        async with db.begin():
            row = (
                await db.execute(
                    select(EcommercePushOutbox)
                    .where(EcommercePushOutbox.barcode == barcode)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                return True

            variant = (
                await db.execute(
                    select(Variant)
                    .where(Variant.barcode == barcode)
                    .with_for_update()
                )
            ).scalar_one_or_none()

            if variant is None:
                await db.delete(row)
                return True

            if result.external_id is not None and variant.ticimax_variation_id is None:
                variant.ticimax_variation_id = int(result.external_id)

            if result.ok and variant.stock_amount == result.amount_pushed:
                variant.ticimax_stock_amount = result.amount_pushed
                variant.ticimax_pushed_at = now
                await db.delete(row)
                return True

            if result.ok:
                row.status = STATUS_PENDING
                row.next_retry_at = now
                row.updated_at = now
                row.last_error = None
                logger.info(
                    "Ecommerce outbox local moved during push barcode=%s "
                    "pushed=%s local=%s; will push again",
                    barcode,
                    result.amount_pushed,
                    variant.stock_amount,
                )
                return False

            row.attempts += 1
            row.last_error = (result.error or "unknown error")[:_ERROR_MAX_LEN]
            row.updated_at = now
            permanent = bool(result.permanent) or row.last_error == _BARCODE_NOT_ON_TICIMAX
            if permanent or row.attempts >= _MAX_ATTEMPTS:
                row.status = STATUS_DEAD
                row.next_retry_at = now + timedelta(days=3650)
                logger.error(
                    "Ecommerce outbox DEAD barcode=%s attempts=%s permanent=%s error=%s",
                    barcode,
                    row.attempts,
                    permanent,
                    row.last_error,
                )
                return True

            delay = retry_delay_seconds(row.attempts)
            row.status = STATUS_PENDING
            row.next_retry_at = now + timedelta(seconds=delay)
            logger.error(
                "Ecommerce outbox retry scheduled barcode=%s attempts=%s "
                "in %ss error=%s",
                barcode,
                row.attempts,
                delay,
                row.last_error,
            )
            return True
