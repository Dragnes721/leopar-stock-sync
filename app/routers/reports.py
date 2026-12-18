from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import SaleEvent
from app.security import require_pos_api_key
from app.config import get_settings
from app.services.ecommerce_orders import ingest_ticimax_orders
from app.services.sales_ledger import (
    CHANNEL_SITE,
    CHANNEL_SITE_LEGACY,
    CHANNEL_STORE,
    CHANNEL_TRENDYOL,
    KIND_SALE,
    day_bounds,
    istanbul_now,
    money,
    range_bounds,
)
from app.services.trendyol_orders import ingest_trendyol_orders

router = APIRouter(
    prefix="/api/v1/reports",
    tags=["reports"],
    dependencies=[Depends(require_pos_api_key)],
)

_CHANNELS = (CHANNEL_STORE, CHANNEL_SITE, CHANNEL_TRENDYOL)
_SITE_CHANNELS = (CHANNEL_SITE, CHANNEL_SITE_LEGACY)
_REMOTE = (CHANNEL_SITE, CHANNEL_SITE_LEGACY, CHANNEL_TRENDYOL)
_MAX_RANGE_DAYS = 366


class ChannelTotals(BaseModel):
    quantity: int
    revenue: Decimal


class ProductRow(BaseModel):
    barcode: str
    variant_code: str | None
    product_name: str
    size: str
    color: str
    magaza_qty: int
    ideasoft_qty: int
    trendyol_qty: int
    quantity: int
    revenue: Decimal


class EventRow(BaseModel):
    occurred_at: datetime
    channel: str
    kind: str
    product_name: str
    barcode: str
    size: str
    color: str
    quantity: int
    line_total: Decimal
    order_ref: str | None


class DailyReport(BaseModel):
    start: str
    end: str
    date: str
    channels: dict[str, ChannelTotals]
    total: ChannelTotals
    products: list[ProductRow]
    events: list[EventRow]


class OrderAlert(BaseModel):
    id: int
    channel: str
    product_name: str
    barcode: str
    size: str
    color: str
    quantity: int
    line_total: Decimal
    occurred_at: datetime
    order_ref: str | None


class AlertsResponse(BaseModel):
    today: str
    latest_id: int
    today_count: int
    ideasoft_count: int
    trendyol_count: int
    new_events: list[OrderAlert]


def _empty_channel() -> ChannelTotals:
    return ChannelTotals(quantity=0, revenue=money(0))


def _signed(event: SaleEvent) -> tuple[int, Decimal]:
    qty = event.quantity if event.kind == KIND_SALE else -event.quantity
    total = event.line_total if event.kind == KIND_SALE else -event.line_total
    return qty, total


def _resolve_range(
    day: date | None,
    start: date | None,
    end: date | None,
) -> tuple[date, date]:
    today = istanbul_now().date()
    range_start = start or day or today
    range_end = end or start or day or today
    if range_end < range_start:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bitiş tarihi başlangıçtan önce olamaz",
        )
    if (range_end - range_start).days > _MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tarih aralığı en fazla 1 yıl olabilir",
        )
    return range_start, range_end


def _to_alert(event: SaleEvent) -> OrderAlert:
    return OrderAlert(
        id=event.id,
        channel=event.channel,
        product_name=event.product_name,
        barcode=event.barcode,
        size=event.size,
        color=event.color,
        quantity=event.quantity,
        line_total=money(event.line_total),
        occurred_at=event.occurred_at,
        order_ref=event.order_ref,
    )


@router.get("/daily", response_model=DailyReport)
async def daily_report(
    day: date | None = Query(default=None),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> DailyReport:
    range_start, range_end = _resolve_range(day, start, end)
    begin, finish = range_bounds(range_start, range_end)
    rows = list(
        (
            await db.execute(
                select(SaleEvent)
                .where(SaleEvent.occurred_at >= begin, SaleEvent.occurred_at < finish)
                .order_by(SaleEvent.occurred_at.desc(), SaleEvent.id.desc())
            )
        ).scalars()
    )

    channels = {name: _empty_channel() for name in _CHANNELS}
    by_product: dict[tuple, dict[str, Decimal | int | str | None]] = defaultdict(
        lambda: {
            "magaza_qty": 0,
            "ideasoft_qty": 0,
            "trendyol_qty": 0,
            "quantity": 0,
            "revenue": money(0),
            "barcode": "",
            "variant_code": None,
            "product_name": "",
            "size": "",
            "color": "",
        }
    )

    events: list[EventRow] = []
    for event in rows:
        qty, total = _signed(event)
        channel_key = (
            CHANNEL_SITE if event.channel in _SITE_CHANNELS else event.channel
        )
        bucket = channels.get(channel_key)
        if bucket is not None:
            bucket.quantity += qty
            bucket.revenue = money(bucket.revenue + total)
        key = (event.barcode, event.size, event.color, event.product_name)
        row = by_product[key]
        row["barcode"] = event.barcode
        row["variant_code"] = event.variant_code
        row["product_name"] = event.product_name
        row["size"] = event.size
        row["color"] = event.color
        row["quantity"] = int(row["quantity"]) + qty
        row["revenue"] = money(row["revenue"] + total)
        qty_field = {
            CHANNEL_STORE: "magaza_qty",
            CHANNEL_SITE: "ideasoft_qty",
            CHANNEL_SITE_LEGACY: "ideasoft_qty",
            CHANNEL_TRENDYOL: "trendyol_qty",
        }.get(event.channel)
        if qty_field:
            row[qty_field] = int(row[qty_field]) + qty
        events.append(
            EventRow(
                occurred_at=event.occurred_at,
                channel=channel_key,
                kind=event.kind,
                product_name=event.product_name,
                barcode=event.barcode,
                size=event.size,
                color=event.color,
                quantity=event.quantity if event.kind == KIND_SALE else -event.quantity,
                line_total=money(total),
                order_ref=event.order_ref,
            )
        )

    total = ChannelTotals(
        quantity=sum(item.quantity for item in channels.values()),
        revenue=money(sum((item.revenue for item in channels.values()), money(0))),
    )
    products = [
        ProductRow(
            barcode=str(row["barcode"]),
            variant_code=row["variant_code"] if isinstance(row["variant_code"], str) else None,
            product_name=str(row["product_name"]),
            size=str(row["size"]),
            color=str(row["color"]),
            magaza_qty=int(row["magaza_qty"]),
            ideasoft_qty=int(row["ideasoft_qty"]),
            trendyol_qty=int(row["trendyol_qty"]),
            quantity=int(row["quantity"]),
            revenue=money(row["revenue"]),
        )
        for row in by_product.values()
        if int(row["quantity"]) or row["revenue"]
    ]
    products.sort(key=lambda item: (-item.revenue, item.product_name))
    return DailyReport(
        start=range_start.isoformat(),
        end=range_end.isoformat(),
        date=range_start.isoformat(),
        channels=channels,
        total=total,
        products=products,
        events=events[:500],
    )


@router.get("/alerts", response_model=AlertsResponse)
async def order_alerts(
    after_id: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> AlertsResponse:
    today = istanbul_now().date()
    begin, finish = day_bounds(today)
    latest = (
        await db.execute(select(func.coalesce(func.max(SaleEvent.id), 0)))
    ).scalar_one()
    today_rows = list(
        (
            await db.execute(
                select(SaleEvent)
                .where(
                    SaleEvent.channel.in_(_REMOTE),
                    SaleEvent.kind == KIND_SALE,
                    SaleEvent.occurred_at >= begin,
                    SaleEvent.occurred_at < finish,
                )
                .order_by(SaleEvent.id.desc())
            )
        ).scalars()
    )
    new_rows = list(
        (
            await db.execute(
                select(SaleEvent)
                .where(
                    SaleEvent.channel.in_(_REMOTE),
                    SaleEvent.kind == KIND_SALE,
                    SaleEvent.id > after_id,
                    SaleEvent.occurred_at >= begin,
                )
                .order_by(SaleEvent.id.asc())
                .limit(40)
            )
        ).scalars()
    )
    return AlertsResponse(
        today=today.isoformat(),
        latest_id=int(latest or 0),
        today_count=len(today_rows),
        ideasoft_count=sum(1 for row in today_rows if row.channel in _SITE_CHANNELS),
        trendyol_count=sum(1 for row in today_rows if row.channel == CHANNEL_TRENDYOL),
        new_events=[_to_alert(row) for row in new_rows],
    )


@router.post("/refresh")
async def refresh_remote_orders(
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
) -> dict[str, dict[str, int]]:
    site: dict[str, int] = {}
    if get_settings().ticimax_enabled:
        site = await ingest_ticimax_orders()
    if start is None and end is None:
        trendyol = await ingest_trendyol_orders()
    else:
        range_start, range_end = _resolve_range(None, start, end)
        trendyol = await ingest_trendyol_orders(start=range_start, end=range_end)
    # Keep legacy "ideasoft" key so older report UI still reads site ingest counts.
    return {"ticimax": site, "ideasoft": site, "trendyol": trendyol}
