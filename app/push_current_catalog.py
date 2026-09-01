"""One-time push of current local stock to IdeaSoft and Trendyol."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.auth_manager import IdeaSoftAuthManager
from app.services.ideasoft_client import _HTTP_TIMEOUT, _as_product_list
from app.services.trendyol_client import (
    _MAX_SELLABLE_STOCK,
    _PAGE_SIZE,
    _send,
    _stock_int,
)

_REPORT_DIR = Path(__file__).resolve().parent.parent / "reports"
_TY_BATCH_SIZE = 1000


@dataclass
class RemoteIdeaSoft:
    product_id: int
    barcode: str
    stock: int


@dataclass
class RemoteTrendyol:
    barcode: str
    quantity: int
    stock_code: str


@dataclass
class SyncReport:
    ideasoft_stock_ok: int = 0
    ideasoft_barcode_updated: list[str] = field(default_factory=list)
    ideasoft_missing: list[str] = field(default_factory=list)
    ideasoft_failed: list[str] = field(default_factory=list)
    trendyol_stock_ok: int = 0
    trendyol_unmatched_local: list[str] = field(default_factory=list)
    trendyol_barcode_locked: list[str] = field(default_factory=list)
    trendyol_failed: list[str] = field(default_factory=list)
    trendyol_only: list[str] = field(default_factory=list)


async def fetch_ideasoft_index() -> dict[str, RemoteIdeaSoft]:
    settings = get_settings()
    async with async_session_factory() as db:
        access_token = await IdeaSoftAuthManager(settings).get_valid_token(db)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    base_url = settings.ideasoft_api_base_url.rstrip("/")
    by_sku: dict[str, RemoteIdeaSoft] = {}
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        page = 1
        while True:
            response = await client.get(
                f"{base_url}/products",
                headers=headers,
                params={"page": page, "limit": 100},
            )
            if response.is_error:
                raise RuntimeError(
                    f"IdeaSoft list HTTP {response.status_code}: {response.text}"
                )
            items = _as_product_list(response.json())
            if not items:
                break
            for item in items:
                if item.get("id") is None:
                    continue
                sku = str(item.get("sku") or item.get("stockCode") or "").strip()
                if not sku:
                    continue
                by_sku[sku] = RemoteIdeaSoft(
                    product_id=int(item["id"]),
                    barcode=str(item.get("barcode") or "").strip(),
                    stock=_stock_int(item.get("stockAmount")),
                )
            if len(items) < 100:
                break
            page += 1
    return by_sku


async def fetch_trendyol_index() -> dict[str, RemoteTrendyol]:
    settings = get_settings()
    if not settings.trendyol_enabled:
        return {}
    base_url = settings.trendyol_api_base_url.rstrip("/")
    seller_id = settings.trendyol_seller_id
    url = (
        f"{base_url}/product/sellers/{seller_id}/products/"
        "approved/inventory-and-price"
    )
    by_barcode: dict[str, RemoteTrendyol] = {}
    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        page = 0
        while True:
            response = await _send(
                client, "GET", url, params={"page": page, "size": _PAGE_SIZE}
            )
            if response.is_error:
                raise RuntimeError(
                    f"Trendyol list HTTP {response.status_code}: {response.text}"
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
                    by_barcode[barcode] = RemoteTrendyol(
                        barcode=barcode,
                        quantity=_stock_int(variant.get("quantity")),
                        stock_code=str(variant.get("stockCode") or "").strip(),
                    )
            total_pages = payload.get("totalPages")
            page += 1
            if len(contents) < _PAGE_SIZE:
                break
            if isinstance(total_pages, int) and page >= total_pages:
                break
    return by_barcode


async def push_ideasoft(
    variants: list[Variant],
    remote: dict[str, RemoteIdeaSoft],
    report: SyncReport,
) -> None:
    settings = get_settings()
    async with async_session_factory() as db:
        access_token = await IdeaSoftAuthManager(settings).get_valid_token(db)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    base_url = settings.ideasoft_api_base_url.rstrip("/")
    updated_skus: list[str] = []
    timeout = httpx.Timeout(60.0)

    async with httpx.AsyncClient(timeout=timeout) as client:
        for index, variant in enumerate(variants, start=1):
            found = remote.get(variant.variant_code)
            if found is None:
                report.ideasoft_missing.append(
                    f"{variant.variant_code}  barkod={variant.barcode}"
                )
                continue
            body = {
                "sku": variant.variant_code,
                "barcode": variant.barcode,
                "stockAmount": variant.stock_amount,
            }
            response = None
            last_error = ""
            for _attempt in range(4):
                try:
                    response = await client.put(
                        f"{base_url}/products/{found.product_id}",
                        headers=headers,
                        json=body,
                    )
                    break
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = str(exc)
                    await asyncio.sleep(1.5 * (_attempt + 1))
            if response is None:
                report.ideasoft_failed.append(
                    f"{variant.variant_code}  timeout {last_error[:120]}"
                )
                continue
            if response.is_error:
                report.ideasoft_failed.append(
                    f"{variant.variant_code}  HTTP {response.status_code} "
                    f"{response.text[:180]}"
                )
                continue
            report.ideasoft_stock_ok += 1
            updated_skus.append(variant.variant_code)
            if found.barcode != variant.barcode:
                report.ideasoft_barcode_updated.append(
                    f"{variant.variant_code}  {found.barcode} → {variant.barcode}"
                )
            if len(updated_skus) >= 25:
                await _ack_ideasoft(updated_skus, variants)
                updated_skus = []
            if index % 100 == 0:
                print(f"IdeaSoft {index}/{len(variants)}", flush=True)

    if updated_skus:
        await _ack_ideasoft(updated_skus, variants)


async def _ack_ideasoft(updated_skus: list[str], variants: list[Variant]) -> None:
    qty = {row.variant_code: row.stock_amount for row in variants}
    async with async_session_factory() as db:
        async with db.begin():
            rows = list(
                (
                    await db.execute(
                        select(Variant).where(Variant.variant_code.in_(updated_skus))
                    )
                ).scalars()
            )
            for row in rows:
                row.ideasoft_stock_amount = qty.get(row.variant_code, row.stock_amount)


async def _poll_trendyol_batch(
    client: httpx.AsyncClient,
    base_url: str,
    seller_id: str,
    post_response: httpx.Response,
) -> dict[str, str]:
    """Return barcode -> failure reason for failed batch items."""
    try:
        body = post_response.json()
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    batch_id = body.get("batchRequestId")
    if not batch_id:
        return {}
    url = (
        f"{base_url}/product/sellers/{seller_id}/products/"
        f"batch-requests/{batch_id}"
    )
    failed: dict[str, str] = {}
    for _ in range(20):
        response = await _send(client, "GET", url)
        if response.is_error:
            return failed
        payload: Any = response.json()
        if not isinstance(payload, dict):
            return failed
        if str(payload.get("status") or "") == "IN_PROGRESS":
            await asyncio.sleep(0.6)
            continue
        items = payload.get("items")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                if str(item.get("status") or "").upper() == "SUCCESS":
                    continue
                request_item = item.get("requestItem")
                barcode = ""
                if isinstance(request_item, dict):
                    barcode = str(request_item.get("barcode") or "")
                failed[barcode or "?"] = str(
                    item.get("failureReasons") or item.get("status") or "failed"
                )
        return failed
    return failed


async def push_trendyol(
    variants: list[Variant],
    remote: dict[str, RemoteTrendyol],
    report: SyncReport,
) -> None:
    settings = get_settings()
    if not settings.trendyol_enabled:
        report.trendyol_failed.append("Trendyol API tanımlı değil")
        return

    local_barcodes = {row.barcode for row in variants}
    ty_by_sku: dict[str, list[RemoteTrendyol]] = defaultdict(list)
    for item in remote.values():
        if item.stock_code:
            ty_by_sku[item.stock_code].append(item)
        if item.barcode not in local_barcodes:
            report.trendyol_only.append(
                f"{item.barcode}  stokKodu={item.stock_code or '-'}"
            )

    matched: list[Variant] = []
    for variant in variants:
        if variant.barcode in remote:
            matched.append(variant)
            continue
        ty_rows = ty_by_sku.get(variant.variant_code) or []
        if ty_rows:
            old = ", ".join(row.barcode for row in ty_rows)
            report.trendyol_barcode_locked.append(
                f"{variant.variant_code}  yerel={variant.barcode}  "
                f"trendyol={old}  (onaylı üründe barkod API ile değişmez)"
            )
        else:
            report.trendyol_unmatched_local.append(
                f"{variant.variant_code}  barkod={variant.barcode}"
            )

    payloads = [
        {"barcode": row.barcode, "quantity": min(row.stock_amount, _MAX_SELLABLE_STOCK)}
        for row in matched
        if row.stock_amount <= _MAX_SELLABLE_STOCK
    ]
    report.trendyol_failed.extend(
        f"{row.variant_code}  adet={row.stock_amount} (Trendyol max 20000)"
        for row in matched
        if row.stock_amount > _MAX_SELLABLE_STOCK
    )

    base_url = settings.trendyol_api_base_url.rstrip("/")
    seller_id = settings.trendyol_seller_id
    url = f"{base_url}/inventory/sellers/{seller_id}/products/price-and-inventory"
    ok_barcodes: set[str] = set()

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        for start in range(0, len(payloads), _TY_BATCH_SIZE):
            chunk = payloads[start : start + _TY_BATCH_SIZE]
            response = await _send(client, "POST", url, json={"items": chunk})
            if response.is_error:
                report.trendyol_failed.append(
                    f"batch HTTP {response.status_code}: {response.text[:240]}"
                )
                continue
            failed_barcodes = await _poll_trendyol_batch(
                client, base_url, seller_id, response
            )
            for item in chunk:
                barcode = str(item["barcode"])
                if barcode in failed_barcodes:
                    report.trendyol_failed.append(
                        f"{barcode}  {failed_barcodes[barcode]}"
                    )
                else:
                    ok_barcodes.add(barcode)

    report.trendyol_stock_ok = len(ok_barcodes)
    if ok_barcodes:
        async with async_session_factory() as db:
            async with db.begin():
                rows = list(
                    (
                        await db.execute(
                            select(Variant).where(Variant.barcode.in_(ok_barcodes))
                        )
                    ).scalars()
                )
                qty = {row.barcode: row.stock_amount for row in matched}
                for row in rows:
                    row.trendyol_stock_amount = qty.get(row.barcode, row.stock_amount)


def write_report(report: SyncReport) -> Path:
    _REPORT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    path = _REPORT_DIR / f"full-sync-{stamp}.txt"
    lines = [
        "Leopar tam stok / barkod senkronu",
        f"Zaman (UTC): {stamp}",
        "",
        "=== IdeaSoft (site) ===",
        f"Stok güncellenen: {report.ideasoft_stock_ok}",
        f"Barkod güncellenen: {len(report.ideasoft_barcode_updated)}",
        f"Sitede SKU yok: {len(report.ideasoft_missing)}",
        f"Hata: {len(report.ideasoft_failed)}",
        "",
        "=== Trendyol ===",
        f"Stok giden (eşleşen barkod): {report.trendyol_stock_ok}",
        f"Yerelde var, Trendyol'da barkod yok: {len(report.trendyol_unmatched_local)}",
        f"SKU eşleşti ama barkod farklı (API değiştiremez): {len(report.trendyol_barcode_locked)}",
        f"Trendyol'da var, yerelde yok: {len(report.trendyol_only)}",
        f"Hata: {len(report.trendyol_failed)}",
        "",
    ]

    def section(title: str, rows: list[str]) -> None:
        lines.append(f"--- {title} ---")
        if not rows:
            lines.append("(yok)")
        else:
            lines.extend(rows)
        lines.append("")

    section("IdeaSoft barkod güncellemeleri", report.ideasoft_barcode_updated)
    section("IdeaSoft'ta bulunamayan SKU", report.ideasoft_missing)
    section("IdeaSoft hataları", report.ideasoft_failed)
    section("Trendyol barkodu değiştirilemeyenler", report.trendyol_barcode_locked)
    section("Trendyol'da olmayan yerel barkodlar", report.trendyol_unmatched_local)
    section("Yerelde olmayan Trendyol barkodları", report.trendyol_only)
    section("Trendyol hataları", report.trendyol_failed)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


async def run() -> Path:
    async with async_session_factory() as db:
        variants = list((await db.execute(select(Variant))).scalars())
    report = SyncReport()
    ideasoft = await fetch_ideasoft_index()
    trendyol = await fetch_trendyol_index()
    await push_ideasoft(variants, ideasoft, report)
    await push_trendyol(variants, trendyol, report)
    return write_report(report)


if __name__ == "__main__":
    report_path = asyncio.run(run())
    print(report_path.read_text(encoding="utf-8"))
    print(f"Rapor: {report_path}")
