import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_factory
from app.models import Product, Variant
from app.services.auth_manager import IdeaSoftAuthManager
from app.services.ideasoft_client import _HTTP_TIMEOUT, _as_product_list
from app.services.ideasoft_outbox import pending_variant_codes
from app.services.trendyol_outbox import enqueue_trendyol_push, process_due_trendyol_outbox

logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
_pull_lock = asyncio.Lock()
_MONEY = Decimal("0.01")


@dataclass
class RemoteOffer:
    stock: int
    price1: Decimal | None = None
    discount: Decimal | None = None
    discount_type: int | None = None
    tax: int | None = None
    tax_included: bool | None = None


@dataclass
class PullStats:
    remote_skus: int = 0
    baselined: int = 0
    applied: int = 0
    unchanged: int = 0
    missing_locally: int = 0
    skipped_pending_push: int = 0


def _stock_int(value: Any) -> int:
    try:
        return max(0, int(round(float(value))))
    except (TypeError, ValueError):
        return 0


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _as_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


async def fetch_ideasoft_catalog() -> dict[str, RemoteOffer]:
    settings = get_settings()
    async with async_session_factory() as db:
        access_token = await IdeaSoftAuthManager(settings).get_valid_token(db)

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    base_url = settings.ideasoft_api_base_url.rstrip("/")
    offers: dict[str, RemoteOffer] = {}

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        page = 1
        while True:
            response = await client.get(
                f"{base_url}/products",
                headers=headers,
                params={"page": page, "limit": _PAGE_SIZE},
            )
            if response.is_error:
                raise RuntimeError(
                    f"IdeaSoft product list failed (HTTP {response.status_code}): "
                    f"{response.text}"
                )
            items = _as_product_list(response.json())
            if not items:
                break
            for item in items:
                sku = str(item.get("sku") or item.get("stockCode") or "")
                if not sku:
                    continue
                tax_included = item.get("taxIncluded")
                tax_included_flag: bool | None
                if tax_included is None:
                    tax_included_flag = None
                else:
                    try:
                        tax_included_flag = bool(int(tax_included))
                    except (TypeError, ValueError):
                        tax_included_flag = bool(tax_included)
                offers[sku] = RemoteOffer(
                    stock=_stock_int(item.get("stockAmount")),
                    price1=_as_decimal(item.get("price1")),
                    discount=_as_decimal(item.get("discount")),
                    discount_type=_as_int(item.get("discountType")),
                    tax=_as_int(item.get("tax")),
                    tax_included=tax_included_flag,
                )
            if len(items) < _PAGE_SIZE:
                break
            page += 1

    return offers


async def fetch_ideasoft_stock_by_sku() -> dict[str, int]:
    catalog = await fetch_ideasoft_catalog()
    return {sku: offer.stock for sku, offer in catalog.items()}


def _apply_product_prices(product: Product, offer: RemoteOffer) -> None:
    if offer.price1 is not None:
        product.base_price = offer.price1.quantize(_MONEY)
    if offer.discount is not None and offer.discount_type == 1:
        product.discount_percent = offer.discount.quantize(_MONEY)
    if offer.tax is not None:
        product.tax_rate = offer.tax
    if offer.tax_included is not None:
        product.tax_included = offer.tax_included


async def apply_ideasoft_stock_deltas(
    db: AsyncSession, remote_catalog: dict[str, RemoteOffer]
) -> PullStats:
    """
    Apply IdeaSoft quantity changes as deltas.

    Sale / extra items on an order → IdeaSoft stock drops → local decreases.
    Return / cancel / removed items → IdeaSoft stock rises → local increases.
    First sighting only records the baseline so we do not treat catalog import
    as a fake sale.

    Parent SKU rows also refresh list price / discount for the POS display.
    """
    stats = PullStats(remote_skus=len(remote_catalog))
    if not remote_catalog:
        return stats

    pending_push = await pending_variant_codes(db)
    result = await db.execute(
        select(Variant)
        .where(Variant.variant_code.in_(remote_catalog.keys()))
        .with_for_update()
    )
    variants = list(result.scalars())
    seen = {variant.variant_code for variant in variants}
    stats.missing_locally = len(remote_catalog) - len(seen)

    for variant in variants:
        if variant.variant_code in pending_push:
            stats.skipped_pending_push += 1
            continue
        remote = remote_catalog[variant.variant_code].stock
        if variant.ideasoft_stock_amount is None:
            variant.ideasoft_stock_amount = remote
            stats.baselined += 1
            continue

        delta = remote - variant.ideasoft_stock_amount
        if delta == 0:
            stats.unchanged += 1
            continue

        previous = variant.stock_amount
        variant.stock_amount = max(0, variant.stock_amount + delta)
        variant.ideasoft_stock_amount = remote
        stats.applied += 1
        await enqueue_trendyol_push(db, variant.variant_code)
        logger.info(
            "IdeaSoft inbound delta sku=%s delta=%s local %s→%s ideasoft=%s",
            variant.variant_code,
            delta,
            previous,
            variant.stock_amount,
            remote,
        )

    products = list(
        (
            await db.execute(
                select(Product).where(Product.stock_code.in_(remote_catalog.keys()))
            )
        ).scalars()
    )
    for product in products:
        _apply_product_prices(product, remote_catalog[product.stock_code])

    return stats


async def pull_ideasoft_stock() -> PullStats:
    async with _pull_lock:
        remote_catalog = await fetch_ideasoft_catalog()
        async with async_session_factory() as db:
            async with db.begin():
                stats = await apply_ideasoft_stock_deltas(db, remote_catalog)
        if stats.applied:
            await process_due_trendyol_outbox()
        return stats


async def ensure_ideasoft_stock_column() -> None:
    async with async_session_factory() as db:
        await db.execute(
            text(
                "ALTER TABLE variants "
                "ADD COLUMN IF NOT EXISTS ideasoft_stock_amount INTEGER"
            )
        )
        await db.commit()


async def ensure_product_pricing_columns() -> None:
    async with async_session_factory() as db:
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
                "UPDATE products SET discount_percent = 10 "
                "WHERE discount_percent IS NULL"
            )
        )
        await db.commit()
