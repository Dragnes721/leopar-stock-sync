import logging
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.auth_manager import IdeaSoftAuthManager
from app.services.ideasoft_client import _HTTP_TIMEOUT
from app.services.sales_ledger import (
    CHANNEL_SITE,
    KIND_RETURN,
    KIND_SALE,
    money,
    record_event,
    sale_exists,
)

logger = logging.getLogger(__name__)

ISTANBUL = ZoneInfo("Europe/Istanbul")
_SALE_STATUS = {
    "approved",
    "preparing",
    "shipped",
    "delivered",
    "packed",
    "completed",
}
_CANCELLED = {"cancelled", "canceled", "returned", "refunded"}
_PAID = {"success", "paid", "completed"}


def _as_order_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        inner = payload.get("data")
        if isinstance(inner, dict):
            payload = inner
        for key in ("data", "orders", "items"):
            nested = payload.get(key) if isinstance(payload, dict) else None
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
        if isinstance(payload, dict) and "id" in payload:
            return [payload]
    return []


def _unwrap_order(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    inner = payload.get("data")
    if isinstance(inner, dict) and ("id" in inner or "orderItems" in inner):
        return inner
    return payload


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=ISTANBUL)
    return parsed.astimezone(ISTANBUL)


def _items(order: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("orderItems", "items", "order_items"):
        value = order.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _line_unit_price(item: dict[str, Any]) -> Decimal:
    price = money(
        item.get("productPrice")
        if item.get("productPrice") is not None
        else item.get("price")
    )
    discount = money(item.get("productDiscount") or item.get("discount") or 0)
    tax = Decimal(str(item.get("productTax") if item.get("productTax") is not None else item.get("tax") or 0))
    net = max(Decimal("0.00"), price - discount)
    if tax <= 0:
        return money(net)
    return money(net * (Decimal("100") + tax) / Decimal("100"))


def _item_identity(item: dict[str, Any]) -> tuple[str, str, str, int]:
    product = item.get("product") if isinstance(item.get("product"), dict) else {}
    barcode = str(
        item.get("productBarcode")
        or item.get("barcode")
        or product.get("barcode")
        or ""
    ).strip()
    sku = str(
        item.get("productSku")
        or item.get("sku")
        or item.get("stockCode")
        or product.get("sku")
        or product.get("stockCode")
        or ""
    ).strip()
    name = str(
        item.get("productName")
        or item.get("name")
        or product.get("name")
        or sku
        or barcode
        or "Ürün"
    )
    raw_qty = item.get("productQuantity")
    if raw_qty is None:
        raw_qty = item.get("quantity") or 0
    try:
        qty = int(round(float(raw_qty)))
    except (TypeError, ValueError):
        qty = 0
    return barcode, sku, name, qty


async def _variant_lookup(db, barcode: str, sku: str) -> Variant | None:
    if barcode:
        row = (
            await db.execute(select(Variant).where(Variant.barcode == barcode))
        ).scalar_one_or_none()
        if row is not None:
            return row
    if sku:
        return (
            await db.execute(select(Variant).where(Variant.variant_code == sku))
        ).scalar_one_or_none()
    return None


async def _fetch_order(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    base_url: str,
    order_id: Any,
) -> dict[str, Any] | None:
    response = await client.get(f"{base_url}/orders/{order_id}", headers=headers)
    if response.is_error:
        logger.warning(
            "IdeaSoft order detail HTTP %s for id=%s",
            response.status_code,
            order_id,
        )
        return None
    return _unwrap_order(response.json())


async def ingest_ideasoft_orders() -> dict[str, int]:
    settings = get_settings()
    async with async_session_factory() as db:
        token = await IdeaSoftAuthManager(settings).get_valid_token(db)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    base_url = settings.ideasoft_api_base_url.rstrip("/")
    stats = {"seen": 0, "sales": 0, "returns": 0}
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        page = 1
        while page <= 50:
            response = await client.get(
                f"{base_url}/orders",
                headers=headers,
                params={"page": page, "limit": 50},
            )
            if response.is_error:
                raise RuntimeError(
                    f"IdeaSoft orders HTTP {response.status_code}: {response.text}"
                )
            orders = _as_order_list(response.json())
            if not orders:
                break
            hydrated: list[dict[str, Any]] = []
            for order in orders:
                if _items(order) or order.get("id") is None:
                    hydrated.append(order)
                    continue
                detail = await _fetch_order(client, headers, base_url, order["id"])
                hydrated.append({**order, **detail} if detail else order)
            async with async_session_factory() as db:
                async with db.begin():
                    for order in hydrated:
                        stats["seen"] += 1
                        added = await _ingest_order(db, order)
                        stats["sales"] += added["sales"]
                        stats["returns"] += added["returns"]
            total_count = response.headers.get("total_count")
            if total_count and total_count.isdigit() and page * 50 >= int(total_count):
                break
            if len(orders) < 50:
                break
            page += 1
    logger.info(
        "IdeaSoft orders seen=%s sales=%s returns=%s",
        stats["seen"],
        stats["sales"],
        stats["returns"],
    )
    return stats


async def _ingest_order(db, order: dict[str, Any]) -> dict[str, int]:
    added = {"sales": 0, "returns": 0}
    order_id = order.get("id")
    if order_id is None:
        return added
    status = str(order.get("status") or "").casefold()
    payment = str(order.get("paymentStatus") or "").casefold()
    occurred = _parse_dt(order.get("createdAt") or order.get("created_at"))
    if occurred is None:
        return added
    items = _items(order)
    if not items:
        return added
    cancelled = status in _CANCELLED
    counted = (status in _SALE_STATUS or payment in _PAID) and not cancelled
    for item in items:
        item_id = item.get("id")
        if item_id is None:
            continue
        sale_id = f"order:{order_id}:item:{item_id}"
        barcode, sku, name, qty = _item_identity(item)
        if qty <= 0:
            continue
        variant = await _variant_lookup(db, barcode, sku)
        unit = _line_unit_price(item)
        common = dict(
            occurred_at=occurred,
            barcode=barcode or (variant.barcode if variant else "-"),
            variant_code=sku or (variant.variant_code if variant else None),
            product_name=name,
            size=variant.size if variant else "",
            color=variant.color if variant else "",
            quantity=qty,
            unit_price=unit,
            order_ref=str(order_id),
        )
        if counted:
            if await record_event(
                db, channel=CHANNEL_SITE, kind=KIND_SALE, external_id=sale_id, **common
            ):
                added["sales"] += 1
        elif cancelled and await sale_exists(db, CHANNEL_SITE, sale_id):
            if await record_event(
                db,
                channel=CHANNEL_SITE,
                kind=KIND_RETURN,
                external_id=f"{sale_id}:return",
                **common,
            ):
                added["returns"] += 1
    return added
