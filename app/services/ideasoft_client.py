import logging
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.auth_manager import IdeaSoftAuthManager

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = 30.0


@dataclass
class PushResult:
    ok: bool
    amount_pushed: int | None = None
    error: str | None = None


def _as_product_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("data", "products", "items"):
            inner = payload.get(key)
            if isinstance(inner, list):
                return [item for item in inner if isinstance(item, dict)]
        if "id" in payload:
            return [payload]
    return []


def _resolve_product_id(
    products: list[dict[str, Any]],
    variant_code: str,
    barcode: str | None = None,
) -> int | None:
    for product in products:
        sku = str(product.get("sku") or product.get("stockCode") or "")
        product_barcode = str(product.get("barcode") or "")
        if product.get("id") is None:
            continue
        if sku == variant_code or (barcode and product_barcode == barcode):
            return int(product["id"])
    return None


async def sync_stock_to_ideasoft(variant_code: str) -> PushResult:
    """
    Push the current local stock level to IdeaSoft.

    Lookup: GET /api/products?sku={variant_code} (barcode fallback)
    Update: PUT /api/products/{id}  body: {"stockAmount": n}

    Does not mutate local rows; the outbox worker acks on success.
    Failures are returned (and logged) so the POS path is never blocked.
    """
    settings = get_settings()
    auth_manager = IdeaSoftAuthManager(settings)

    try:
        async with async_session_factory() as db:
            access_token = await auth_manager.get_valid_token(db)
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
            barcode = variant.barcode
            amount_to_push = variant.stock_amount

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        base_url = settings.ideasoft_api_base_url.rstrip("/")

        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            product_id = await _lookup_product_id(
                client, base_url, headers, variant_code, barcode
            )
            if product_id is None:
                error = (
                    f"IdeaSoft product not found for sku={variant_code} "
                    f"barcode={barcode}"
                )
                logger.error(error)
                return PushResult(ok=False, error=error)

            update_response = await client.put(
                f"{base_url}/products/{product_id}",
                headers=headers,
                json={"stockAmount": amount_to_push},
            )
            if update_response.is_error:
                error = (
                    f"HTTP {update_response.status_code}: {update_response.text}"
                )
                logger.error(
                    "IdeaSoft stock update failed for sku=%s product_id=%s %s",
                    variant_code,
                    product_id,
                    error,
                )
                return PushResult(ok=False, error=error)

        logger.info(
            "IdeaSoft stock synced: sku=%s product_id=%s stockAmount=%s",
            variant_code,
            product_id,
            amount_to_push,
        )
        return PushResult(ok=True, amount_pushed=amount_to_push)
    except Exception as exc:
        logger.exception(
            "IdeaSoft stock sync raised for sku=%s",
            variant_code,
        )
        return PushResult(ok=False, error=str(exc))


async def update_ideasoft_barcode(variant_code: str, barcode: str) -> PushResult:
    """
    Set IdeaSoft product barcode by sku (never look up by the old barcode).

    Update: PUT /api/products/{id}  body: {"sku": "...", "barcode": "..."}
    SKU is always sent so IdeaSoft does not replace stock code with the barcode.
    """
    settings = get_settings()
    auth_manager = IdeaSoftAuthManager(settings)

    try:
        async with async_session_factory() as db:
            access_token = await auth_manager.get_valid_token(db)

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        base_url = settings.ideasoft_api_base_url.rstrip("/")

        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            product_id = await _lookup_product_id(
                client, base_url, headers, variant_code, barcode=None
            )
            if product_id is None:
                error = f"IdeaSoft product not found for sku={variant_code}"
                logger.error(error)
                return PushResult(ok=False, error=error)

            update_response = await client.put(
                f"{base_url}/products/{product_id}",
                headers=headers,
                json={"sku": variant_code, "barcode": barcode},
            )
            if update_response.is_error:
                error = (
                    f"HTTP {update_response.status_code}: {update_response.text}"
                )
                logger.error(
                    "IdeaSoft barcode update failed for sku=%s product_id=%s %s",
                    variant_code,
                    product_id,
                    error,
                )
                return PushResult(ok=False, error=error)

        logger.info(
            "IdeaSoft barcode updated: sku=%s product_id=%s barcode=%s",
            variant_code,
            product_id,
            barcode,
        )
        return PushResult(ok=True)
    except Exception as exc:
        logger.exception(
            "IdeaSoft barcode update raised for sku=%s barcode=%s",
            variant_code,
            barcode,
        )
        return PushResult(ok=False, error=str(exc))


async def _lookup_product_id(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    variant_code: str,
    barcode: str | None,
) -> int | None:
    queries: list[dict[str, str]] = [{"sku": variant_code, "limit": "1"}]
    if barcode:
        queries.append({"barcode": barcode, "limit": "1"})

    for params in queries:
        lookup_response = await client.get(
            f"{base_url}/products",
            headers=headers,
            params=params,
        )
        if lookup_response.is_error:
            logger.error(
                "IdeaSoft product lookup failed for %s (HTTP %s): %s",
                params,
                lookup_response.status_code,
                lookup_response.text,
            )
            continue
        product_id = _resolve_product_id(
            _as_product_list(lookup_response.json()),
            variant_code,
            barcode,
        )
        if product_id is not None:
            return product_id
    return None
