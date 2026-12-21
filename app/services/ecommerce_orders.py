"""Ingest Ticimax orders: local stock + ticimax_stock_amount in one txn; no Ticimax outbox echo."""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory
from app.models import Product, SaleEvent, Variant
from app.providers.base import EcommerceProvider
from app.providers.dto import OrderDTO, normalize_barcode
from app.providers.runtime import get_ecommerce_provider
from app.services.sales_ledger import (
    CHANNEL_SITE,
    KIND_RETURN,
    KIND_SALE,
    istanbul_now,
    money,
    record_event,
)
from app.services.trendyol_outbox import enqueue_trendyol_push, process_due_trendyol_outbox

logger = logging.getLogger(__name__)

_RETURN_LOOKBACK_DAYS = 30


def apply_online_sale_stock(
    variant: Variant,
    qty: int,
    remote_stock: int | None,
) -> bool:
    """Align POS + Ticimax mirror to live StokAdedi after StokDustu.

    ticimax_pull already applies inbound deltas onto stock_amount. If that pull
    ran first, local stock already matches remote and this function is a no-op
    so ingest cannot drop the same unit twice.
    """
    qty = max(0, int(qty))
    changed = False
    if remote_stock is not None:
        target = max(0, int(remote_stock))
        if variant.stock_amount > target:
            variant.stock_amount = target
            changed = True
        if variant.ticimax_stock_amount is None or variant.ticimax_stock_amount > target:
            variant.ticimax_stock_amount = target
            changed = True
        return changed

    previous = variant.stock_amount
    variant.stock_amount = max(0, variant.stock_amount - qty)
    if variant.ticimax_stock_amount is not None:
        variant.ticimax_stock_amount = max(0, variant.ticimax_stock_amount - qty)
    return variant.stock_amount != previous


def return_external_id(sale_external_id: str) -> str:
    return f"{sale_external_id}:return"


async def ingest_ticimax_orders() -> dict[str, int]:
    provider = get_ecommerce_provider()
    empty = {
        "seen": 0,
        "skipped_no_stock": 0,
        "ingested": 0,
        "marked": 0,
        "sales": 0,
        "returns": 0,
        "skipped": 0,
    }
    if provider is None:
        return empty

    orders = await provider.list_pending_orders()
    stats = dict(empty)
    trendyol_codes: list[str] = []

    for order in orders:
        stats["seen"] += 1
        if order.cancelled or not order.stock_dropped:
            stats["skipped_no_stock"] += 1
            stats["skipped"] += 1
            logger.info(
                "Ticimax order skipped siparis=%s stok_dustu=%s cancelled=%s durum=%s",
                order.external_id,
                order.stock_dropped,
                order.cancelled,
                order.status_text or order.status_code,
            )
            continue

        async with async_session_factory() as db:
            async with db.begin():
                already = await order_already_ingested(db, order)
                if already:
                    added, codes = 0, []
                    logger.info(
                        "Ticimax order already ingested siparis=%s; stock unchanged",
                        order.external_id,
                    )
                else:
                    added, codes = await _ingest_order(db, order, provider)
                    if added:
                        stats["ingested"] += 1
                    stats["sales"] += added
                    trendyol_codes.extend(codes)
            # Mark outside the stock txn so a SetSiparisAktarildi failure can retry
            # without double-dropping (sale_events unique + SiparisID guard).
        try:
            await provider.mark_order_exported(order.external_id)
            stats["marked"] += 1
        except Exception:
            logger.exception(
                "SetSiparisAktarildi failed siparis=%s (sale_events already unique)",
                order.external_id,
            )

    stats["returns"] = await sync_ticimax_cancellations(provider)

    if trendyol_codes:
        await process_due_trendyol_outbox()

    logger.info(
        "Ticimax orders seen=%s skipped_no_stock=%s ingested=%s marked=%s returns=%s",
        stats["seen"],
        stats["skipped_no_stock"],
        stats["ingested"],
        stats["marked"],
        stats["returns"],
    )
    return stats


async def order_already_ingested(db: AsyncSession, order: OrderDTO) -> bool:
    prefix = f"ticimax:{order.external_id}:"
    refs = [order.external_id]
    if order.order_ref:
        refs.append(order.order_ref)
    row = (
        await db.execute(
            select(SaleEvent.id)
            .where(
                SaleEvent.channel == CHANNEL_SITE,
                SaleEvent.kind == KIND_SALE,
                or_(
                    SaleEvent.order_ref.in_(refs),
                    SaleEvent.external_id.startswith(prefix),
                ),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def sync_ticimax_cancellations(provider: EcommerceProvider) -> int:
    """Write idempotent kind=return rows for cancelled Ticimax sales.

    Stock is left to ticimax_pull. This step only corrects /rapor.
    """
    cutoff = istanbul_now() - timedelta(days=_RETURN_LOOKBACK_DAYS)
    async with async_session_factory() as db:
        sales = list(
            (
                await db.execute(
                    select(SaleEvent).where(
                        SaleEvent.channel == CHANNEL_SITE,
                        SaleEvent.kind == KIND_SALE,
                        SaleEvent.occurred_at >= cutoff,
                    )
                )
            ).scalars()
        )
        existing_returns = set(
            (
                await db.execute(
                    select(SaleEvent.external_id).where(
                        SaleEvent.channel == CHANNEL_SITE,
                        SaleEvent.kind == KIND_RETURN,
                    )
                )
            ).scalars()
        )

    pending_by_order: dict[str, list[SaleEvent]] = defaultdict(list)
    for sale in sales:
        if return_external_id(sale.external_id) in existing_returns:
            continue
        order_id = (sale.order_ref or "").strip()
        if not order_id:
            prefix = sale.external_id.split(":")
            if len(prefix) >= 2 and prefix[0] == "ticimax":
                order_id = prefix[1]
        if not order_id:
            continue
        pending_by_order[order_id].append(sale)

    written = 0
    for order_id, sale_rows in pending_by_order.items():
        try:
            order = await provider.get_order_by_id(order_id)
        except Exception:
            logger.exception(
                "Ticimax cancel check failed siparis=%s; will retry",
                order_id,
            )
            continue
        if order is None or not order.cancelled:
            continue
        async with async_session_factory() as db:
            async with db.begin():
                for sale in sale_rows:
                    inserted = await record_event(
                        db,
                        channel=CHANNEL_SITE,
                        kind=KIND_RETURN,
                        external_id=return_external_id(sale.external_id),
                        occurred_at=sale.occurred_at,
                        barcode=sale.barcode,
                        variant_code=sale.variant_code,
                        product_name=sale.product_name,
                        size=sale.size,
                        color=sale.color,
                        quantity=sale.quantity,
                        unit_price=sale.unit_price,
                        order_ref=sale.order_ref or order_id,
                    )
                    if inserted:
                        written += 1
                        logger.info(
                            "Ticimax cancel return siparis=%s barcode=%s qty=%s external_id=%s",
                            order_id,
                            sale.barcode,
                            sale.quantity,
                            sale.external_id,
                        )
    return written


async def _ingest_order(
    db: AsyncSession,
    order: OrderDTO,
    provider: EcommerceProvider,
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
            order_ref=order.external_id,
        )
        if not inserted:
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

        live = await provider.get_variation_by_barcode(barcode)
        remote_stock = None if live is None else int(live.stock)
        if remote_stock is None:
            raise RuntimeError(
                f"Ticimax live stock missing barcode={barcode} siparis={order.external_id}"
            )

        # Echo protection: do NOT enqueue Ticimax outbox (would push the echo back).
        changed = apply_online_sale_stock(variant, qty, remote_stock)
        if changed:
            await enqueue_trendyol_push(db, variant.variant_code)
            trendyol_codes.append(variant.variant_code)
        logger.info(
            "Ticimax order deducted barcode=%s qty=%s local=%s ticimax=%s "
            "remote=%s changed=%s siparis=%s",
            barcode,
            qty,
            variant.stock_amount,
            variant.ticimax_stock_amount,
            remote_stock,
            changed,
            order.external_id,
        )

    return sales, trendyol_codes


def empty_ingest_stats() -> dict[str, Any]:
    return {
        "seen": 0,
        "skipped_no_stock": 0,
        "ingested": 0,
        "marked": 0,
        "sales": 0,
        "returns": 0,
        "skipped": 0,
    }
