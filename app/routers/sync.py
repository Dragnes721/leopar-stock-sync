from fastapi import APIRouter, Depends, HTTPException, status

from app.config import get_settings
from app.security import require_pos_api_key
from app.services.ticimax_pull import pull_ticimax_stock
from app.services.trendyol_pull import pull_trendyol_stock

router = APIRouter(prefix="/api/v1", tags=["sync"])


@router.post(
    "/sync/ticimax-stock",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_pos_api_key)],
)
async def pull_ticimax_stock_now() -> dict:
    if not get_settings().ticimax_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ticimax API bilgileri tanımlı değil",
        )
    stats = await pull_ticimax_stock()
    return {
        "remote_cards": stats.remote_cards,
        "remote_skus": stats.remote_skus,
        "baselined": stats.baselined,
        "applied": stats.applied,
        "unchanged": stats.unchanged,
        "upserted": stats.upserted,
        "products_created": stats.products_created,
        "linked_existing": stats.linked_existing,
        "products_split": stats.products_split,
        "skipped_pending_push": stats.skipped_pending_push,
        "skipped_no_barcode": stats.skipped_no_barcode,
        "skipped_old_prefix": stats.skipped_old_prefix,
        "skipped_inactive_card": stats.skipped_inactive_card,
        "skipped_no_barcode_samples": stats.skipped_no_barcode_samples,
    }


@router.post(
    "/sync/trendyol-stock",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_pos_api_key)],
)
async def pull_trendyol_stock_now() -> dict[str, int]:
    if not get_settings().trendyol_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Trendyol API bilgileri tanımlı değil",
        )
    stats = await pull_trendyol_stock()
    return {
        "remote_skus": stats.remote_skus,
        "baselined": stats.baselined,
        "applied": stats.applied,
        "unchanged": stats.unchanged,
        "missing_locally": stats.missing_locally,
        "skipped_pending_push": stats.skipped_pending_push,
    }
