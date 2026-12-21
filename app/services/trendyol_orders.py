import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.ecommerce_outbox import (
    enqueue_ecommerce_push,
    process_due_ecommerce_outbox,
)
from app.services.sales_ledger import (
    CHANNEL_TRENDYOL,
    KIND_RETURN,
    KIND_SALE,
    money,
    range_bounds,
    record_event,
    sale_exists,
)
from app.services.trendyol_client import _HTTP_TIMEOUT, _send
from app.services.trendyol_outbox import (
    enqueue_trendyol_push,
    process_due_trendyol_outbox,
)

logger = logging.getLogger(__name__)

ISTANBUL = ZoneInfo("Europe/Istanbul")
_ACTIVE_PACKAGE = {
    "created",
    "picking",
    "invoiced",
    "shipped",
    "delivered",
    "undelivered",
    "atcollectionpoint",
}
_CANCELLED_PACKAGE = {"cancelled", "returned", "unsupplied"}
_CANCELLED_LINE = {"cancelled", "returned"}


def _ms_to_dt(value: Any) -> datetime | None:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=ISTANBUL)


def apply_trendyol_order_stock(variant: Variant, qty: int, *, restore: bool) -> bool:
    """Idempotent caller must invoke this only on first sale/return insert."""
    qty = max(0, int(qty))
    if qty <= 0:
        return False
    previous = variant.stock_amount
    if restore:
        variant.stock_amount = variant.stock_amount + qty
        if variant.trendyol_stock_amount is not None:
            variant.trendyol_stock_amount = variant.trendyol_stock_amount + qty
    else:
        variant.stock_amount = max(0, variant.stock_amount - qty)
        if variant.trendyol_stock_amount is not None:
            variant.trendyol_stock_amount = max(0, variant.trendyol_stock_amount - qty)
    return variant.stock_amount != previous


async def _variant_lookup(db, barcode: str, sku: str, *, for_update: bool = False) -> Variant | None:
    if barcode:
        stmt = select(Variant).where(Variant.barcode == barcode)
        if for_update:
            stmt = stmt.with_for_update()
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is not None:
            return row
    if sku:
        stmt = select(Variant).where(Variant.variant_code == sku)
        if for_update:
            stmt = stmt.with_for_update()
        return (await db.execute(stmt)).scalar_one_or_none()
    return None


async def _apply_order_stock_and_enqueue(
    db,
    variant: Variant | None,
    qty: int,
    *,
    restore: bool,
    order_number: str,
) -> None:
    if variant is None:
        return
    if get_settings().trendyol_pull_overwrite_stock:
        return
    changed = apply_trendyol_order_stock(variant, qty, restore=restore)
    if not changed:
        return
    await enqueue_ecommerce_push(db, variant.barcode)
    await enqueue_trendyol_push(db, variant.variant_code)
    logger.info(
        "Trendyol order stock %s barcode=%s qty=%s local=%s trendyol=%s order=%s",
        "restore" if restore else "deduct",
        variant.barcode,
        qty,
        variant.stock_amount,
        variant.trendyol_stock_amount,
        order_number,
    )


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _trendyol_windows(start: datetime, end: datetime) -> list[tuple[int, int]]:
    if end <= start:
        return []
    if end - start <= timedelta(days=14):
        return [(_ms(start), _ms(end))]
    windows: list[tuple[int, int]] = []
    max_span = timedelta(days=13)
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + max_span, end)
        windows.append((_ms(cursor), _ms(chunk_end)))
        cursor = chunk_end
    return windows[:13]


async def ingest_trendyol_orders(
    lookback_days: int = 14,
    start=None,
    end=None,
) -> dict[str, int]:
    settings = get_settings()
    stats = {"seen": 0, "sales": 0, "returns": 0}
    if not settings.trendyol_enabled:
        return stats

    now = datetime.now(ISTANBUL)
    if start is not None and end is not None:
        begin, finish = range_bounds(start, end)
        finish = min(finish, now)
        if begin >= finish:
            return stats
    else:
        finish = now
        begin = now - timedelta(days=lookback_days)

    base_url = settings.trendyol_api_base_url.rstrip("/")
    seller_id = settings.trendyol_seller_id
    url = f"{base_url}/order/sellers/{seller_id}/orders"
    windows = _trendyol_windows(begin, finish)

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        for index, (start_ms, end_ms) in enumerate(windows):
            if index:
                await asyncio.sleep(2)
            await _ingest_window(client, url, start_ms, end_ms, stats)

    logger.info(
        "Trendyol orders seen=%s sales=%s returns=%s windows=%s",
        stats["seen"],
        stats["sales"],
        stats["returns"],
        len(windows),
    )
    if stats["sales"] or stats["returns"]:
        await process_due_ecommerce_outbox()
        await process_due_trendyol_outbox()
    return stats


async def _ingest_window(
    client: httpx.AsyncClient,
    url: str,
    start_ms: int,
    end_ms: int,
    stats: dict[str, int],
) -> None:
    page = 0
    while True:
        response = await _send(
            client,
            "GET",
            url,
            params={
                "startDate": start_ms,
                "endDate": end_ms,
                "page": page,
                "size": 50,
                "orderByField": "PackageLastModifiedDate",
                "orderByDirection": "DESC",
            },
        )
        if response.is_error:
            raise RuntimeError(
                f"Trendyol orders HTTP {response.status_code}: {response.text}"
            )
        payload = response.json()
        contents = payload.get("content") if isinstance(payload, dict) else None
        if not isinstance(contents, list) or not contents:
            break
        async with async_session_factory() as db:
            async with db.begin():
                for package in contents:
                    if not isinstance(package, dict):
                        continue
                    stats["seen"] += 1
                    added = await _ingest_package(db, package)
                    stats["sales"] += added["sales"]
                    stats["returns"] += added["returns"]
        total_pages = payload.get("totalPages") if isinstance(payload, dict) else 1
        page += 1
        if isinstance(total_pages, int) and page >= total_pages:
            break
        if len(contents) < 50:
            break


async def _ingest_package(db, package: dict[str, Any]) -> dict[str, int]:
    added = {"sales": 0, "returns": 0}
    status = str(package.get("status") or package.get("shipmentPackageStatus") or "").casefold()
    occurred = _ms_to_dt(package.get("orderDate"))
    if occurred is None:
        return added
    order_number = str(package.get("orderNumber") or package.get("id") or "")
    lines = package.get("lines")
    if not isinstance(lines, list):
        return added
    package_cancelled = status in _CANCELLED_PACKAGE
    package_active = status in _ACTIVE_PACKAGE or not status
    for line in lines:
        if not isinstance(line, dict):
            continue
        line_id = line.get("lineId") or line.get("id")
        if line_id is None:
            continue
        sale_id = f"line:{line_id}"
        line_status = str(line.get("orderLineItemStatusName") or "").casefold()
        qty = int(line.get("quantity") or 0)
        barcode = str(line.get("barcode") or "").strip()
        sku = str(line.get("stockCode") or "").strip()
        name = str(line.get("productName") or sku or barcode or "Ürün")
        unit = money(line.get("lineUnitPrice") or line.get("lineGrossAmount"))
        variant = await _variant_lookup(db, barcode, sku, for_update=True)
        common = dict(
            occurred_at=occurred,
            barcode=barcode or (variant.barcode if variant else "-"),
            variant_code=sku or (variant.variant_code if variant else None),
            product_name=name,
            size=(line.get("productSize") or (variant.size if variant else "") or ""),
            color=(line.get("productColor") or (variant.color if variant else "") or ""),
            quantity=qty,
            unit_price=unit,
            order_ref=order_number or None,
        )
        cancelled = package_cancelled or line_status in _CANCELLED_LINE
        if package_active and not cancelled:
            if await record_event(
                db,
                channel=CHANNEL_TRENDYOL,
                kind=KIND_SALE,
                external_id=sale_id,
                **common,
            ):
                added["sales"] += 1
                await _apply_order_stock_and_enqueue(
                    db,
                    variant,
                    qty,
                    restore=False,
                    order_number=order_number,
                )
        elif cancelled and await sale_exists(db, CHANNEL_TRENDYOL, sale_id):
            if await record_event(
                db,
                channel=CHANNEL_TRENDYOL,
                kind=KIND_RETURN,
                external_id=f"{sale_id}:return",
                **common,
            ):
                added["returns"] += 1
                await _apply_order_stock_and_enqueue(
                    db,
                    variant,
                    qty,
                    restore=True,
                    order_number=order_number,
                )
    return added
