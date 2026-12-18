"""Ingest Ticimax orders: local stock + ticimax_stock_amount in one txn; no Ticimax outbox echo."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory
from app.models import Product, Variant
from app.providers.dto import OrderDTO, normalize_barcode
from app.providers.runtime import get_ecommerce_provider
from app.services.sales_ledger import (
    CHANNEL_SITE,
    KIND_SALE,
    money,
    record_event,
)
from app.services.trendyol_outbox import enqueue_trendyol_push, process_due_trendyol_outbox

logger = logging.getLogger(__name__)


async def ingest_ticimax_orders() -> dict[str, int]:
    provider = get_ecommerce_provider()
    if provider is None:
        return {"seen": 0, "sales": 0, "skipped": 0, "marked": 0}

    orders = await provider.list_pending_orders()
    stats = {"seen": 0, "sales": 0, "skipped": 0, "marked": 0}
    trendyol_codes: list[str] = []

    for order in orders:
        stats["seen"] += 1
        async with async_session_factory() as db:
            async with db.begin():
                added, codes = await _ingest_order(db, order)
                stats["sales"] += added
                trendyol_codes.extend(codes)
                if added or not order.items:
                    # Mark exported when we successfully recorded, or empty order.
                    # Always mark if items were all skipped? Only mark when no
                    # fatal retry needed — mark after processing to avoid re-pull.
                    pass
            # Mark outside the stock txn so a SetSiparisAktarildi failure can retry
            # without double-dropping (sale_events unique protects stock).
        try:
            await provider.mark_order_exported(order.external_id)
            stats["marked"] += 1
        except Exception:
            logger.exception(
                "SetSiparisAktarildi failed siparis=%s (sale_events already unique)",
                order.external_id,
            )

    if trendyol_codes:
        await process_due_trendyol_outbox()

    logger.info(
        "Ticimax orders seen=%s sales=%s marked=%s skipped=%s",
        stats["seen"],
        stats["sales"],
        stats["marked"],
        stats["skipped"],
    )
    return stats


async def _ingest_order(
    db: AsyncSession,
    order: OrderDTO,
) -> tuple[int, list[str]]:
    sales = 0
    trendyol_codes: list[str] = []
    for index, item in enumerate(order.items):
        barcode = normalize_barcode(item.barcode)
        qty = max(0, int(item.quantity))
        if not barcode:
            logger.warning(
                "Ticimax order item skipped: empty barcode siparis=%s",
                order.external_id,
            )
            continue
        if qty <= 0:
            continue

        external_id = f"ticimax:{order.external_id}:item:{index}:{barcode}:{qty}"
        variant = (
            await db.execute(
                select(Variant).where(Variant.barcode == barcode).with_for_update()
            )
        ).scalar_one_or_none()

        product_name = item.product_name
        size = item.size or ""
        color = ""
        variant_code = None
        if variant is not None:
            product = await db.get(Product, variant.product_id)
            product_name = product_name or (product.name if product else barcode)
            size = variant.size
            color = variant.color
            variant_code = variant.variant_code

        inserted = await record_event(
            db,
            channel=CHANNEL_SITE,
            kind=KIND_SALE,
            external_id=external_id,
            occurred_at=order.occurred_at,
            barcode=barcode,
            variant_code=variant_code,
            product_name=product_name or barcode,
            size=size,
            color=color,
            quantity=qty,
            unit_price=money(item.unit_price),
            order_ref=order.order_ref or order.external_id,
        )
        if not inserted:
            # Already ingested — do not deduct again.
            continue

        sales += 1
        if variant is None:
            logger.warning(
                "Ticimax order sale recorded without local variant barcode=%s "
                "siparis=%s",
                barcode,
                order.external_id,
            )
            continue

        # Echo protection: drop local stock AND ticimax mirror in same txn.
        # Do NOT enqueue Ticimax outbox (would push the echo back).
        variant.stock_amount = max(0, variant.stock_amount - qty)
        if variant.ticimax_stock_amount is not None:
            variant.ticimax_stock_amount = max(0, variant.ticimax_stock_amount - qty)

        await enqueue_trendyol_push(db, variant.variant_code)
        trendyol_codes.append(variant.variant_code)
        logger.info(
            "Ticimax order deducted barcode=%s qty=%s local=%s ticimax=%s siparis=%s",
            barcode,
            qty,
            variant.stock_amount,
            variant.ticimax_stock_amount,
            order.external_id,
        )

    return sales, trendyol_codes
