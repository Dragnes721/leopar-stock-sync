"""Assign unique barcodes to colliding variants, locally and on IdeaSoft."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import httpx
from openpyxl import load_workbook
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Variant
from app.services.auth_manager import IdeaSoftAuthManager
from app.services.barcode_overrides import BARCODE_OVERRIDES
from app.services.ideasoft_client import _as_product_list, update_ideasoft_barcode

_DEFAULT_XLSX = Path("12.06.2026-KATALOG-CIKTISI.xlsx")


async def _apply_local() -> list[tuple[str, str, str]]:
    changes: list[tuple[str, str, str]] = []
    async with async_session_factory() as db:
        async with db.begin():
            used = set(
                (await db.execute(select(Variant.barcode))).scalars().all()
            )
            rows = list(
                (
                    await db.execute(
                        select(Variant)
                        .where(Variant.variant_code.in_(BARCODE_OVERRIDES.keys()))
                        .with_for_update()
                    )
                ).scalars()
            )
            by_sku = {row.variant_code: row for row in rows}
            missing = set(BARCODE_OVERRIDES) - set(by_sku)
            if missing:
                raise SystemExit(f"Local variants missing: {sorted(missing)}")

            for sku, new_barcode in BARCODE_OVERRIDES.items():
                variant = by_sku[sku]
                if variant.barcode == new_barcode:
                    continue
                if new_barcode in used:
                    raise SystemExit(
                        f"Refusing to assign {new_barcode} to {sku}; already used"
                    )
                changes.append((sku, variant.barcode, new_barcode))
                used.discard(variant.barcode)
                used.add(new_barcode)
                variant.barcode = new_barcode
    return changes


def _apply_excel(path: Path) -> int:
    workbook = load_workbook(path)
    sheet = workbook.active
    header = [cell.value for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    try:
        sku_col = header.index("stockCode") + 1
        barcode_col = header.index("barcode") + 1
    except ValueError as exc:
        raise SystemExit(f"Excel missing stockCode/barcode column: {exc}") from exc

    updated = 0
    for row_idx in range(2, sheet.max_row + 1):
        sku = sheet.cell(row_idx, sku_col).value
        if sku is None:
            continue
        new_barcode = BARCODE_OVERRIDES.get(str(sku).strip())
        if not new_barcode:
            continue
        cell = sheet.cell(row_idx, barcode_col)
        if str(cell.value or "") != new_barcode:
            cell.value = new_barcode
            updated += 1
    workbook.save(path)
    return updated


async def _assert_new_barcodes_free_on_ideasoft() -> None:
    settings = get_settings()
    async with async_session_factory() as db:
        token = await IdeaSoftAuthManager(settings).get_valid_token(db)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    base_url = settings.ideasoft_api_base_url.rstrip("/")
    wanted = {barcode: sku for sku, barcode in BARCODE_OVERRIDES.items()}
    async with httpx.AsyncClient(timeout=60.0) as client:
        page = 1
        while True:
            response = await client.get(
                f"{base_url}/products",
                headers=headers,
                params={"page": page, "limit": "100"},
            )
            if response.is_error:
                raise SystemExit(
                    f"IdeaSoft product list failed (HTTP {response.status_code})"
                )
            items = _as_product_list(response.json())
            if not items:
                break
            for item in items:
                barcode = str(item.get("barcode") or "")
                sku = str(item.get("sku") or item.get("stockCode") or "")
                owner = wanted.get(barcode)
                if owner and sku != owner:
                    raise SystemExit(
                        f"IdeaSoft already has barcode {barcode} on {sku}, "
                        f"cannot assign to {owner}"
                    )
            if len(items) < 100:
                break
            page += 1
            await asyncio.sleep(0.15)


async def _apply_ideasoft() -> list[tuple[str, bool, str | None]]:
    results: list[tuple[str, bool, str | None]] = []
    for sku, barcode in BARCODE_OVERRIDES.items():
        result = await update_ideasoft_barcode(sku, barcode)
        results.append((sku, result.ok, result.error))
        await asyncio.sleep(0.4)
    return results


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fix duplicate variant barcodes locally, on IdeaSoft, and in Excel."
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=str(_DEFAULT_XLSX),
        help="Catalog xlsx to update (default: 12.06.2026-KATALOG-CIKTISI.xlsx)",
    )
    parser.add_argument(
        "--skip-excel",
        action="store_true",
        help="Do not write the catalog spreadsheet.",
    )
    parser.add_argument(
        "--skip-ideasoft",
        action="store_true",
        help="Do not PUT barcodes to IdeaSoft.",
    )
    args = parser.parse_args()

    local_changes = await _apply_local()
    if local_changes:
        for sku, old, new in local_changes:
            print(f"local {sku}: {old} -> {new}")
    else:
        print("local: already applied")

    if not args.skip_excel:
        path = Path(args.path)
        if not path.is_file():
            raise SystemExit(f"Catalog file not found: {path}")
        try:
            excel_updated = _apply_excel(path)
            print(f"excel rows updated: {excel_updated}")
        except PermissionError:
            print(f"excel locked (close the file in Excel/IDE): {path}")

    if not args.skip_ideasoft:
        await _assert_new_barcodes_free_on_ideasoft()
        for sku, ok, error in await _apply_ideasoft():
            status = "ok" if ok else f"FAILED {error}"
            print(f"ideasoft {sku}: {status}")


if __name__ == "__main__":
    asyncio.run(main())
