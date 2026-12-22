"""Ticimax catalog sync: insert/update active cards; archive passive ones.

The 60s stock pull must not create new POS products. This service is the only
path that adds newly published Ticimax cards, and it always supports dry-run.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory
from app.models import Product, Variant
from app.providers.dto import ProductCardDTO, VariationDTO, normalize_barcode
from app.providers.runtime import get_ecommerce_provider
from app.providers.ticimax import TicimaxProvider
from app.services.ecommerce_outbox import pending_ecommerce_barcodes
from app.services.ticimax_pull import (
    _apply_variant_prices,
    _product_stock_code,
    _pull_lock,
    _refresh_product,
    _resolved_color,
    _unique_variant_code,
)

logger = logging.getLogger(__name__)
_MONEY = Decimal("0.01")


def _is_old_barcode(barcode: str) -> bool:
    return normalize_barcode(barcode).upper().startswith("OLD-")


@dataclass
class CatalogSyncItem:
    action: str
    stock_code: str = ""
    name: str = ""
    card_id: int | None = None
    barcode: str = ""
    size: str = ""
    color: str = ""
    stock: int | None = None
    reason: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "action": self.action,
            "stock_code": self.stock_code,
            "name": self.name,
            "card_id": self.card_id,
            "barcode": self.barcode,
            "size": self.size,
            "color": self.color,
            "stock": self.stock,
            "reason": self.reason,
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass
class CatalogSyncReport:
    dry_run: bool
    remote_cards: int = 0
    remote_skus: int = 0
    new_cards: list[CatalogSyncItem] = field(default_factory=list)
    new_variants: list[CatalogSyncItem] = field(default_factory=list)
    updates: list[CatalogSyncItem] = field(default_factory=list)
    archives: list[CatalogSyncItem] = field(default_factory=list)
    skipped_inactive: list[CatalogSyncItem] = field(default_factory=list)
    skipped_old_prefix: list[CatalogSyncItem] = field(default_factory=list)
    skipped_no_barcode: int = 0
    duplicate_ticimax_barcode: list[CatalogSyncItem] = field(default_factory=list)
    skipped_pending_outbox: list[CatalogSyncItem] = field(default_factory=list)
    applied: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "applied": self.applied,
            "remote_cards": self.remote_cards,
            "remote_skus": self.remote_skus,
            "counts": {
                "new_cards": len(self.new_cards),
                "new_variants": len(self.new_variants),
                "updates": len(self.updates),
                "archives": len(self.archives),
                "skipped_inactive": len(self.skipped_inactive),
                "skipped_old_prefix": len(self.skipped_old_prefix),
                "skipped_no_barcode": self.skipped_no_barcode,
                "duplicate_ticimax_barcode": len(self.duplicate_ticimax_barcode),
                "skipped_pending_outbox": len(self.skipped_pending_outbox),
            },
            "new_cards": [row.as_dict() for row in self.new_cards],
            "new_variants": [row.as_dict() for row in self.new_variants],
            "updates": [row.as_dict() for row in self.updates],
            "archives": [row.as_dict() for row in self.archives],
            "skipped_inactive": [row.as_dict() for row in self.skipped_inactive],
            "skipped_old_prefix": [row.as_dict() for row in self.skipped_old_prefix],
            "duplicate_ticimax_barcode": [
                row.as_dict() for row in self.duplicate_ticimax_barcode
            ],
            "skipped_pending_outbox": [
                row.as_dict() for row in self.skipped_pending_outbox
            ],
        }


@dataclass
class RawCatalog:
    cards: dict[int, ProductCardDTO]
    variations: list[VariationDTO]
    skipped_no_barcode: int = 0


def _card_for(
    cards: dict[int, ProductCardDTO],
    variation: VariationDTO,
) -> ProductCardDTO | None:
    if variation.product_card_id is None:
        return None
    return cards.get(variation.product_card_id)


def _eligible_variation(
    variation: VariationDTO,
    card: ProductCardDTO | None,
) -> tuple[bool, str]:
    barcode = normalize_barcode(variation.barcode)
    if not barcode:
        return False, "no_barcode"
    if _is_old_barcode(barcode):
        return False, "old_prefix"
    if card is not None and not card.active:
        return False, "inactive_card"
    if not variation.active:
        return False, "inactive_variation"
    return True, ""


def plan_catalog_sync(
    *,
    cards: dict[int, ProductCardDTO],
    variations: list[VariationDTO],
    products: list[Any],
    variants: list[Any],
    pending_barcodes: set[str],
    skipped_no_barcode: int = 0,
    dry_run: bool = True,
) -> CatalogSyncReport:
    """Pure planner: no DB writes. Used by dry-run, apply, and unit tests."""
    report = CatalogSyncReport(
        dry_run=dry_run,
        remote_cards=len(cards),
        remote_skus=len(variations),
        skipped_no_barcode=skipped_no_barcode,
    )

    products_by_id = {int(p.id): p for p in products}
    by_card_id = {
        int(p.ticimax_product_card_id): p
        for p in products
        if getattr(p, "ticimax_product_card_id", None) is not None
    }
    by_stock_code = {str(p.stock_code): p for p in products}
    variants_by_barcode = {
        normalize_barcode(v.barcode): v
        for v in variants
        if normalize_barcode(getattr(v, "barcode", ""))
    }
    variants_by_product: dict[int, list[Any]] = defaultdict(list)
    for variant in variants:
        variants_by_product[int(variant.product_id)].append(variant)

    eligible_by_barcode: dict[str, list[VariationDTO]] = defaultdict(list)
    for variation in variations:
        barcode = normalize_barcode(variation.barcode)
        card = _card_for(cards, variation)
        ok, reason = _eligible_variation(variation, card)
        item = CatalogSyncItem(
            action="skip",
            stock_code=(card.sku if card else variation.sku) or "",
            name=(card.name if card else variation.product_name) or "",
            card_id=variation.product_card_id,
            barcode=barcode,
            size=variation.size or "",
            color=variation.color or "",
            stock=max(0, int(variation.stock or 0)),
            reason=reason,
        )
        if reason == "old_prefix":
            report.skipped_old_prefix.append(item)
            continue
        if reason in {"inactive_card", "inactive_variation"}:
            report.skipped_inactive.append(item)
            continue
        if not ok:
            continue
        eligible_by_barcode[barcode].append(variation)

    blocked_barcodes: set[str] = set()
    winners: dict[str, VariationDTO] = {}
    for barcode, rows in eligible_by_barcode.items():
        card_ids = {
            row.product_card_id
            for row in rows
            if row.product_card_id is not None
        }
        if len(card_ids) > 1:
            blocked_barcodes.add(barcode)
            report.duplicate_ticimax_barcode.append(
                CatalogSyncItem(
                    action="duplicate_ticimax_barcode",
                    barcode=barcode,
                    reason="same barcode on more than one active Ticimax card",
                    detail={
                        "cards": [
                            {
                                "card_id": row.product_card_id,
                                "variation_id": row.external_id,
                                "sku": (_card_for(cards, row).sku if _card_for(cards, row) else row.sku),
                                "name": (
                                    _card_for(cards, row).name
                                    if _card_for(cards, row)
                                    else row.product_name
                                ),
                                "stock": row.stock,
                            }
                            for row in rows
                        ]
                    },
                )
            )
            continue
        winners[barcode] = max(rows, key=lambda row: row.external_id or 0)

    new_card_ids: set[int] = set()
    planned_new_stock_codes: set[str] = set()

    for barcode, variation in winners.items():
        card = _card_for(cards, variation)
        stock_code = _product_stock_code(card, variation)
        local_variant = variants_by_barcode.get(barcode)
        local_product = None
        if card is not None:
            local_product = by_card_id.get(card.external_id)
        if local_product is None:
            local_product = by_stock_code.get(stock_code)
        if local_variant is not None:
            owner = products_by_id.get(int(local_variant.product_id))
            owner_card = getattr(owner, "ticimax_product_card_id", None) if owner else None
            if owner is not None and not bool(getattr(owner, "is_active", True)):
                report.new_variants.append(
                    CatalogSyncItem(
                        action="new_variant",
                        stock_code=stock_code,
                        name=(card.name if card else variation.product_name) or "",
                        card_id=card.external_id if card else variation.product_card_id,
                        barcode=barcode,
                        size=variation.size or "",
                        color=_resolved_color(variation, card, owner),
                        stock=max(0, int(variation.stock or 0)),
                        reason="rehome barcode from archived local product",
                        detail={
                            "from_stock_code": owner.stock_code,
                            "from_card_id": owner_card,
                        },
                    )
                )
                if (
                    card is not None
                    and card.external_id not in by_card_id
                    and stock_code not in by_stock_code
                    and card.external_id not in new_card_ids
                ):
                    new_card_ids.add(card.external_id)
                    report.new_cards.append(
                        CatalogSyncItem(
                            action="new_card",
                            stock_code=stock_code,
                            name=card.name,
                            card_id=card.external_id,
                            reason="active Ticimax card missing locally",
                            detail={"image_url": card.image_url},
                        )
                    )
                continue
            if (
                owner is not None
                and card is not None
                and owner_card is not None
                and int(owner_card) != int(card.external_id)
                and bool(getattr(owner, "is_active", True))
            ):
                blocked_barcodes.add(barcode)
                report.duplicate_ticimax_barcode.append(
                    CatalogSyncItem(
                        action="duplicate_ticimax_barcode",
                        stock_code=stock_code,
                        name=(card.name if card else variation.product_name) or "",
                        card_id=card.external_id if card else None,
                        barcode=barcode,
                        reason="barcode already belongs to another active local product",
                        detail={
                            "local_stock_code": owner.stock_code,
                            "local_card_id": owner_card,
                            "local_active": owner.is_active,
                        },
                    )
                )
                continue
            changes: list[str] = []
            if owner is not None:
                if card is not None and card.name and owner.name != card.name:
                    changes.append("name")
                if card is not None and card.image_url and owner.image_url != card.image_url:
                    changes.append("image_url")
                if card is not None and not owner.is_active:
                    changes.append("reactivate")
                if card is not None and owner.ticimax_product_card_id != card.external_id:
                    changes.append("card_id")
            if variation.size and getattr(local_variant, "size", None) != variation.size:
                changes.append("size")
            resolved_color = _resolved_color(variation, card, owner)
            if resolved_color and getattr(local_variant, "color", None) != resolved_color:
                changes.append("color")
            remote_list = variation.list_price.quantize(_MONEY)
            local_list = getattr(local_variant, "list_price", None)
            if local_list is None or Decimal(local_list).quantize(_MONEY) != remote_list:
                changes.append("list_price")
            remote_sale = (
                variation.sale_price.quantize(_MONEY)
                if variation.sale_price is not None
                else None
            )
            local_sale = getattr(local_variant, "sale_price", None)
            local_sale_q = (
                Decimal(local_sale).quantize(_MONEY) if local_sale is not None else None
            )
            if local_sale_q != remote_sale:
                changes.append("sale_price")
            if changes:
                report.updates.append(
                    CatalogSyncItem(
                        action="update",
                        stock_code=stock_code,
                        name=(card.name if card else variation.product_name) or "",
                        card_id=card.external_id if card else None,
                        barcode=barcode,
                        size=variation.size or "",
                        color=resolved_color,
                        stock=max(0, int(variation.stock or 0)),
                        reason=",".join(changes),
                    )
                )
            continue

        if local_product is None:
            if card is not None and card.external_id not in new_card_ids:
                new_card_ids.add(card.external_id)
                planned_new_stock_codes.add(stock_code)
                report.new_cards.append(
                    CatalogSyncItem(
                        action="new_card",
                        stock_code=stock_code,
                        name=card.name,
                        card_id=card.external_id,
                        reason="active Ticimax card missing locally",
                        detail={"image_url": card.image_url},
                    )
                )
            report.new_variants.append(
                CatalogSyncItem(
                    action="new_variant",
                    stock_code=stock_code,
                    name=(card.name if card else variation.product_name) or "",
                    card_id=card.external_id if card else variation.product_card_id,
                    barcode=barcode,
                    size=variation.size or "",
                    color=_resolved_color(variation, card, local_product),
                    stock=max(0, int(variation.stock or 0)),
                    reason="active barcode missing locally",
                    detail={
                        "list_price": str(variation.list_price),
                        "sale_price": (
                            str(variation.sale_price)
                            if variation.sale_price is not None
                            else None
                        ),
                        "image_url": card.image_url if card else None,
                    },
                )
            )
            continue

        report.new_variants.append(
            CatalogSyncItem(
                action="new_variant",
                stock_code=local_product.stock_code,
                name=local_product.name,
                card_id=getattr(local_product, "ticimax_product_card_id", None),
                barcode=barcode,
                size=variation.size or "",
                color=_resolved_color(variation, card, local_product),
                stock=max(0, int(variation.stock or 0)),
                reason="active barcode missing on existing card",
            )
        )

    for product in products:
        card_id = getattr(product, "ticimax_product_card_id", None)
        if card_id is None or not bool(getattr(product, "is_active", True)):
            continue
        card = cards.get(int(card_id))
        if card is None or card.active:
            continue
        product_barcodes = [
            normalize_barcode(v.barcode)
            for v in variants_by_product.get(int(product.id), [])
        ]
        pending_hit = [code for code in product_barcodes if code in pending_barcodes]
        if pending_hit:
            report.skipped_pending_outbox.append(
                CatalogSyncItem(
                    action="skip_archive",
                    stock_code=product.stock_code,
                    name=product.name,
                    card_id=int(card_id),
                    reason="pending ecommerce outbox",
                    detail={"barcodes": pending_hit},
                )
            )
            continue
        report.archives.append(
            CatalogSyncItem(
                action="archive",
                stock_code=product.stock_code,
                name=product.name,
                card_id=int(card_id),
                reason="Ticimax Aktif=false",
            )
        )

    return report


async def fetch_raw_ticimax_catalog() -> RawCatalog:
    provider = get_ecommerce_provider()
    started_here = False
    if provider is None:
        from app.config import get_settings

        provider = TicimaxProvider(get_settings())
        await provider.start()
        started_here = True
    try:
        if not isinstance(provider, TicimaxProvider):
            raise RuntimeError("TicimaxProvider required for catalog sync")
        cards = await provider.list_product_cards(page_size=100)
        variations, skipped_n, _samples = await provider.list_variations_detailed(
            page_size=100
        )
        return RawCatalog(
            cards={card.external_id: card for card in cards},
            variations=variations,
            skipped_no_barcode=skipped_n,
        )
    finally:
        if started_here:
            await provider.aclose()


async def _load_local(db: AsyncSession) -> tuple[list[Product], list[Variant], set[str]]:
    products = list((await db.execute(select(Product))).scalars())
    variants = list((await db.execute(select(Variant))).scalars())
    pending = await pending_ecommerce_barcodes(db)
    return products, variants, pending


async def apply_catalog_sync_plan(
    db: AsyncSession,
    *,
    cards: dict[int, ProductCardDTO],
    variations: list[VariationDTO],
    report: CatalogSyncReport,
) -> None:
    """Persist a previously computed plan. Caller owns the transaction."""
    products = list((await db.execute(select(Product).with_for_update())).scalars())
    variants = list((await db.execute(select(Variant).with_for_update())).scalars())
    by_card_id = {
        p.ticimax_product_card_id: p
        for p in products
        if p.ticimax_product_card_id is not None
    }
    by_stock_code = {p.stock_code: p for p in products}
    by_product_id = {p.id: p for p in products}
    by_barcode = {normalize_barcode(v.barcode): v for v in variants}
    used_variant_codes = {v.variant_code for v in variants if v.variant_code}

    blocked = {row.barcode for row in report.duplicate_ticimax_barcode if row.barcode}
    winners: dict[str, VariationDTO] = {}
    eligible_by_barcode: dict[str, list[VariationDTO]] = defaultdict(list)
    for variation in variations:
        barcode = normalize_barcode(variation.barcode)
        card = _card_for(cards, variation)
        ok, _reason = _eligible_variation(variation, card)
        if ok:
            eligible_by_barcode[barcode].append(variation)
    for barcode, rows in eligible_by_barcode.items():
        card_ids = {
            row.product_card_id
            for row in rows
            if row.product_card_id is not None
        }
        if barcode in blocked or len(card_ids) > 1:
            continue
        winners[barcode] = max(rows, key=lambda row: row.external_id or 0)

    for item in report.new_cards:
        if item.card_id is None:
            continue
        card = cards.get(item.card_id)
        if card is None:
            continue
        if card.external_id in by_card_id or card.sku in by_stock_code:
            continue
        product = Product(
            stock_code=item.stock_code or card.sku,
            name=card.name or item.stock_code,
            brand=card.brand or "-",
            main_category=card.main_category or "-",
            tax_rate=card.tax_rate or 0,
            base_price=Decimal("0.00"),
            discount_percent=None,
            tax_included=True,
            image_url=card.image_url,
            ticimax_product_card_id=card.external_id,
            is_active=True,
        )
        db.add(product)
        await db.flush()
        by_card_id[card.external_id] = product
        by_stock_code[product.stock_code] = product
        by_product_id[product.id] = product

    for barcode, variation in winners.items():
        card = _card_for(cards, variation)
        stock_code = _product_stock_code(card, variation)
        product = None
        if card is not None:
            product = by_card_id.get(card.external_id)
        if product is None:
            product = by_stock_code.get(stock_code)
        variant = by_barcode.get(barcode)
        remote = max(0, int(variation.stock or 0))

        if variant is not None:
            owner = by_product_id.get(variant.product_id)
            if (
                owner is not None
                and not owner.is_active
                and product is not None
                and product.id != owner.id
            ):
                variant.product_id = product.id
                by_product_id[product.id] = product

        if variant is None:
            if product is None:
                continue
            variant_code = _unique_variant_code(
                product.stock_code,
                variation,
                barcode=barcode,
                used_codes=used_variant_codes,
            )
            used_variant_codes.add(variant_code)
            variant = Variant(
                product_id=product.id,
                variant_code=variant_code,
                barcode=barcode,
                size=variation.size or "-",
                color=_resolved_color(variation, card, product),
                stock_amount=remote,
                ticimax_stock_amount=remote,
                ticimax_variation_id=variation.external_id,
                list_price=variation.list_price.quantize(_MONEY),
                sale_price=(
                    variation.sale_price.quantize(_MONEY)
                    if variation.sale_price is not None
                    else None
                ),
            )
            db.add(variant)
            by_barcode[barcode] = variant
            _refresh_product(product, card, variation, by_stock_code=by_stock_code)
            continue

        product = by_product_id.get(variant.product_id) or product
        if product is None:
            continue
        if card is not None:
            product.is_active = True
        _refresh_product(product, card, variation, by_stock_code=by_stock_code)
        if variation.external_id is not None:
            variant.ticimax_variation_id = variation.external_id
        if variation.size:
            variant.size = variation.size
        variant.color = _resolved_color(variation, card, product)
        _apply_variant_prices(variant, variation)

    archive_ids = {item.card_id for item in report.archives if item.card_id is not None}
    for product in products:
        if product.ticimax_product_card_id in archive_ids and product.is_active:
            product.is_active = False
            logger.info(
                "Catalog sync archived POS product id=%s stock_code=%s card_id=%s",
                product.id,
                product.stock_code,
                product.ticimax_product_card_id,
            )


async def sync_ticimax_catalog(*, dry_run: bool = True) -> CatalogSyncReport:
    async with _pull_lock:
        raw = await fetch_raw_ticimax_catalog()
        async with async_session_factory() as db:
            async with db.begin():
                products, variants, pending = await _load_local(db)
                report = plan_catalog_sync(
                    cards=raw.cards,
                    variations=raw.variations,
                    products=products,
                    variants=variants,
                    pending_barcodes=pending,
                    skipped_no_barcode=raw.skipped_no_barcode,
                    dry_run=dry_run,
                )
                if dry_run:
                    return report
                await apply_catalog_sync_plan(
                    db,
                    cards=raw.cards,
                    variations=raw.variations,
                    report=report,
                )
                report.applied = True
                report.dry_run = False
                return report
