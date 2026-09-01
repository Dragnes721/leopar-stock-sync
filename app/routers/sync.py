from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status

from app.config import get_settings
from app.security import require_pos_api_key
from app.services.stock_pull import PullStats, pull_ideasoft_stock
from app.services.trendyol_pull import pull_trendyol_stock

router = APIRouter(prefix="/api/v1", tags=["sync"])


def _stats_payload(stats: PullStats) -> dict[str, int]:
    return {
        "remote_skus": stats.remote_skus,
        "baselined": stats.baselined,
        "applied": stats.applied,
        "unchanged": stats.unchanged,
        "missing_locally": stats.missing_locally,
        "skipped_pending_push": stats.skipped_pending_push,
    }


@router.post(
    "/sync/ideasoft-stock",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_pos_api_key)],
)
async def pull_ideasoft_stock_now() -> dict[str, int]:
    return _stats_payload(await pull_ideasoft_stock())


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
    return _stats_payload(await pull_trendyol_stock())


@router.post("/webhooks/ideasoft", status_code=status.HTTP_202_ACCEPTED)
async def ideasoft_webhook(background_tasks: BackgroundTasks) -> dict[str, str]:
    """
    IdeaSoft order/stock events (sale, return, line add/remove) all change
    product stockAmount. We re-pull and apply deltas instead of guessing
    from the payload.
    """
    background_tasks.add_task(pull_ideasoft_stock)
    return {"status": "accepted"}
