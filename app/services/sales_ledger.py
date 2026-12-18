from datetime import datetime
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory
from app.models import Product, SaleEvent, Variant
from app.services.pos_display import prices_for_product

ISTANBUL = ZoneInfo("Europe/Istanbul")
CHANNEL_STORE = "magaza"
CHANNEL_SITE = "ticimax"
CHANNEL_SITE_LEGACY = "ideasoft"
CHANNEL_TRENDYOL = "trendyol"
KIND_SALE = "sale"
KIND_RETURN = "return"
_MONEY = Decimal("0.01")


def istanbul_now() -> datetime:
    return datetime.now(ISTANBUL)


def as_istanbul(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=ISTANBUL)
    return value.astimezone(ISTANBUL)


def day_bounds(day) -> tuple[datetime, datetime]:
    return range_bounds(day, day)


def range_bounds(start, end) -> tuple[datetime, datetime]:
    from datetime import timedelta

    begin = datetime(start.year, start.month, start.day, tzinfo=ISTANBUL)
    finish = datetime(end.year, end.month, end.day, tzinfo=ISTANBUL) + timedelta(days=1)
    return begin, finish


def money(value: Decimal | int | float | str | None) -> Decimal:
    try:
        return Decimal(str(value or 0)).quantize(_MONEY)
    except Exception:
        return Decimal("0.00")


async def ensure_sale_events_table() -> None:
    async with async_session_factory() as db:
        await db.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS sale_events (
                    id SERIAL PRIMARY KEY,
                    channel VARCHAR(20) NOT NULL,
                    kind VARCHAR(20) NOT NULL,
                    external_id VARCHAR(120) NOT NULL,
                    order_ref VARCHAR(80),
                    occurred_at TIMESTAMPTZ NOT NULL,
                    barcode VARCHAR(50) NOT NULL,
                    variant_code VARCHAR(50),
                    product_name VARCHAR(500) NOT NULL,
                    size VARCHAR(50) NOT NULL DEFAULT '',
                    color VARCHAR(100) NOT NULL DEFAULT '',
                    quantity INTEGER NOT NULL,
                    unit_price NUMERIC(12, 2) NOT NULL,
                    line_total NUMERIC(12, 2) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )
        await db.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ix_sale_events_channel_external "
                "ON sale_events (channel, external_id)"
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_sale_events_occurred_at "
                "ON sale_events (occurred_at)"
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_sale_events_channel_occurred "
                "ON sale_events (channel, occurred_at)"
            )
        )
        await db.commit()


async def record_event(
    db: AsyncSession,
    *,
    channel: str,
    kind: str,
    external_id: str,
    occurred_at: datetime,
    barcode: str,
    product_name: str,
    quantity: int,
    unit_price: Decimal,
    variant_code: str | None = None,
    size: str = "",
    color: str = "",
    order_ref: str | None = None,
) -> bool:
    qty = max(0, int(quantity))
    if qty <= 0:
        return False
    unit = money(unit_price)
    stmt = (
        insert(SaleEvent)
        .values(
            channel=channel,
            kind=kind,
            external_id=external_id,
            order_ref=order_ref,
            occurred_at=as_istanbul(occurred_at),
            barcode=(barcode or "").strip() or "-",
            variant_code=variant_code,
            product_name=(product_name or "Ürün").strip() or "Ürün",
            size=size or "",
            color=color or "",
            quantity=qty,
            unit_price=unit,
            line_total=money(unit * qty),
        )
        .on_conflict_do_nothing(index_elements=["channel", "external_id"])
    )
    result = await db.execute(stmt.returning(SaleEvent.id))
    return result.scalar_one_or_none() is not None


async def record_pos_movement(
    db: AsyncSession,
    variant: Variant,
    product: Product,
    quantity: int,
    *,
    kind: str,
    order_ref: str | None = "kasa",
    unit_price: Decimal | None = None,
) -> None:
    _list_price, sale_price, _discount = prices_for_product(product)
    await record_event(
        db,
        channel=CHANNEL_STORE,
        kind=kind,
        external_id=f"pos:{uuid4()}",
        occurred_at=istanbul_now(),
        barcode=variant.barcode,
        variant_code=variant.variant_code,
        product_name=product.name,
        size=variant.size,
        color=variant.color,
        quantity=quantity,
        unit_price=sale_price if unit_price is None else unit_price,
        order_ref=order_ref,
    )


async def sale_exists(db: AsyncSession, channel: str, sale_external_id: str) -> bool:
    row = (
        await db.execute(
            select(SaleEvent.id).where(
                SaleEvent.channel == channel,
                SaleEvent.external_id == sale_external_id,
                SaleEvent.kind == KIND_SALE,
            )
        )
    ).first()
    return row is not None
