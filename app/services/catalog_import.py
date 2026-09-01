from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Product, Variant
from app.services.barcode_overrides import BARCODE_OVERRIDES

logger = logging.getLogger(__name__)

_SIZE_KEYS = ("beden", "numara", "size")
_COLOR_KEYS = ("renk", "color", "colour")


@dataclass
class CatalogImportStats:
    products_created: int = 0
    products_updated: int = 0
    variants_created: int = 0
    variants_updated: int = 0
    barcode_collisions: list[str] = field(default_factory=list)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    return str(value).strip()


def _as_int(value: Any, default: int = 0) -> int:
    text = _as_text(value)
    if not text:
        return default
    try:
        return int(Decimal(text.replace(",", ".")))
    except (InvalidOperation, ValueError):
        return default


def _as_money(value: Any) -> Decimal:
    text = _as_text(value) or "0"
    try:
        return Decimal(text.replace(",", ".")).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def _cell(row: tuple[Any, ...], index: dict[str, int], name: str) -> Any:
    position = index.get(name)
    if position is None or position >= len(row):
        return None
    return row[position]


def _size_and_color(row: tuple[Any, ...], index: dict[str, int]) -> tuple[str, str]:
    size = ""
    color = ""
    leftovers: list[str] = []
    for slot in range(1, 6):
        name = _as_text(_cell(row, index, f"variantName{slot}")).lower()
        value = _as_text(_cell(row, index, f"variantValue{slot}"))
        if not value:
            continue
        if any(key in name for key in _SIZE_KEYS):
            size = value
        elif any(key in name for key in _COLOR_KEYS):
            color = value
        else:
            leftovers.append(value)
    for value in leftovers:
        if not size and value.replace(".", "").replace(",", "").isdigit():
            size = value
        elif not color:
            color = value
    return size or "-", color or "-"


def _read_workbook(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        header = [_as_text(name) for name in next(rows)]
        index = {name: i for i, name in enumerate(header) if name}

        parents: list[dict[str, Any]] = []
        variants: list[dict[str, Any]] = []
        for row in rows:
            stock_code = _as_text(_cell(row, index, "stockCode"))
            if not stock_code:
                continue
            root = _as_text(_cell(row, index, "rootProductStockCode"))
            payload = {
                "stock_code": stock_code,
                "name": _as_text(_cell(row, index, "label")) or stock_code,
                "brand": _as_text(_cell(row, index, "brand")) or "-",
                "main_category": _as_text(_cell(row, index, "mainCategory")) or "-",
                "tax_rate": _as_int(_cell(row, index, "tax")),
                "base_price": _as_money(_cell(row, index, "price1")),
                "discount_percent": (
                    _as_money(_cell(row, index, "rebate"))
                    if _as_int(_cell(row, index, "rebateType")) == 1
                    else None
                ),
                "is_active": _as_text(_cell(row, index, "status")) not in {"0", "false", "False"},
                "barcode": _as_text(_cell(row, index, "barcode")),
                "stock_amount": max(0, _as_int(_cell(row, index, "stockAmount"))),
                "parent_code": root,
            }
            if root in {"", "0"}:
                parents.append(payload)
            else:
                size, color = _size_and_color(row, index)
                payload["size"] = size
                payload["color"] = color
                payload["parent_code"] = root
                variants.append(payload)
        return parents, variants
    finally:
        workbook.close()


def _apply_product(product: Product, row: dict[str, Any]) -> None:
    product.name = row["name"][:500]
    product.brand = row["brand"][:255]
    product.main_category = row["main_category"][:255]
    product.tax_rate = row["tax_rate"]
    product.base_price = row["base_price"]
    product.discount_percent = row.get("discount_percent")
    product.is_active = row["is_active"]


async def import_catalog(path: Path, db: AsyncSession) -> CatalogImportStats:
    parents, variants = _read_workbook(path)
    stats = CatalogImportStats()

    existing_products = {
        product.stock_code: product
        for product in (await db.execute(select(Product))).scalars()
    }
    existing_variants = {
        variant.variant_code: variant
        for variant in (await db.execute(select(Variant))).scalars()
    }
    barcode_owner = {
        variant.barcode: variant.variant_code for variant in existing_variants.values()
    }

    for row in parents:
        product = existing_products.get(row["stock_code"])
        if product is None:
            product = Product(stock_code=row["stock_code"][:50])
            _apply_product(product, row)
            db.add(product)
            existing_products[product.stock_code] = product
            stats.products_created += 1
        else:
            _apply_product(product, row)
            stats.products_updated += 1

    await db.flush()

    for row in variants:
        parent = existing_products.get(row["parent_code"])
        if parent is None:
            logger.warning(
                "Skipping variant %s: parent %s not found",
                row["stock_code"],
                row["parent_code"],
            )
            continue

        barcode = (
            BARCODE_OVERRIDES.get(row["stock_code"])
            or row["barcode"]
            or row["stock_code"]
        )
        owner = barcode_owner.get(barcode)
        if owner and owner != row["stock_code"]:
            mangled = f"{barcode}#{row['stock_code']}"[:50]
            stats.barcode_collisions.append(
                f"{row['stock_code']} barcode={barcode} kept_by={owner} stored_as={mangled}"
            )
            barcode = mangled

        variant = existing_variants.get(row["stock_code"])
        if variant is None:
            variant = Variant(
                product_id=parent.id,
                variant_code=row["stock_code"][:50],
                barcode=barcode[:50],
                size=row["size"][:50],
                color=row["color"][:100],
                stock_amount=row["stock_amount"],
            )
            db.add(variant)
            existing_variants[variant.variant_code] = variant
            barcode_owner[barcode] = variant.variant_code
            stats.variants_created += 1
        else:
            if variant.barcode in barcode_owner:
                barcode_owner.pop(variant.barcode, None)
            variant.product_id = parent.id
            variant.barcode = barcode[:50]
            variant.size = row["size"][:50]
            variant.color = row["color"][:100]
            variant.stock_amount = row["stock_amount"]
            barcode_owner[variant.barcode] = variant.variant_code
            stats.variants_updated += 1

    return stats
