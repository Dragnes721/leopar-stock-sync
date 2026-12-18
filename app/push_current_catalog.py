"""One-time push of current local stock to Ticimax and Trendyol."""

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
from app.providers.runtime import get_ecommerce_provider, set_ecommerce_provider
from app.providers.ticimax import TicimaxProvider
from app.services.trendyol_client import (
    _MAX_SELLABLE_STOCK,
    _PAGE_SIZE,
    _send,
    _stock_int,
)

_REPORT_DIR = Path(__file__).resolve().parent.parent / "reports"
_TY_BATCH_SIZE = 1000
_HTTP_TIMEOUT = 30.0


@dataclass
class RemoteTrendyol:
    barcode: str
    quantity: int
    stock_code: str


@dataclass
class SyncReport:
    ticimax_stock_ok: int = 0
    ticimax_missing: list[str] = field(default_factory=list)
    ticimax_failed: list[str] = field(default_factory=list)
    trendyol_stock_ok: int = 0
    trendyol_unmatched_local: list[str] = field(default_factory=list)
    trendyol_barcode_locked: list[str] = field(default_factory=list)
    trendyol_failed: list[str] = field(default_factory=list)
    trendyol_only: list[str] = field(default_factory=list)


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


async def push_ticimax(variants: list[Variant], report: SyncReport) -> None:
    provider = get_ecommerce_provider()
    if provider is None:
        report.ticimax_failed.append("Ticimax provider not ready")
        return

    updated: list[tuple[str, int]] = []
    for index, variant in enumerate(variants, start=1):
        try:
            resolved_id = await provider.push_stock(
                variant.barcode,
                max(0, int(variant.stock_amount)),
                variation_id=variant.ticimax_variation_id,
            )
            updated.append((variant.barcode, max(0, int(variant.stock_amount))))
            report.ticimax_stock_ok += 1
            if resolved_id is not None and variant.ticimax_variation_id is None:
                async with async_session_factory() as db:
                    async with db.begin():
                        row = (
                            await db.execute(
                                select(Variant).where(Variant.id == variant.id)
                            )
                        ).scalar_one_or_none()
                        if row is not None:
                            row.ticimax_variation_id = int(resolved_id)
        except LookupError:
            report.ticimax_missing.append(
                f"{variant.variant_code}  barkod={variant.barcode}"
            )
        except Exception as exc:
            report.ticimax_failed.append(
                f"{variant.variant_code}  {str(exc)[:180]}"
            )
        if index % 100 == 0:
            print(f"Ticimax {index}/{len(variants)}", flush=True)

    if updated:
        qty = {barcode: stock for barcode, stock in updated}
        async with async_session_factory() as db:
            async with db.begin():
                rows = list(
                    (
                        await db.execute(
                            select(Variant).where(Variant.barcode.in_(qty.keys()))
                        )
                    ).scalars()
                )
                for row in rows:
                    row.ticimax_stock_amount = qty.get(row.barcode, row.stock_amount)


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
        "Leopar tam stok senkronu",
        f"Zaman (UTC): {stamp}",
        "",
        "=== Ticimax (site) ===",
        f"Stok güncellenen: {report.ticimax_stock_ok}",
        f"Sitede barkod yok: {len(report.ticimax_missing)}",
        f"Hata: {len(report.ticimax_failed)}",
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

    section("Ticimax'ta bulunamayan barkodlar", report.ticimax_missing)
    section("Ticimax hataları", report.ticimax_failed)
    section("Trendyol barkodu değiştirilemeyenler", report.trendyol_barcode_locked)
    section("Trendyol'da olmayan yerel barkodlar", report.trendyol_unmatched_local)
    section("Yerelde olmayan Trendyol barkodları", report.trendyol_only)
    section("Trendyol hataları", report.trendyol_failed)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


async def run() -> Path:
    settings = get_settings()
    provider = TicimaxProvider(settings)
    started = False
    if settings.ticimax_enabled:
        await provider.start()
        set_ecommerce_provider(provider)
        started = True
    try:
        async with async_session_factory() as db:
            variants = list((await db.execute(select(Variant))).scalars())
        report = SyncReport()
        if started:
            await push_ticimax(variants, report)
        else:
            report.ticimax_failed.append("Ticimax API tanımlı değil")
        trendyol = await fetch_trendyol_index()
        await push_trendyol(variants, trendyol, report)
        return write_report(report)
    finally:
        set_ecommerce_provider(None)
        if started:
            await provider.aclose()


if __name__ == "__main__":
    report_path = asyncio.run(run())
    print(report_path.read_text(encoding="utf-8"))
    print(f"Rapor: {report_path}")
