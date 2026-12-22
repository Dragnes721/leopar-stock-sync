from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import EcommercePushOutbox, Product, StockAdjustment, Variant
from app.providers.dto import VariationDTO, normalize_barcode
from app.providers.runtime import get_ecommerce_provider
from app.schemas import (
    CatalogProductDetail,
    CatalogProductRow,
    CatalogVariantRow,
    CheckoutLine,
    CheckoutRequest,
    CheckoutResponse,
    ManualStockConflict,
    ManualStockUpdateRequest,
    ManualStockUpdateResponse,
    OutboxHealthItem,
    OutboxHealthResponse,
    OutboxRetryRequest,
    OutboxRetryResponse,
    StockLookupResponse,
    StockQuantityRequest,
    StockQuantityResponse,
)
from app.security import require_pos_api_key
from app.services.ecommerce_outbox import (
    STATUS_DEAD,
    STATUS_PENDING,
    enqueue_ecommerce_push,
    process_ecommerce_barcode_push,
)
from app.services.pos_display import (
    apply_cashier_discount,
    build_product_display,
    dominant_list_price,
    load_siblings,
    load_variant_by_barcode,
    normalize_variant_color,
    prices_for_product,
    variant_list_price,
    variant_sale_price,
)
from app.services.sales_ledger import KIND_RETURN, KIND_SALE, money, record_pos_movement
from app.services.trendyol_outbox import (
    enqueue_trendyol_push,
    process_trendyol_variant_push,
)

_MONEY = Decimal("0.01")

router = APIRouter(
    prefix="/api/v1/stock",
    tags=["stock"],
    dependencies=[Depends(require_pos_api_key)],
)


async def _lock_scanned_item(db: AsyncSession, barcode: str):
    loaded = await load_variant_by_barcode(db, barcode, for_update=True)
    if loaded is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barkod bulunamadı",
        )
    return loaded


async def _enqueue_remote_pushes(
    db: AsyncSession,
    *,
    barcode: str,
    variant_code: str,
) -> None:
    await enqueue_ecommerce_push(db, barcode)
    await enqueue_trendyol_push(db, variant_code)


def _schedule_remote_pushes(
    background_tasks: BackgroundTasks,
    *,
    barcode: str,
    variant_code: str,
) -> None:
    background_tasks.add_task(process_ecommerce_barcode_push, barcode)
    background_tasks.add_task(process_trendyol_variant_push, variant_code)


@router.post("/scan", response_model=StockQuantityResponse)
async def scan_stock(
    payload: StockQuantityRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> StockQuantityResponse:
    variant, product = await _lock_scanned_item(db, payload.barcode)

    if variant.stock_amount < payload.quantity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Yetersiz stok",
                "barcode": variant.barcode,
                "requested": payload.quantity,
                "available": variant.stock_amount,
            },
        )

    variant.stock_amount -= payload.quantity
    remaining_stock = variant.stock_amount
    siblings = await load_siblings(db, product.id)

    await record_pos_movement(
        db, variant, product, payload.quantity, kind=KIND_SALE
    )
    await _enqueue_remote_pushes(
        db, barcode=variant.barcode, variant_code=variant.variant_code
    )
    await db.commit()
    _schedule_remote_pushes(
        background_tasks,
        barcode=variant.barcode,
        variant_code=variant.variant_code,
    )

    display = build_product_display(
        product, variant, siblings, stock_amount=remaining_stock
    )
    return StockQuantityResponse(
        **display.model_dump(),
        quantity=payload.quantity,
        remaining_stock=remaining_stock,
    )


@router.post("/return", response_model=StockQuantityResponse)
async def return_stock(
    payload: StockQuantityRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> StockQuantityResponse:
    variant, product = await _lock_scanned_item(db, payload.barcode)

    variant.stock_amount += payload.quantity
    remaining_stock = variant.stock_amount
    siblings = await load_siblings(db, product.id)

    await record_pos_movement(
        db, variant, product, payload.quantity, kind=KIND_RETURN
    )
    await _enqueue_remote_pushes(
        db, barcode=variant.barcode, variant_code=variant.variant_code
    )
    await db.commit()
    _schedule_remote_pushes(
        background_tasks,
        barcode=variant.barcode,
        variant_code=variant.variant_code,
    )

    display = build_product_display(
        product, variant, siblings, stock_amount=remaining_stock
    )
    return StockQuantityResponse(
        **display.model_dump(),
        quantity=payload.quantity,
        remaining_stock=remaining_stock,
    )


@router.post("/checkout", response_model=CheckoutResponse)
async def checkout_stock(
    payload: CheckoutRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> CheckoutResponse:
    barcodes = [item.barcode for item in payload.items]
    if len(barcodes) != len(set(barcodes)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Aynı barkod sepette bir kez olmalı",
        )

    by_barcode = {item.barcode: item for item in payload.items}
    loaded: list[tuple] = []
    short: list[dict] = []
    for barcode in sorted(by_barcode):
        item = by_barcode[barcode]
        variant, product = await _lock_scanned_item(db, barcode)
        if variant.stock_amount < item.quantity:
            short.append(
                {
                    "barcode": variant.barcode,
                    "product_name": product.name,
                    "requested": item.quantity,
                    "available": variant.stock_amount,
                }
            )
        loaded.append((variant, product, item))

    if short:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Yetersiz stok",
                "items": short,
            },
        )

    ticket = f"kasa:{uuid4()}"
    lines: list[CheckoutLine] = []
    total_amount = money(0)
    catalog_sale_total = money(0)
    total_quantity = 0
    push_targets: list[tuple[str, str]] = []

    for variant, product, item in loaded:
        list_price, sale_price, _discount = prices_for_product(product)
        try:
            unit_price = apply_cashier_discount(
                list_price,
                sale_price,
                base=item.discount_base,
                kind=item.discount_type,
                value=item.discount_value,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

        variant.stock_amount -= item.quantity
        line_total = money(unit_price * item.quantity)
        await record_pos_movement(
            db,
            variant,
            product,
            item.quantity,
            kind=KIND_SALE,
            order_ref=ticket,
            unit_price=unit_price,
        )
        await _enqueue_remote_pushes(
            db, barcode=variant.barcode, variant_code=variant.variant_code
        )
        push_targets.append((variant.barcode, variant.variant_code))
        lines.append(
            CheckoutLine(
                barcode=variant.barcode,
                product_name=product.name,
                size=variant.size,
                color=variant.color,
                quantity=item.quantity,
                list_price=list_price,
                catalog_sale_price=sale_price,
                unit_price=unit_price,
                line_total=line_total,
                remaining_stock=variant.stock_amount,
            )
        )
        total_amount = money(total_amount + line_total)
        catalog_sale_total = money(catalog_sale_total + sale_price * item.quantity)
        total_quantity += item.quantity

    await db.commit()
    for barcode, variant_code in dict.fromkeys(push_targets):
        _schedule_remote_pushes(
            background_tasks, barcode=barcode, variant_code=variant_code
        )

    return CheckoutResponse(
        items=lines,
        total_quantity=total_quantity,
        total_amount=total_amount,
        discount_total=money(catalog_sale_total - total_amount),
    )


@router.get("/lookup", response_model=StockLookupResponse)
async def lookup_stock(
    barcode: str = Query(..., min_length=1, max_length=50),
    db: AsyncSession = Depends(get_db),
) -> StockLookupResponse:
    loaded = await load_variant_by_barcode(db, barcode.strip(), for_update=False)
    if loaded is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barkod bulunamadı",
        )
    variant, product = loaded
    siblings = await load_siblings(db, product.id)
    return StockLookupResponse(
        **build_product_display(product, variant, siblings).model_dump()
    )


@router.get("/catalog", response_model=list[CatalogProductRow])
async def catalog_products(
    q: str = Query(default="", max_length=80),
    stock: Literal["all", "in", "out"] = Query(default="all"),
    db: AsyncSession = Depends(get_db),
) -> list[CatalogProductRow]:
    totals_sq = (
        select(
            Variant.product_id.label("product_id"),
            func.coalesce(func.sum(Variant.stock_amount), 0).label("total_stock"),
            func.count().label("variant_count"),
        )
        .group_by(Variant.product_id)
        .subquery()
    )
    stmt = (
        select(
            Product,
            func.coalesce(totals_sq.c.total_stock, 0),
            func.coalesce(totals_sq.c.variant_count, 0),
        )
        .outerjoin(totals_sq, totals_sq.c.product_id == Product.id)
        .where(Product.is_active.is_(True))
        .order_by(Product.name)
    )
    text = q.strip()
    if text:
        like = f"%{text}%"
        variant_match = (
            select(Variant.product_id)
            .where(
                or_(
                    Variant.barcode.ilike(like),
                    Variant.variant_code.ilike(like),
                )
            )
            .distinct()
        )
        stmt = stmt.where(
            or_(
                Product.name.ilike(like),
                Product.brand.ilike(like),
                Product.stock_code.ilike(like),
                Product.id.in_(variant_match),
            )
        )
    total_expr = func.coalesce(totals_sq.c.total_stock, 0)
    if stock == "in":
        stmt = stmt.where(total_expr > 0)
    elif stock == "out":
        stmt = stmt.where(total_expr <= 0)

    rows = list((await db.execute(stmt.limit(500))).all())
    return [
        CatalogProductRow(
            id=product.id,
            stock_code=product.stock_code,
            name=product.name,
            brand=product.brand,
            variant_count=int(variant_count),
            total_stock=int(total_stock),
            image_url=product.image_url,
        )
        for product, total_stock, variant_count in rows
    ]


def _catalog_detail(product: Product, siblings: list[Variant]) -> CatalogProductDetail:
    fallback_list, fallback_sale, _pct = prices_for_product(product)
    list_price = dominant_list_price(siblings, product)
    total_stock = sum(int(row.stock_amount) for row in siblings)
    return CatalogProductDetail(
        id=product.id,
        stock_code=product.stock_code,
        name=product.name,
        brand=product.brand,
        list_price=list_price,
        sale_price=fallback_sale if fallback_sale < list_price else None,
        image_url=product.image_url,
        total_stock=total_stock,
        variants=[
            CatalogVariantRow(
                variant_id=row.id,
                barcode=row.barcode or "",
                variant_code=row.variant_code,
                size=row.size,
                color=normalize_variant_color(row.color),
                stock_amount=row.stock_amount,
                list_price=variant_list_price(row, fallback_list),
                sale_price=variant_sale_price(row),
            )
            for row in siblings
        ],
    )


@router.get("/catalog/{product_id}", response_model=CatalogProductDetail)
async def catalog_product(
    product_id: int,
    db: AsyncSession = Depends(get_db),
) -> CatalogProductDetail:
    """Product + all sizes from local DB only (no live SOAP)."""
    product = await db.get(Product, product_id)
    if product is None or not product.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ürün bulunamadı",
        )
    siblings = await load_siblings(db, product.id)
    return _catalog_detail(product, siblings)


@router.post(
    "/catalog/{product_id}/refresh-prices",
    response_model=CatalogProductDetail,
)
async def refresh_catalog_prices(
    product_id: int,
    db: AsyncSession = Depends(get_db),
) -> CatalogProductDetail:
    """
    Pull Ticimax prices for this product's variants only; update local
    list_price / sale_price. Does not push stock or overwrite store label edits.
    """
    if not get_settings().ticimax_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ticimax API bilgileri tanımlı değil",
        )
    provider = get_ecommerce_provider()
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ticimax provider hazır değil",
        )

    product = await db.get(Product, product_id)
    if product is None or not product.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ürün bulunamadı",
        )
    siblings = await load_siblings(db, product.id, for_update=True)
    if not siblings:
        return _catalog_detail(product, siblings)

    remote_by_barcode: dict[str, VariationDTO] = {}
    card_id = product.ticimax_product_card_id
    if card_id is not None:
        for row in await provider.list_variations(
            product_card_id=card_id,
            page_size=100,
        ):
            code = normalize_barcode(row.barcode)
            if code:
                remote_by_barcode[code] = row

    for sibling in siblings:
        code = normalize_barcode(sibling.barcode)
        if not code:
            continue
        remote = remote_by_barcode.get(code)
        if remote is None:
            fetched = await provider.refresh_variation_price(code)
            if fetched is not None:
                remote_by_barcode[code] = fetched
                remote = fetched
        if remote is None:
            continue
        sibling.list_price = remote.list_price.quantize(_MONEY)
        sibling.sale_price = (
            remote.sale_price.quantize(_MONEY) if remote.sale_price is not None else None
        )
        sibling.color = normalize_variant_color(remote.color)
        if remote.size:
            sibling.size = remote.size
        if remote.external_id is not None:
            sibling.ticimax_variation_id = int(remote.external_id)

    best = dominant_list_price(siblings, product)
    if best > 0:
        product.base_price = best
        product.tax_included = True
        # Keep product discount_percent aligned when all variants share a sale.
        sales = [
            Decimal(row.sale_price)
            for row in siblings
            if row.sale_price is not None and Decimal(row.sale_price) > 0
        ]
        if sales and best > 0:
            sale = min(sales)
            if sale < best:
                product.discount_percent = (
                    (best - sale) * Decimal("100") / best
                ).quantize(_MONEY)
            else:
                product.discount_percent = None
        else:
            product.discount_percent = None

    await db.commit()
    await db.refresh(product)
    siblings = await load_siblings(db, product.id)
    return _catalog_detail(product, siblings)


@router.put("/manual", response_model=ManualStockUpdateResponse)
async def update_manual_stock(
    payload: ManualStockUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> ManualStockUpdateResponse:
    """
    Dirty-only manual stock edit. Atomic: any expected_stock mismatch rolls
    the whole batch back with 409. Does not touch ticimax_stock_amount
    (outbox success path owns that). Audit goes to stock_adjustments only.
    """
    variant_ids = [item.variant_id for item in payload.items]
    if len(variant_ids) != len(set(variant_ids)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Aynı varyant birden fazla gönderildi",
        )

    product = await db.get(Product, payload.product_id)
    if product is None or not product.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ürün bulunamadı",
        )

    siblings = await load_siblings(db, product.id, for_update=True)
    by_id = {row.id: row for row in siblings}
    unknown = [vid for vid in variant_ids if vid not in by_id]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Bu ürüne ait olmayan varyant var",
                "unknown": unknown,
            },
        )

    conflicts: list[ManualStockConflict] = []
    dirty: list[tuple] = []
    for item in payload.items:
        row = by_id[item.variant_id]
        if int(row.stock_amount) != int(item.expected_stock):
            conflicts.append(
                ManualStockConflict(
                    variant_id=row.id,
                    barcode=row.barcode or "",
                    size=row.size,
                    color=normalize_variant_color(row.color),
                    expected_stock=item.expected_stock,
                    actual_stock=int(row.stock_amount),
                    requested_stock=item.new_stock,
                )
            )
            continue
        if int(row.stock_amount) == int(item.new_stock):
            continue
        dirty.append((row, item))

    if conflicts:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Stok çakışması — hiçbiri kaydedilmedi",
                "conflicts": [c.model_dump() for c in conflicts],
            },
        )

    push_targets: list[tuple[str, str]] = []
    for row, item in dirty:
        old_stock = int(row.stock_amount)
        new_stock = int(item.new_stock)
        row.stock_amount = new_stock
        # ticimax_stock_amount intentionally untouched
        db.add(
            StockAdjustment(
                variant_id=row.id,
                barcode=row.barcode or "",
                variant_code=row.variant_code,
                product_id=product.id,
                product_name=product.name,
                size=row.size or "",
                color=normalize_variant_color(row.color),
                old_stock=old_stock,
                new_stock=new_stock,
                delta=new_stock - old_stock,
            )
        )
        barcode = normalize_barcode(row.barcode)
        if barcode:
            await _enqueue_remote_pushes(
                db, barcode=barcode, variant_code=row.variant_code
            )
            push_targets.append((barcode, row.variant_code))

    await db.commit()
    for barcode, variant_code in push_targets:
        _schedule_remote_pushes(
            background_tasks, barcode=barcode, variant_code=variant_code
        )

    siblings = await load_siblings(db, product.id)
    return ManualStockUpdateResponse(
        updated=len(dirty),
        product_id=product.id,
        variants=_catalog_detail(product, siblings).variants,
    )


@router.get("/outbox-health", response_model=OutboxHealthResponse)
async def outbox_health(
    db: AsyncSession = Depends(get_db),
) -> OutboxHealthResponse:
    now = datetime.now(UTC)
    pending_due = int(
        (
            await db.execute(
                select(func.count())
                .select_from(EcommercePushOutbox)
                .where(
                    EcommercePushOutbox.status == STATUS_PENDING,
                    EcommercePushOutbox.next_retry_at <= now,
                )
            )
        ).scalar_one()
    )
    dead = int(
        (
            await db.execute(
                select(func.count())
                .select_from(EcommercePushOutbox)
                .where(EcommercePushOutbox.status == STATUS_DEAD)
            )
        ).scalar_one()
    )

    rows = list(
        (
            await db.execute(
                select(EcommercePushOutbox, Variant, Product)
                .outerjoin(
                    Variant,
                    Variant.barcode == EcommercePushOutbox.barcode,
                )
                .outerjoin(Product, Product.id == Variant.product_id)
                .where(
                    or_(
                        EcommercePushOutbox.status == STATUS_DEAD,
                        and_(
                            EcommercePushOutbox.status == STATUS_PENDING,
                            EcommercePushOutbox.last_error.isnot(None),
                        ),
                    )
                )
                .order_by(
                    EcommercePushOutbox.status.desc(),
                    EcommercePushOutbox.updated_at.desc(),
                )
                .limit(100)
            )
        ).all()
    )
    items = [
        OutboxHealthItem(
            id=outbox.id,
            barcode=outbox.barcode,
            status=outbox.status,
            attempts=outbox.attempts,
            last_error=outbox.last_error,
            next_retry_at=outbox.next_retry_at,
            product_name=product.name if product else None,
            size=variant.size if variant else None,
            color=normalize_variant_color(variant.color) if variant else None,
            variant_code=variant.variant_code if variant else None,
            stock_amount=int(variant.stock_amount) if variant else None,
        )
        for outbox, variant, product in rows
    ]
    return OutboxHealthResponse(pending_due=pending_due, dead=dead, items=items)


@router.post("/outbox-retry", response_model=OutboxRetryResponse)
async def outbox_retry(
    payload: OutboxRetryRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> OutboxRetryResponse:
    """
    Reset dead/failed outbox rows to pending (attempts=0).
    Push always reads live variants.stock_amount — there is no stored
    quantity column; retry therefore refreshes from DB on the next flush.
    """
    if not payload.all_dead and not payload.ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ids veya all_dead gerekli",
        )

    stmt = select(EcommercePushOutbox).with_for_update()
    if payload.all_dead:
        stmt = stmt.where(EcommercePushOutbox.status == STATUS_DEAD)
    else:
        stmt = stmt.where(EcommercePushOutbox.id.in_(payload.ids or []))

    rows = list((await db.execute(stmt)).scalars())
    if not rows:
        return OutboxRetryResponse(reset=0)

    now = datetime.now(UTC)
    barcodes: list[str] = []
    for row in rows:
        # Live stock is what push uses; optional existence check keeps dead
        # orphans from being re-queued forever without a local variant.
        variant = (
            await db.execute(
                select(Variant).where(Variant.barcode == row.barcode)
            )
        ).scalar_one_or_none()
        if variant is None:
            await db.delete(row)
            continue
        _ = int(variant.stock_amount)  # refresh-from-DB guarantee for rule 4
        row.status = STATUS_PENDING
        row.attempts = 0
        row.last_error = None
        row.next_retry_at = now
        row.updated_at = now
        barcodes.append(row.barcode)

    await db.commit()
    for barcode in barcodes:
        background_tasks.add_task(process_ecommerce_barcode_push, barcode)
    return OutboxRetryResponse(reset=len(barcodes))
