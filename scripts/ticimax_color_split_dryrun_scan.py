"""
Read-only scan of remaining active multi-color Ticimax cards.

Does NOT write to Ticimax or POS.

  python scripts/ticimax_color_split_dryrun_scan.py            # full (incl. dHash)
  python scripts/ticimax_color_split_dryrun_scan.py --no-images  # structure only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.database import async_session_factory
from app.models import Product
from app.providers.soap_util import as_str, pick
from app.providers.ticimax import TicimaxProvider
from scripts.ticimax_color_split import (
    _ascii_slug,
    _color_of,
    _image_urls_from,
    _model_code,
    dedupe_images_first_seen,
    select_card,
    select_vars,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("color_split_dryrun_scan")

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "logs" / "color-split"

# Already split pilots (old parents + new color cards) — exclude from "remaining"
ALREADY_SPLIT_OLD = {3730, 3681}
ALREADY_SPLIT_NEW = {3778, 3779, 3780, 3781, 3782, 3783}


async def main(*, scan_images: bool = True) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    provider = TicimaxProvider(get_settings())
    await provider.start()
    report: dict = {
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "scan_images": scan_images,
        "cards": [],
        "summary": {},
    }
    try:
        cards = await provider.list_product_cards(page_size=100)
        active = [c for c in cards if c.active]
        logger.info("Active cards from SelectUrun list: %s", len(active))

        multi = []
        ambiguous_color = []
        zero_image_colors = []
        borderline_all = []
        dual_barcode_suspects = []
        known_dual_sku_risk = []  # BLK1010 / CRL1001 style name flags

        for c in active:
            if c.external_id in ALREADY_SPLIT_OLD or c.external_id in ALREADY_SPLIT_NEW:
                continue
            vs = await select_vars(provider, c.external_id)
            by_color: dict[str, list] = defaultdict(list)
            for v in vs:
                by_color[_color_of(v) or ""].append(v)
            colors = sorted(k for k in by_color if k)
            empty_color_vars = len(by_color.get("", []))
            if len(colors) < 2:
                continue

            model = ""
            raw = await select_card(provider, c.external_id)
            if raw:
                model = _model_code(raw)

            color_blocks = []
            for color in colors:
                vars_c = by_color[color]
                urls: list[str] = []
                for v in vars_c:
                    for u in _image_urls_from(v):
                        if u not in urls:
                            urls.append(u)
                if scan_images and urls:
                    try:
                        dedupe = dedupe_images_first_seen(
                            urls, perceptual=True, apply_cover_order=True
                        )
                    except Exception as exc:
                        dedupe = {
                            "unique_count": 0,
                            "error": str(exc),
                            "borderline_duplicates": [],
                            "dropped_perceptual": [],
                            "unique_urls": [],
                        }
                else:
                    dedupe = {
                        "unique_count": len(urls),
                        "borderline_duplicates": [],
                        "dropped_perceptual": [],
                        "unique_urls": urls,
                        "skipped_download": not scan_images,
                    }
                block = {
                    "color": color,
                    "slug": _ascii_slug(color),
                    "var_count": len(vars_c),
                    "stock": sum(float(pick(v, "StokAdedi") or 0) for v in vars_c),
                    "source_urls": len(urls),
                    "unique_images": dedupe.get("unique_count", 0),
                    "borderline": dedupe.get("borderline_duplicates") or [],
                    "dropped_dhash": len(dedupe.get("dropped_perceptual") or []),
                }
                color_blocks.append(block)
                if block["source_urls"] == 0 or block["unique_images"] == 0:
                    zero_image_colors.append(
                        {
                            "card_id": c.external_id,
                            "sku": c.sku,
                            "color": color,
                            "source_urls": block["source_urls"],
                            "unique_images": block["unique_images"],
                        }
                    )
                for b in block["borderline"]:
                    borderline_all.append(
                        {
                            "card_id": c.external_id,
                            "sku": c.sku,
                            "color": color,
                            **b,
                        }
                    )

            # Ambiguous / empty color name
            if empty_color_vars or any(not (col or "").strip() for col in colors):
                ambiguous_color.append(
                    {
                        "card_id": c.external_id,
                        "sku": c.sku,
                        "empty_color_vars": empty_color_vars,
                        "colors": colors,
                    }
                )
            # Very short / numeric-looking color labels
            weird = [col for col in colors if len(col.strip()) < 2 or col.strip().isdigit()]
            if weird:
                ambiguous_color.append(
                    {
                        "card_id": c.external_id,
                        "sku": c.sku,
                        "weird_colors": weird,
                        "colors": colors,
                    }
                )

            # Dual barcode risk: same barcode appears twice on one card
            barcodes = [as_str(pick(v, "Barkod")) for v in vs if as_str(pick(v, "Barkod"))]
            dup_bc = [b for b, n in Counter(barcodes).items() if n > 1]
            if dup_bc:
                dual_barcode_suspects.append(
                    {
                        "card_id": c.external_id,
                        "sku": c.sku,
                        "duplicate_barcodes_on_card": dup_bc,
                    }
                )

            # Historical dual-barcode family names (BLK1010 / CRL1001 style)
            sku_u = (c.sku or "").upper()
            name_u = (c.name or "").upper()
            if any(x in sku_u or x in name_u for x in ("BLK1010", "CRL1001")):
                known_dual_sku_risk.append(
                    {
                        "card_id": c.external_id,
                        "sku": c.sku,
                        "name": c.name,
                        "n_colors": len(colors),
                        "n_vars": len(vs),
                        "colors": colors,
                    }
                )

            entry = {
                "card_id": c.external_id,
                "sku": c.sku,
                "name": c.name,
                "model": model,
                "n_colors": len(colors),
                "colors": colors,
                "n_vars": len(vs),
                "total_stock": sum(float(pick(v, "StokAdedi") or 0) for v in vs),
                "color_blocks": color_blocks,
            }
            multi.append(entry)
            logger.info(
                "MULTI %s %s colors=%s vars=%s",
                c.external_id,
                c.sku,
                len(colors),
                len(vs),
            )

        # Local DB multi-color estimate (products with >1 distinct variant.color)
        async with async_session_factory() as db:
            products = list((await db.execute(select(Product))).scalars())
            from app.models import Variant

            local_multi = []
            for p in products:
                if not p.is_active:
                    continue
                vs = list(
                    (
                        await db.execute(
                            select(Variant).where(Variant.product_id == p.id)
                        )
                    ).scalars()
                )
                live = [v for v in vs if not str(v.barcode).upper().startswith("OLD-")]
                cols = {(v.color or "").strip() for v in live if (v.color or "").strip()}
                if len(cols) >= 2:
                    local_multi.append(
                        {
                            "product_id": p.id,
                            "stock_code": p.stock_code,
                            "card_id": p.ticimax_product_card_id,
                            "colors": sorted(cols),
                            "n_colors": len(cols),
                            "n_vars": len(live),
                        }
                    )

        already_done_new = [
            c.external_id
            for c in cards
            if c.external_id in ALREADY_SPLIT_NEW and c.active
        ]
        report["cards"] = multi
        report["summary"] = {
            "ticimax_active_cards_total": len(active),
            "ticimax_active_multicolor_remaining": len(multi),
            "ticimax_active_multicolor_remaining_by_colors": dict(
                Counter(e["n_colors"] for e in multi)
            ),
            "already_split_new_active_ids": already_done_new,
            "already_split_old_excluded": sorted(ALREADY_SPLIT_OLD),
            "zero_image_colors": zero_image_colors,
            "borderline_duplicates_count": len(borderline_all),
            "borderline_duplicates_sample": borderline_all[:30],
            "ambiguous_or_empty_color": ambiguous_color,
            "dual_barcode_on_same_card": dual_barcode_suspects,
            "known_dual_sku_name_risk": known_dual_sku_risk,
            "local_db_active_multicolor_products": len(local_multi),
            "local_db_multicolor_sample": local_multi[:40],
            "scan_images": scan_images,
            "count_gap_note": (
                "Local multi-color product count vs Ticimax remaining multi-color cards "
                "often diverge: local may still hold pre-split parents, split children as "
                "separate products, or inactive leftovers; Ticimax count here excludes "
                f"already-split old {sorted(ALREADY_SPLIT_OLD)} and new {sorted(ALREADY_SPLIT_NEW)}."
            ),
        }
        # Compare local vs Ticimax remaining (user previously saw ~118 vs ~116)
        local_card_ids = {
            x["card_id"] for x in local_multi if x.get("card_id") is not None
        }
        ticimax_ids = {e["card_id"] for e in multi}
        report["summary"]["gap_118_vs_116"] = {
            "local_multicolor_products": len(local_multi),
            "ticimax_remaining_multicolor_cards": len(multi),
            "delta_local_minus_ticimax": len(local_multi) - len(multi),
            "local_card_ids_not_in_ticimax_remaining": sorted(
                local_card_ids - ticimax_ids
            )[:40],
            "ticimax_remaining_not_in_local_card_ids": sorted(
                ticimax_ids - local_card_ids
            )[:40],
            "explanation": (
                "Delta usually = split children still multi in local color field, "
                "inactive/OLD parents, or card_id remap lag. "
                f"Measured: local={len(local_multi)} ticimax_remaining={len(multi)}."
            ),
        }
    finally:
        await provider.aclose()

    tag = "full" if scan_images else "structure"
    path = (
        OUT_DIR
        / f"remaining-multicolor-dryrun-{tag}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("Wrote", path)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--no-images",
        action="store_true",
        help="Skip dHash downloads (structure / Renk / barcode risks only)",
    )
    args = ap.parse_args()
    asyncio.run(main(scan_images=not args.no_images))
