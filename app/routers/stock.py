from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.schemas import (
    FamilyStockUpdateRequest,
    FamilyStockUpdateResponse,
    StockLookupResponse,
    StockQuantityRequest,
    StockQuantityResponse,
)
from app.security import require_pos_api_key
from app.services.ideasoft_outbox import enqueue_ideasoft_push, process_variant_push
from app.services.pos_display import (
    build_product_display,
    load_siblings,
    load_variant_by_barcode,
)
from app.services.sales_ledger import KIND_RETURN, KIND_SALE, record_pos_movement
from app.services.trendyol_outbox import (
    enqueue_trendyol_push,
    process_trendyol_variant_push,
)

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


async def _enqueue_remote_pushes(db: AsyncSession, variant_code: str) -> None:
    await enqueue_ideasoft_push(db, variant_code)
    await enqueue_trendyol_push(db, variant_code)


def _schedule_remote_pushes(background_tasks: BackgroundTasks, variant_code: str) -> None:
    background_tasks.add_task(process_variant_push, variant_code)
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
    await _enqueue_remote_pushes(db, variant.variant_code)
    await db.commit()
    _schedule_remote_pushes(background_tasks, variant.variant_code)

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
    await _enqueue_remote_pushes(db, variant.variant_code)
    await db.commit()
    _schedule_remote_pushes(background_tasks, variant.variant_code)

    display = build_product_display(
        product, variant, siblings, stock_amount=remaining_stock
    )
    return StockQuantityResponse(
        **display.model_dump(),
        quantity=payload.quantity,
        remaining_stock=remaining_stock,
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


@router.put("/family", response_model=FamilyStockUpdateResponse)
async def update_family_stock(
    payload: FamilyStockUpdateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> FamilyStockUpdateResponse:
    loaded = await load_variant_by_barcode(db, payload.barcode, for_update=False)
    if loaded is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barkod bulunamadı",
        )
    scanned, product = loaded

    barcodes = [item.barcode for item in payload.items]
    if len(barcodes) != len(set(barcodes)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Aynı barkod birden fazla gönderildi",
        )

    siblings = await load_siblings(db, product.id, for_update=True)
    by_barcode = {row.barcode: row for row in siblings}
    unknown = [code for code in barcodes if code not in by_barcode]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message": "Bu ürüne ait olmayan barkod var",
                "unknown": unknown,
            },
        )

    updated_codes: list[str] = []
    unchanged = 0
    for item in payload.items:
        row = by_barcode[item.barcode]
        if row.stock_amount == item.stock_amount:
            unchanged += 1
            continue
        row.stock_amount = item.stock_amount
        updated_codes.append(row.variant_code)

    for variant_code in updated_codes:
        await _enqueue_remote_pushes(db, variant_code)

    await db.commit()
    for variant_code in updated_codes:
        _schedule_remote_pushes(background_tasks, variant_code)

    scanned = by_barcode[scanned.barcode]
    display = build_product_display(product, scanned, siblings)
    return FamilyStockUpdateResponse(
        **display.model_dump(),
        updated=len(updated_codes),
        unchanged=unchanged,
    )
