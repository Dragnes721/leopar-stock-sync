"""Ticimax catalog/stock pull: UPSERT + first-seen baseline + pending-outbox skip."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import async_session_factory
from app.models import Product, Variant
from app.providers.dto import ProductCardDTO, VariationDTO, normalize_barcode
from app.providers.runtime import get_ecommerce_provider
from app.providers.ticimax import TicimaxProvider
from app.services.ecommerce_outbox import pending_ecommerce_barcodes
from app.services.pos_display import resolve_variant_color
from app.services.stock_echo import channel_pull_blocked
from app.services.trendyol_outbox import enqueue_trendyol_push, process_due_trendyol_outbox

logger = logging.getLogger(__name__)

_pull_lock = asyncio.Lock()
_MONEY = Decimal("0.01")


@dataclass
class PullStats:
    remote_cards: int = 0
    remote_skus: int = 0
    baselined: int = 0
    applied: int = 0
    unchanged: int = 0
    missing_locally: int = 0
    upserted: int = 0
    products_created: int = 0
    linked_existing: int = 0
    products_split: int = 0
    skipped_pending_push: int = 0
    skipped_no_barcode: int = 0
    skipped_old_prefix: int = 0
    skipped_inactive_card: int = 0
    skipped_no_barcode_samples: list[str] = field(default_factory=list)


@dataclass
class CatalogBundle:
    cards: dict[int, ProductCardDTO] = field(default_factory=dict)
    variations: list[VariationDTO] = field(default_factory=list)
    skipped_no_barcode: int = 0
    skipped_no_barcode_samples: list[str] = field(default_factory=list)


def _variation_dedupe_key(row: VariationDTO) -> tuple:
    """Prefer active=True, then higher external_id."""
    return (1 if row.active else 0, row.external_id or 0)


def _dedupe_variations_by_barcode(variations: list[VariationDTO]) -> list[VariationDTO]:
    """
    Same barcode on multiple Ticimax cards (active/passive twins) must not
    both drive stock — keep one winner per barcode.
    """
    best: dict[str, VariationDTO] = {}
    losers: dict[str, list[VariationDTO]] = {}
    for row in variations:
        code = normalize_barcode(row.barcode)
        if not code:
            continue
        current = best.get(code)
        if current is None:
            best[code] = row
            continue
        if _variation_dedupe_key(row) > _variation_dedupe_key(current):
            losers.setdefault(code, []).append(current)
            best[code] = row
        else:
            losers.setdefault(code, []).append(row)

    for code, dropped in losers.items():
        winner = best[code]
        for row in dropped:
            logger.warning(
                "duplicate_ticimax_barcode barcode=%s kept_id=%s kept_active=%s "
                "kept_card=%s dropped_id=%s dropped_active=%s dropped_card=%s",
                code,
                winner.external_id,
                winner.active,
                winner.product_card_id,
                row.external_id,
                row.active,
                row.product_card_id,
            )
    return list(best.values())


async def fetch_ticimax_catalog() -> CatalogBundle:
    provider = get_ecommerce_provider()
    if provider is None:
        raise RuntimeError("Ticimax provider not ready")

    cards = await provider.list_product_cards(page_size=100)
    by_id = {card.external_id: card for card in cards}
    name_by_id = {card.external_id: card.name for card in cards}

    if not isinstance(provider, TicimaxProvider):
        raise RuntimeError("TicimaxProvider required for catalog pull")
    variations, skipped_n, skipped_samples = await provider.list_variations_detailed(
        page_size=100
    )
    variations = _dedupe_variations_by_barcode(variations)
    for row in variations:
        if not row.product_name and row.product_card_id is not None:
            row.product_name = name_by_id.get(row.product_card_id, "")
    return CatalogBundle(
        cards=by_id,
        variations=variations,
        skipped_no_barcode=skipped_n,
        skipped_no_barcode_samples=skipped_samples,
    )


def _stock_code_for(card: ProductCardDTO | None, variation: VariationDTO) -> str:
    """Size-level code (variant_code building). Prefer variation StokKodu."""
    if variation.sku:
        return variation.sku.strip()
    if card and card.sku:
        return card.sku.strip()
    if variation.product_card_id is not None:
        return f"TX-{variation.product_card_id}"
    return f"TXB-{variation.barcode}"


def _strip_trailing_size(code: str) -> str:
    """CRL1005-BEJ-39 → CRL1005-BEJ when last segment looks like a shoe size."""
    parts = [p for p in code.split("-") if p]
    if len(parts) < 3:
        return code
    tail = parts[-1].replace(",", ".")
    try:
        number = float(tail)
    except ValueError:
        return code
    if 30 <= number <= 50:
        return "-".join(parts[:-1])
    return code


def _product_stock_code(card: ProductCardDTO | None, variation: VariationDTO) -> str:
    """
    Product-level stock_code after color-split: prefer card TedarikciKodu
    (e.g. CRL1005-SIYAH), not size-level variation sku.
    """
    if card and card.sku:
        return _strip_trailing_size(card.sku.strip())
    return _strip_trailing_size(_stock_code_for(card, variation))


def _variant_code_for(stock_code: str, variation: VariationDTO) -> str:
    size = (variation.size or "").strip()
    color = normalize_variant_color(variation.color).replace(" ", "")
    parts = [stock_code]
    if color:
        parts.append(color[:24])
    if size and size != "-":
        parts.append(size)
    else:
        parts.append((variation.barcode or "x")[-6:])
    return "-".join(parts)


def _unique_variant_code(
    stock_code: str,
    variation: VariationDTO,
    *,
    barcode: str,
    used_codes: set[str],
) -> str:
    base = _variant_code_for(stock_code, variation)
    if base not in used_codes:
        return base
    with_tail = f"{base}-{barcode[-4:]}"
    if with_tail not in used_codes:
        return with_tail
    return f"{stock_code}-{barcode}"


def _apply_variant_prices(variant: Variant, variation: VariationDTO) -> None:
    variant.list_price = variation.list_price.quantize(_MONEY)
    variant.sale_price = (
        variation.sale_price.quantize(_MONEY) if variation.sale_price is not None else None
    )


def _link_product(
    product: Product,
    *,
    card_id: int | None,
    by_card_id: dict[int, Product],
) -> None:
    """Attach / remap POS product to Ticimax card (color-split safe)."""
    if card_id is None:
        return
    previous = product.ticimax_product_card_id
    if previous is None:
        product.ticimax_product_card_id = card_id
    elif previous != card_id:
        # Barcode moved to a new per-color card after split — follow the live card.
        if previous in by_card_id and by_card_id.get(previous) is product:
            by_card_id.pop(previous, None)
        product.ticimax_product_card_id = card_id
        logger.info(
            "Ticimax remapped product id=%s card_id %s→%s (color-split)",
            product.id,
            previous,
            card_id,
        )
    by_card_id[card_id] = product


def _resolved_color(
    variation: VariationDTO,
    card: ProductCardDTO | None,
    product: Product | None = None,
) -> str:
    """Keep POS color when Ticimax variation has no Renk (beden-only cards)."""
    return resolve_variant_color(
        variation_color=variation.color,
        stock_code=(
            (variation.sku or "").strip()
            or (card.sku if card else "")
            or (product.stock_code if product else "")
            or ""
        ),
        product_name=(card.name if card else None)
        or variation.product_name
        or (product.name if product else None),
    )


async def _get_or_create_product(
    db: AsyncSession,
    *,
    card: ProductCardDTO | None,
    variation: VariationDTO,
    by_card_id: dict[int, Product],
    by_stock_code: dict[str, Product],
    by_barcode: dict[str, Variant],
    by_product_id: dict[int, Product],
) -> tuple[Product, str]:
    """
    Return (product, origin) where origin is:
    - "reuse_card": already mapped by ticimax_product_card_id
    - "linked": reused via stock_code / sibling barcode
    - "created": new products row
    """
    card_id = variation.product_card_id

    if card_id is not None:
        existing = by_card_id.get(card_id)
        if existing is not None:
            _refresh_product(
                existing, card, variation, by_stock_code=by_stock_code
            )
            return existing, "reuse_card"

    stock_code = _product_stock_code(card, variation)
    existing = by_stock_code.get(stock_code)
    if existing is not None:
        _link_product(existing, card_id=card_id, by_card_id=by_card_id)
        _refresh_product(existing, card, variation, by_stock_code=by_stock_code)
        return existing, "linked"

    # Same Ticimax card already mapped → reuse (per-color card after split).
    if card_id is not None and card_id in by_card_id:
        product = by_card_id[card_id]
        _refresh_product(product, card, variation, by_stock_code=by_stock_code)
        by_stock_code[product.stock_code] = product
        return product, "reuse_card"

    # Sibling barcodes on the same Ticimax card already in POS → reuse that product
    # only when that product is already tied to this card (avoid gluing all colors).
    candidate_barcodes: list[str] = []
    if card is not None:
        candidate_barcodes.extend(normalize_barcode(b) for b in card.variant_barcodes)
    candidate_barcodes.append(normalize_barcode(variation.barcode))
    for code in candidate_barcodes:
        if not code:
            continue
        sibling = by_barcode.get(code)
        if sibling is None:
            continue
        product = by_product_id.get(sibling.product_id)
        if product is None:
            product = await db.get(Product, sibling.product_id)
            if product is not None:
                by_product_id[product.id] = product
                by_stock_code[product.stock_code] = product
        if product is not None and (
            product.ticimax_product_card_id is None
            or product.ticimax_product_card_id == card_id
        ):
            _link_product(product, card_id=card_id, by_card_id=by_card_id)
            if product.stock_code != stock_code:
                # Color-split: rename product stock_code to per-color card code.
                by_stock_code.pop(product.stock_code, None)
                product.stock_code = stock_code
                by_stock_code[stock_code] = product
            _refresh_product(product, card, variation, by_stock_code=by_stock_code)
            logger.info(
                "Ticimax linked existing product id=%s stock_code=%s via barcode=%s "
                "card_id=%s",
                product.id,
                product.stock_code,
                code,
                card_id,
            )
            return product, "linked"

    product = Product(
        stock_code=stock_code,
        name=(card.name if card else variation.product_name) or stock_code,
        brand=(card.brand if card else "") or "-",
        main_category=(card.main_category if card else "") or "-",
        tax_rate=variation.tax_rate or (card.tax_rate if card else 0) or 0,
        base_price=variation.list_price.quantize(_MONEY),
        discount_percent=None,
        tax_included=True,
        image_url=card.image_url if card else None,
        ticimax_product_card_id=card_id,
        is_active=True if card is None else card.active,
    )
    if variation.sale_price is not None and variation.list_price > 0:
        pct = (
            (variation.list_price - variation.sale_price)
            * Decimal("100")
            / variation.list_price
        ).quantize(_MONEY)
        if pct > 0:
            product.discount_percent = pct
    db.add(product)
    await db.flush()
    by_stock_code[stock_code] = product
    by_product_id[product.id] = product
    if product.ticimax_product_card_id is not None:
        by_card_id[product.ticimax_product_card_id] = product
    return product, "created"


def _refresh_product(
    product: Product,
    card: ProductCardDTO | None,
    variation: VariationDTO,
    *,
    by_stock_code: dict[str, Product] | None = None,
) -> None:
    if card is not None:
        if card.name:
            product.name = card.name
        if card.brand:
            product.brand = card.brand
        if card.main_category:
            product.main_category = card.main_category
        if card.image_url:
            product.image_url = card.image_url
        product.is_active = card.active
        if product.ticimax_product_card_id is None:
            product.ticimax_product_card_id = card.external_id
        desired = _product_stock_code(card, variation)
        if desired and product.stock_code != desired:
            if by_stock_code is not None:
                by_stock_code.pop(product.stock_code, None)
                by_stock_code[desired] = product
            product.stock_code = desired
    product.base_price = variation.list_price.quantize(_MONEY)
    product.tax_rate = variation.tax_rate or product.tax_rate
    product.tax_included = True
    if variation.sale_price is not None and variation.list_price > 0:
        pct = (
            (variation.list_price - variation.sale_price)
            * Decimal("100")
            / variation.list_price
        ).quantize(_MONEY)
        product.discount_percent = pct if pct > 0 else None
    elif variation.sale_price is None:
        product.discount_percent = None


async def apply_ticimax_catalog(
    db: AsyncSession,
    bundle: CatalogBundle,
) -> PullStats:
    stats = PullStats(
        remote_cards=len(bundle.cards),
        remote_skus=len(bundle.variations),
        skipped_no_barcode=bundle.skipped_no_barcode,
        skipped_no_barcode_samples=list(bundle.skipped_no_barcode_samples[:10]),
    )
    pending = await pending_ecommerce_barcodes(db)
    settings = get_settings()
    now = datetime.now(UTC)

    # Enrich card sibling barcodes from this pull (SelectUrun may omit nested Varyasyonlar).
    for variation in bundle.variations:
        card_id = variation.product_card_id
        code = normalize_barcode(variation.barcode)
        if card_id is None or not code:
            continue
        card = bundle.cards.get(card_id)
        if card is None:
            continue
        if code not in card.variant_barcodes:
            card.variant_barcodes.append(code)

    products = list((await db.execute(select(Product).with_for_update())).scalars())
    by_card_id = {
        p.ticimax_product_card_id: p
        for p in products
        if p.ticimax_product_card_id is not None
    }
    by_stock_code = {p.stock_code: p for p in products}
    by_product_id = {p.id: p for p in products}

    variants = list((await db.execute(select(Variant).with_for_update())).scalars())
    by_barcode = {normalize_barcode(v.barcode): v for v in variants}
    used_variant_codes = {v.variant_code for v in variants if v.variant_code}

    for variation in bundle.variations:
        barcode = normalize_barcode(variation.barcode)
        if not barcode:
            stats.skipped_no_barcode += 1
            if len(stats.skipped_no_barcode_samples) < 10:
                label = (
                    f"{(variation.product_name or '?').strip()} / "
                    f"{(variation.sku or '?').strip()}"
                )
                stats.skipped_no_barcode_samples.append(label)
            continue

        # Color-split passivation renames old barcodes to OLD-* — never UPSERT those.
        if barcode.upper().startswith("OLD-"):
            stats.skipped_old_prefix += 1
            continue

        card = (
            bundle.cards.get(variation.product_card_id)
            if variation.product_card_id is not None
            else None
        )
        # Passivated multi-color parents must not drive POS stock or remaps.
        if card is not None and not card.active:
            stats.skipped_inactive_card += 1
            continue

        remote = max(0, int(variation.stock))

        variant = by_barcode.get(barcode)
        if variant is None:
            product, origin = await _get_or_create_product(
                db,
                card=card,
                variation=variation,
                by_card_id=by_card_id,
                by_stock_code=by_stock_code,
                by_barcode=by_barcode,
                by_product_id=by_product_id,
            )
            if origin == "linked":
                stats.linked_existing += 1
            elif origin == "created":
                stats.products_created += 1
            stock_code = product.stock_code
            variant_code = _unique_variant_code(
                stock_code,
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
            stats.upserted += 1
            stats.baselined += 1
            _refresh_product(product, card, variation, by_stock_code=by_stock_code)
            continue

        product = by_product_id.get(variant.product_id)
        if product is None:
            product = await db.get(Product, variant.product_id)
            if product is not None:
                by_product_id[product.id] = product
                by_stock_code[product.stock_code] = product

        # After color-split: move variant onto the per-color product for this card.
        if (
            product is not None
            and variation.product_card_id is not None
            and product.ticimax_product_card_id is not None
            and product.ticimax_product_card_id != variation.product_card_id
        ):
            new_product, origin = await _get_or_create_product(
                db,
                card=card,
                variation=variation,
                by_card_id=by_card_id,
                by_stock_code=by_stock_code,
                by_barcode=by_barcode,
                by_product_id=by_product_id,
            )
            if new_product.id != product.id:
                variant.product_id = new_product.id
                stats.products_split += 1
                logger.info(
                    "Ticimax split variant barcode=%s product %s→%s card %s→%s",
                    barcode,
                    product.id,
                    new_product.id,
                    product.ticimax_product_card_id,
                    variation.product_card_id,
                )
            product = new_product
            if origin == "created":
                stats.products_created += 1
            elif origin == "linked":
                stats.linked_existing += 1
        elif product is not None:
            if variation.product_card_id is not None and (
                product.ticimax_product_card_id is None
                or product.ticimax_product_card_id != variation.product_card_id
            ):
                _link_product(
                    product,
                    card_id=variation.product_card_id,
                    by_card_id=by_card_id,
                )
                desired = _product_stock_code(card, variation)
                if desired and product.stock_code != desired:
                    by_stock_code.pop(product.stock_code, None)
                    product.stock_code = desired
                    by_stock_code[desired] = product
                stats.linked_existing += 1

        if product is not None:
            _refresh_product(product, card, variation, by_stock_code=by_stock_code)

        if variation.external_id is not None:
            variant.ticimax_variation_id = variation.external_id
        if variation.size:
            variant.size = variation.size
        # Prefer SOAP Renk; if missing (beden-only split cards), keep color via
        # stock_code suffix / card name so /etiket and /stok stay usable.
        variant.color = _resolved_color(variation, card, product)
        # Price sync every pull (etiket reads DB; no live SOAP).
        _apply_variant_prices(variant, variation)

        if channel_pull_blocked(
            pending_push=barcode in pending,
            pushed_at=getattr(variant, "ticimax_pushed_at", None),
            cooldown_seconds=settings.ticimax_pull_cooldown_seconds,
            now=now,
        ):
            stats.skipped_pending_push += 1
            continue

        if variant.ticimax_stock_amount is None:
            variant.stock_amount = remote
            variant.ticimax_stock_amount = remote
            stats.baselined += 1
            continue

        delta = remote - variant.ticimax_stock_amount
        if delta == 0:
            stats.unchanged += 1
            continue

        previous = variant.stock_amount
        variant.stock_amount = max(0, variant.stock_amount + delta)
        variant.ticimax_stock_amount = remote
        stats.applied += 1
        await enqueue_trendyol_push(db, variant.variant_code)
        logger.info(
            "Ticimax inbound delta barcode=%s delta=%s local %s→%s ticimax=%s",
            barcode,
            delta,
            previous,
            variant.stock_amount,
            remote,
        )

    # Passivated Ticimax cards → mark matching POS products inactive.
    for product in list(by_product_id.values()):
        card_id = product.ticimax_product_card_id
        if card_id is None:
            continue
        card = bundle.cards.get(card_id)
        if card is not None and not card.active and product.is_active:
            product.is_active = False
            logger.info(
                "Ticimax deactivated POS product id=%s stock_code=%s card_id=%s",
                product.id,
                product.stock_code,
                card_id,
            )

    return stats


async def pull_ticimax_stock() -> PullStats:
    async with _pull_lock:
        bundle = await fetch_ticimax_catalog()
        async with async_session_factory() as db:
            async with db.begin():
                stats = await apply_ticimax_catalog(db, bundle)
        if stats.applied:
            await process_due_trendyol_outbox()
        return stats
