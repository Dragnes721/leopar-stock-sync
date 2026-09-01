import asyncio
import base64
import logging
import time
import uuid
from collections import deque
from typing import Any

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.ideasoft_client import PushResult

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = 30.0
_PAGE_SIZE = 100
# Authorization docs: max 50 requests / 10s per endpoint. Stay under.
_RATE_WINDOW_SECONDS = 10.0
_RATE_MAX_REQUESTS = 45
_MAX_SELLABLE_STOCK = 20_000
_BATCH_POLL_ATTEMPTS = 6
_BATCH_POLL_INTERVAL = 0.5
_api_lock = asyncio.Lock()
_request_times: deque[float] = deque()
_DUPLICATE_BODY_MARKERS = (
    "15 dakika",
    "aynı isteği",
    "same request",
)


def _auth_headers() -> dict[str, str]:
    settings = get_settings()
    token = base64.b64encode(
        f"{settings.trendyol_api_key}:{settings.trendyol_api_secret}".encode()
    ).decode()
    return {
        "Authorization": f"Basic {token}",
        "User-Agent": f"{settings.trendyol_seller_id} - SelfIntegration",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-agentname": "SelfIntegration",
        "x-correlationid": str(uuid.uuid4()),
    }


def _is_duplicate_body_error(status_code: int, body: str) -> bool:
    if status_code not in {400, 409, 429}:
        return False
    lowered = body.lower()
    return any(marker.lower() in lowered for marker in _DUPLICATE_BODY_MARKERS)


def _stock_int(value: Any) -> int:
    try:
        return max(0, int(round(float(value))))
    except (TypeError, ValueError):
        return 0


async def _await_rate_slot() -> None:
    while True:
        now = time.monotonic()
        while _request_times and now - _request_times[0] >= _RATE_WINDOW_SECONDS:
            _request_times.popleft()
        if len(_request_times) < _RATE_MAX_REQUESTS:
            _request_times.append(now)
            return
        wait = _RATE_WINDOW_SECONDS - (now - _request_times[0]) + 0.05
        await asyncio.sleep(max(0.05, wait))


async def _send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    last_response: httpx.Response | None = None
    for attempt in range(4):
        async with _api_lock:
            await _await_rate_slot()
            last_response = await client.request(
                method,
                url,
                headers=_auth_headers(),
                json=json,
                params=params,
            )
        if last_response.status_code != 429:
            return last_response
        delay = 2.0 * (attempt + 1)
        logger.warning(
            "Trendyol 429 too.many.requests; retry in %.1ss %s %s",
            delay,
            method,
            url,
        )
        await asyncio.sleep(delay)
    assert last_response is not None
    return last_response


async def fetch_trendyol_stock_by_barcode() -> dict[str, int]:
    """Approved-product sellable quantities, keyed by barcode. No prices stored."""
    settings = get_settings()
    if not settings.trendyol_enabled:
        return {}

    base_url = settings.trendyol_api_base_url.rstrip("/")
    seller_id = settings.trendyol_seller_id
    url = (
        f"{base_url}/product/sellers/{seller_id}/products/"
        "approved/inventory-and-price"
    )
    offers: dict[str, int] = {}

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        page = 0
        while True:
            response = await _send(
                client,
                "GET",
                url,
                params={"page": page, "size": _PAGE_SIZE},
            )
            if response.is_error:
                raise RuntimeError(
                    "Trendyol inventory list failed "
                    f"(HTTP {response.status_code}): {response.text}"
                )
            payload = response.json()
            contents = payload.get("content") if isinstance(payload, dict) else None
            if not isinstance(contents, list) or not contents:
                break
            for item in contents:
                if not isinstance(item, dict):
                    continue
                variants = item.get("variants")
                if not isinstance(variants, list):
                    continue
                for variant in variants:
                    if not isinstance(variant, dict):
                        continue
                    barcode = str(variant.get("barcode") or "").strip()
                    if not barcode:
                        continue
                    offers[barcode] = _stock_int(variant.get("quantity"))
            total_pages = payload.get("totalPages")
            page += 1
            if len(contents) < _PAGE_SIZE:
                break
            if isinstance(total_pages, int) and page >= total_pages:
                break

    return offers


async def sync_stock_to_trendyol(variant_code: str) -> PushResult:
    """
    Push the current local stock level to Trendyol (quantity only).

    POST /inventory/sellers/{sellerId}/products/price-and-inventory
    body: {"items":[{"barcode": "...", "quantity": n}]}

    Prices are never sent. Unchanged quantity is not re-posted (15-minute
    identical-body rule). Does not mutate local rows; the outbox worker
    acks on success. Failures are returned so the POS path is never blocked.
    """
    settings = get_settings()
    if not settings.trendyol_enabled:
        return PushResult(ok=False, error="trendyol not configured")

    try:
        async with async_session_factory() as db:
            variant = (
                await db.execute(
                    select(Variant).where(Variant.variant_code == variant_code)
                )
            ).scalar_one_or_none()
            if variant is None:
                return PushResult(
                    ok=False,
                    error=f"local variant not found for sku={variant_code}",
                )
            barcode = (variant.barcode or "").strip()
            amount_to_push = variant.stock_amount
            last_acked = variant.trendyol_stock_amount

        if not barcode:
            error = f"local variant has empty barcode sku={variant_code}"
            logger.error(error)
            return PushResult(ok=False, error=error)

        if last_acked == amount_to_push:
            return PushResult(ok=True, amount_pushed=amount_to_push)

        if amount_to_push > _MAX_SELLABLE_STOCK:
            error = (
                f"quantity {amount_to_push} exceeds Trendyol max "
                f"{_MAX_SELLABLE_STOCK} sku={variant_code}"
            )
            logger.error(error)
            return PushResult(ok=False, error=error)

        base_url = settings.trendyol_api_base_url.rstrip("/")
        seller_id = settings.trendyol_seller_id
        url = (
            f"{base_url}/inventory/sellers/{seller_id}/products/price-and-inventory"
        )
        payload = {"items": [{"barcode": barcode, "quantity": amount_to_push}]}

        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            response = await _send(client, "POST", url, json=payload)

            if _is_duplicate_body_error(response.status_code, response.text):
                logger.info(
                    "Trendyol duplicate stock body treated as success sku=%s "
                    "barcode=%s quantity=%s",
                    variant_code,
                    barcode,
                    amount_to_push,
                )
                return PushResult(ok=True, amount_pushed=amount_to_push)

            if response.is_error:
                error = f"HTTP {response.status_code}: {response.text}"
                logger.error(
                    "Trendyol stock update failed for sku=%s barcode=%s %s",
                    variant_code,
                    barcode,
                    error,
                )
                return PushResult(ok=False, error=error)

            batch_error = await _confirm_inventory_batch(
                client, base_url, seller_id, response
            )
            if batch_error:
                logger.error(
                    "Trendyol batch failed sku=%s barcode=%s %s",
                    variant_code,
                    barcode,
                    batch_error,
                )
                return PushResult(ok=False, error=batch_error)

        logger.info(
            "Trendyol stock synced: sku=%s barcode=%s quantity=%s",
            variant_code,
            barcode,
            amount_to_push,
        )
        return PushResult(ok=True, amount_pushed=amount_to_push)
    except Exception as exc:
        logger.exception("Trendyol stock sync raised for sku=%s", variant_code)
        return PushResult(ok=False, error=str(exc))


async def _confirm_inventory_batch(
    client: httpx.AsyncClient,
    base_url: str,
    seller_id: str,
    post_response: httpx.Response,
) -> str | None:
    """Return an error string if the queued inventory update failed."""
    try:
        body = post_response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    batch_id = body.get("batchRequestId")
    if not batch_id:
        return None

    url = (
        f"{base_url}/product/sellers/{seller_id}/products/"
        f"batch-requests/{batch_id}"
    )
    last_payload: dict[str, Any] | None = None
    for _ in range(_BATCH_POLL_ATTEMPTS):
        await asyncio.sleep(_BATCH_POLL_INTERVAL)
        response = await _send(client, "GET", url)
        if response.is_error:
            logger.warning(
                "Trendyol batch status HTTP %s batch=%s: %s",
                response.status_code,
                batch_id,
                response.text,
            )
            return None
        payload = response.json()
        if not isinstance(payload, dict):
            return None
        last_payload = payload
        status = str(payload.get("status") or "")
        if status == "IN_PROGRESS":
            continue
        return _batch_failure_message(payload)

    if last_payload and str(last_payload.get("status") or "") == "IN_PROGRESS":
        logger.info("Trendyol batch still in progress batch=%s; accepting queue", batch_id)
    return None


def _batch_failure_message(payload: dict[str, Any]) -> str | None:
    failed = payload.get("failedItemCount")
    if not failed:
        return None
    reasons: list[str] = []
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "").upper() == "SUCCESS":
                continue
            failure = item.get("failureReasons") or item.get("status")
            reasons.append(str(failure))
    detail = "; ".join(reasons) if reasons else f"failedItemCount={failed}"
    return f"batchRequest failed: {detail}"
