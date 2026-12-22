import re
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


def normalize_variant_color(value: str | None) -> str:
    """Store/display color; treat placeholders as empty."""
    text = " ".join(str(value or "").split()).strip()
    if not text or text.casefold() in {"-", "null", "none", "n/a", "yok"}:
        return ""
    return text


# Common Turkish / catalog color tokens (casefolded, ASCII-folded variants matched separately).
_COLOR_TOKENS: tuple[str, ...] = (
    "siyah",
    "beyaz",
    "kahverengi",
    "kahve",
    "lacivert",
    "gri",
    "kirmizi",
    "kırmızı",
    "mavi",
    "yesil",
    "yeşil",
    "bordo",
    "bej",
    "taba",
    "kum",
    "rugan",
    "nubuk",
    "vizon",
    "hardal",
    "haki",
    "pembe",
    "mor",
    "turuncu",
    "sari",
    "sarı",
    "krem",
    "füme",
    "fume",
    "antrasit",
    "camel",
    "cognac",
    "navy",
    "black",
    "brown",
    "white",
    "grey",
    "gray",
)


def _fold_tr(text: str) -> str:
    table = str.maketrans(
        {
            "ı": "i",
            "İ": "i",
            "I": "i",
            "ş": "s",
            "Ş": "s",
            "ğ": "g",
            "Ğ": "g",
            "ü": "u",
            "Ü": "u",
            "ö": "o",
            "Ö": "o",
            "ç": "c",
            "Ç": "c",
        }
    )
    return text.translate(table).casefold()


def _looks_like_size_token(token: str) -> bool:
    t = token.strip().replace(",", ".")
    if not t:
        return True
    try:
        number = float(t)
    except ValueError:
        return t.casefold() in {"beden", "numara", "size", "eu", "uk", "us"}
    return 30 <= number <= 50


def infer_color_from_stock_code(stock_code: str | None) -> str:
    """Parse color from suffixes like CRL1005-SIYAH or CRL1002-KOYU-KAHVE.

    Takes everything after the first hyphen (``split("-", 1)[1]``), joins
    multi-word color tokens with spaces, and strips trailing size tokens
    (e.g. ``...-39``).
    """
    code = " ".join(str(stock_code or "").split()).strip()
    if not code:
        return ""
    normalized = code.replace("_", "-")
    if "-" not in normalized:
        return ""
    # Model prefix | color(+size) — keep full multi-word colors (KOYU-KAHVE).
    rest = normalized.split("-", 1)[1]
    parts = [p for p in rest.split("-") if p]
    while parts and _looks_like_size_token(parts[-1]):
        parts.pop()
    if not parts:
        return ""
    return normalize_variant_color(" ".join(parts))


def infer_color_from_name(name: str | None) -> str:
    """Pick a known color word from a product/card title."""
    text = " ".join(str(name or "").split()).strip()
    if not text:
        return ""
    folded = _fold_tr(text)
    # Prefer longer tokens first (kahverengi before kahve).
    for token in sorted(_COLOR_TOKENS, key=len, reverse=True):
        needle = _fold_tr(token)
        if needle and needle in folded:
            # Return original-cased span when possible
            pattern = re.compile(re.escape(token), re.IGNORECASE)
            m = pattern.search(text)
            if m:
                return normalize_variant_color(m.group(0))
            return normalize_variant_color(token)
    return ""


def resolve_variant_color(
    *,
    variation_color: str | None,
    stock_code: str | None = None,
    product_name: str | None = None,
) -> str:
    """Prefer SOAP Renk; else stock_code suffix; else product/card name."""
    direct = normalize_variant_color(variation_color)
    if direct:
        return direct
    from_code = infer_color_from_stock_code(stock_code)
    if from_code:
        return from_code
    return infer_color_from_name(product_name)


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


def variant_list_price(variant: Variant, fallback: Decimal) -> Decimal:
    """Prefer DB variant.list_price (already gross from Ticimax pull)."""
    if variant.list_price is not None and Decimal(variant.list_price) > 0:
        return _money(Decimal(variant.list_price))
    return _money(fallback)


def variant_sale_price(variant: Variant) -> Decimal | None:
    if variant.sale_price is None:
        return None
    amount = _money(Decimal(variant.sale_price))
    return amount if amount > 0 else None


def dominant_list_price(variants: list[Variant], product: Product) -> Decimal:
    """Highest positive variant list_price; else product-level list price."""
    product_list, _sale, _pct = prices_for_product(product)
    best = Decimal("0.00")
    for row in variants:
        amount = variant_list_price(row, Decimal("0.00"))
        if amount > best:
            best = amount
    return best if best > 0 else product_list


def apply_cashier_discount(
    list_price: Decimal,
    sale_price: Decimal,
    *,
    base: str = "sale",
    kind: str = "amount",
    value: Decimal | int | float | str | None = 0,
) -> Decimal:
    """Apply a manual till discount on tag price or catalog sale price."""
    catalog = _money(Decimal(str(list_price if base == "list" else sale_price)))
    amount = _money(Decimal(str(value or 0)))
    if amount < 0:
        raise ValueError("Kasa indirimi negatif olamaz")
    if kind == "percent":
        if amount > _HUNDRED:
            raise ValueError("Yüzde indirim 100’ü geçemez")
        return _money(catalog * (_HUNDRED - amount) / _HUNDRED)
    if amount > catalog:
        raise ValueError("Kasa indirimi seçilen fiyatı aşamaz")
    return _money(catalog - amount)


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
        product_id=product.id,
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
    code = (barcode or "").strip()
    if not code:
        return None
    stmt = (
        select(Variant)
        .options(selectinload(Variant.product))
        .where(Variant.barcode == code)
    )
    if for_update:
        stmt = stmt.with_for_update()
    variant = (await db.execute(stmt)).scalar_one_or_none()
    if variant is None or variant.product is None:
        return None
    if not variant.product.is_active:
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
