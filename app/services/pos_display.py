from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Product, Variant
from app.schemas import (
    FamilyColorGroup,
    FamilyPanel,
    FamilyVariant,
    ProductDisplay,
    SizeAvailability,
)

_MONEY = Decimal("0.01")
_HUNDRED = Decimal("100")


def _norm_color(color: str) -> str:
    return " ".join(color.split()).casefold()


def _size_sort_key(size: str) -> tuple[int, str | int]:
    text = size.strip()
    if text.replace(".", "", 1).isdigit():
        return (0, float(text) if "." in text else int(text))
    return (1, text.casefold())


def _money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY)


def _gross_price(net: Decimal, tax_rate: int, tax_included: bool) -> Decimal:
    if tax_included:
        return _money(net)
    return _money(net * (_HUNDRED + Decimal(tax_rate)) / _HUNDRED)


def prices_for_product(product: Product) -> tuple[Decimal, Decimal, Decimal]:
    """Return (list KDV dahil, sale KDV dahil, discount percent)."""
    list_net = Decimal(product.base_price)
    discount = Decimal(product.discount_percent or 0)
    tax_included = bool(product.tax_included)
    list_price = _gross_price(list_net, product.tax_rate, tax_included)
    sale_net = list_net
    if discount > 0:
        sale_net = list_net * (_HUNDRED - discount) / _HUNDRED
    sale_price = _gross_price(sale_net, product.tax_rate, tax_included)
    return list_price, sale_price, _money(discount)


def build_family_panel(product: Product, siblings: list[Variant]) -> FamilyPanel:
    grouped: dict[str, list[Variant]] = {}
    labels: dict[str, str] = {}
    for sibling in siblings:
        key = _norm_color(sibling.color) or "-"
        grouped.setdefault(key, []).append(sibling)
        labels.setdefault(key, sibling.color.strip() or "-")

    by_color: list[FamilyColorGroup] = []
    for key in sorted(grouped, key=lambda item: labels[item].casefold()):
        sizes = sorted(grouped[key], key=lambda row: _size_sort_key(row.size))
        by_color.append(
            FamilyColorGroup(
                color=labels[key],
                sizes=[
                    FamilyVariant(
                        barcode=row.barcode,
                        variant_code=row.variant_code,
                        size=row.size,
                        stock_amount=row.stock_amount,
                    )
                    for row in sizes
                ],
            )
        )
    return FamilyPanel(product_name=product.name, by_color=by_color)


def build_product_display(
    product: Product,
    variant: Variant,
    siblings: list[Variant],
    *,
    stock_amount: int | None = None,
) -> ProductDisplay:
    current_stock = variant.stock_amount if stock_amount is None else stock_amount
    color_key = _norm_color(variant.color)
    colors = sorted(
        {
            sibling.color.strip()
            for sibling in siblings
            if sibling.color.strip() and sibling.color.strip() != "-"
        },
        key=str.casefold,
    )
    sizes_for_color = sorted(
        (
            SizeAvailability(size=sibling.size, stock=sibling.stock_amount)
            for sibling in siblings
            if _norm_color(sibling.color) == color_key
        ),
        key=lambda row: _size_sort_key(row.size),
    )
    list_price, sale_price, discount_percent = prices_for_product(product)
    return ProductDisplay(
        barcode=variant.barcode,
        variant_code=variant.variant_code,
        product_name=product.name,
        brand=product.brand,
        color=variant.color,
        size=variant.size,
        stock_amount=current_stock,
        list_price=list_price,
        sale_price=sale_price,
        discount_percent=discount_percent,
        tax_rate=product.tax_rate,
        color_count=len(colors),
        variant_count=len(siblings),
        colors=colors,
        sizes_for_color=sizes_for_color,
        family=build_family_panel(product, siblings),
    )


async def load_variant_by_barcode(
    db: AsyncSession,
    barcode: str,
    *,
    for_update: bool = False,
) -> tuple[Variant, Product] | None:
    stmt = (
        select(Variant)
        .options(selectinload(Variant.product))
        .where(Variant.barcode == barcode)
    )
    if for_update:
        stmt = stmt.with_for_update()
    variant = (await db.execute(stmt)).scalar_one_or_none()
    if variant is None or variant.product is None:
        return None
    return variant, variant.product


async def load_siblings(
    db: AsyncSession,
    product_id: int,
    *,
    for_update: bool = False,
) -> list[Variant]:
    stmt = (
        select(Variant)
        .where(Variant.product_id == product_id)
        .order_by(Variant.id)
    )
    if for_update:
        stmt = stmt.with_for_update()
    result = await db.execute(stmt)
    return list(result.scalars().all())
