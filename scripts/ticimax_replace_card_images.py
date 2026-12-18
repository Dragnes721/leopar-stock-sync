"""
Replace a Ticimax card's Resimler list (backup → wipe → SaveResim → verify → rollback).

Working path (confirmed on card 3782):
  1) UrunResimYukle with EslestirmeTipi=Id, OncekiResimleriSil=True, and at least one
     WebUrunResim placeholder (empty Resimler is a no-op; binary upload often fails
     ResimFormat, but Onceki still clears the gallery).
  2) SaveResim with URL list (official add-by-URL).

UrunKartiGuncelle + OncekiResimleriSil alone does NOT replace the gallery.
SaveUrun image-only updates have been returning server 500 on this shop.

Example:
  python scripts/ticimax_replace_card_images.py --card-id 3782
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app.config import get_settings
from app.providers.soap_util import as_str, pick, serialize
from app.providers.ticimax import TicimaxProvider
from scripts.ticimax_color_split import (
    _download_bytes,
    _image_urls_from,
    _make_array_string,
    dedupe_images_first_seen,
    select_card,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("replace_card_images")

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "logs" / "color-split"
UA = "Mozilla/5.0 (compatible; leopar-image-replace/1.0)"

# Tiny JPEG — upload usually fails ResimFormat; OncekiResimleriSil still wipes.
_TINY_JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000"
    "ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c"
    "20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432"
    "ffc0000b080001000101011100"
    "ffc400140001000000000000000000000000000008"
    "ffc400141001000000000000000000000000000000"
    "ffda0008010100003f007fffd9"
)


def http_ok(url: str) -> tuple[bool, int | None, str | None]:
    try:
        req = Request(url, method="HEAD", headers={"User-Agent": UA})
        with urlopen(req, timeout=30) as resp:
            return True, getattr(resp, "status", 200), None
    except HTTPError as exc:
        if exc.code in (403, 405):
            try:
                raw = _download_bytes(url)
                return bool(raw), 200, None
            except Exception as exc2:
                return False, None, str(exc2)
        return False, exc.code, str(exc)
    except URLError as exc:
        try:
            raw = _download_bytes(url)
            return bool(raw), 200, None
        except Exception as exc2:
            return False, None, f"{exc}; {exc2}"


async def wipe_gallery(provider: TicimaxProvider, card_id: int) -> Any:
    """Clear all card images. Requires ≥1 WebUrunResim entry for Onceki to apply."""
    urun, _ = provider._require_clients()
    enum_t = urun.get_type(
        "{http://schemas.datacontract.org/2004/07/}WebUrunResimEslestirmeTipi"
    )
    item = provider._make(
        urun,
        "WebUrunResim",
        {
            "UrunKartiID": int(card_id),
            "VaryasyonID": 0,
            "ResimSira": 1,
            "ResimAdi": "wipe-placeholder.jpg",
            "ResimFormat": "jpg",
            "ResimBuyuk": _TINY_JPEG,
        },
    )
    arr = provider._make(urun, "ArrayOfWebUrunResim", {})
    arr.WebUrunResim = [item]
    req = provider._make(
        urun,
        "UrunResimYukleRequest",
        {
            "EslestirmeTipi": enum_t("Id"),
            "OncekiResimleriSil": True,
            "ResimOlmayanlaraResimEkle": False,
            "ResimUploadKey": str(int(card_id)),
            "ResimAyraci": 124,  # ser:char '|'
            "VaryasyonaResimYukle": False,
            "SiraNo": 0,
            "Siratipi": 0,
            "Resimler": arr,
        },
    )
    return await urun.service.UrunResimYukle(provider._uye_kodu(), req)


async def save_resim_urls(
    provider: TicimaxProvider, card_id: int, tedarikci_kodu: str, urls: list[str]
) -> Any:
    urun, _ = provider._require_clients()
    kart = provider._make(
        urun,
        "UrunKarti",
        {
            "ID": int(card_id),
            "TedarikciKodu": tedarikci_kodu or str(card_id),
            "Resimler": _make_array_string(provider, urls),
        },
    )
    cards = provider._make(urun, "ArrayOfUrunKarti", {})
    cards.UrunKarti = [kart]
    return await urun.service.SaveResim(provider._uye_kodu(), cards, "", "")


async def replace_card_images(
    provider: TicimaxProvider,
    card_id: int,
    tedarikci_kodu: str,
    urls: list[str],
) -> dict[str, Any]:
    wipe_raw = await wipe_gallery(provider, card_id)
    mid = _image_urls_from(await select_card(provider, card_id) or {})
    if mid:
        # Retry once — rare cases leave a leftover
        wipe_raw = await wipe_gallery(provider, card_id)
        mid = _image_urls_from(await select_card(provider, card_id) or {})
    if mid:
        raise RuntimeError(f"wipe failed for {card_id}: still {len(mid)} images")
    save_raw = await save_resim_urls(provider, card_id, tedarikci_kodu, urls)
    return {"wipe": serialize(wipe_raw), "save": serialize(save_raw)}


async def process_card(card_id: int) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    provider = TicimaxProvider(get_settings())
    await provider.start()
    report: dict[str, Any] = {
        "card_id": card_id,
        "ok": False,
        "wsdl_flags": {
            "method": "UrunResimYukle(OncekiResimleriSil)+SaveResim",
            "EslestirmeTipi": "Id",
            "ResimAyraci": "ser:char 124 (|)",
            "enum_WebUrunResimEslestirmeTipi": [
                "Id",
                "StokKodu",
                "Barkod",
                "OzelAlan1",
                "OzelAlan2",
                "OzelAlan3",
                "OzelAlan4",
                "OzelAlan5",
                "VaryasyonTedarikciKodu",
            ],
            "note": (
                "OncekiResimleriSil on UrunResimYukle requires ≥1 WebUrunResim; "
                "binary upload may fail ResimFormat but still clears. "
                "SaveResim then adds URL list in order."
            ),
        },
    }
    try:
        card = await select_card(provider, card_id)
        if not card:
            raise RuntimeError(f"SelectUrun empty for {card_id}")
        before = _image_urls_from(card)
        tedarikci = as_str(pick(card, "TedarikciKodu"))
        report["tedarikci_kodu"] = tedarikci
        report["before_urls"] = before
        report["before_count"] = len(before)
        backup_path = OUT_DIR / f"images-{card_id}-backup-{stamp}.json"
        backup_path.write_text(
            json.dumps(
                {
                    "card_id": card_id,
                    "saved_at": datetime.now(timezone.utc).isoformat(),
                    "urls": before,
                    "urun_adi": as_str(pick(card, "UrunAdi")),
                    "tedarikci_kodu": tedarikci,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        report["backup_path"] = str(backup_path)
        logger.info("Backup %s (%s urls) -> %s", card_id, len(before), backup_path)

        dedupe = dedupe_images_first_seen(before, perceptual=True, apply_cover_order=True)
        new_urls = list(dedupe["unique_urls"])
        report["dedupe"] = {
            "unique_count": dedupe["unique_count"],
            "unique_urls": new_urls,
            "dropped_perceptual": dedupe.get("dropped_perceptual"),
            "dropped_sha_count": sum(
                1 for d in dedupe.get("details") or [] if d.get("dropped") == "sha256"
            ),
            "dropped_dhash_count": len(dedupe.get("dropped_perceptual") or []),
            "borderline_duplicates": dedupe.get("borderline_duplicates"),
            "kept_whiteness": [
                {"url": k["url"], "whiteness": k.get("corner_whiteness")}
                for k in dedupe.get("kept") or []
            ],
            "hamming_drop_max": dedupe.get("hamming_drop_max"),
            "cover_whiteness_bucket": dedupe.get("cover_whiteness_bucket"),
        }
        logger.info(
            "Card %s %s→%s urls (drop_dhash=%s drop_sha=%s borderline=%s)",
            card_id,
            len(before),
            len(new_urls),
            len(dedupe.get("dropped_perceptual") or []),
            report["dedupe"]["dropped_sha_count"],
            len(dedupe.get("borderline_duplicates") or []),
        )

        if len(new_urls) == len(before) and new_urls == before:
            report["ok"] = True
            report["note"] = "No change needed (already unique + ordered)"
            report["final_url_order"] = before
            return report

        report["replace"] = await replace_card_images(
            provider, card_id, tedarikci, new_urls
        )

        after_card = await select_card(provider, card_id)
        after = _image_urls_from(after_card or {})
        report["after_urls"] = after
        report["after_count"] = len(after)
        http_checks = []
        all_ok = True
        for u in after:
            ok, status, err = http_ok(u)
            http_checks.append({"url": u, "ok": ok, "status": status, "error": err})
            if not ok:
                all_ok = False
        report["http_checks"] = http_checks

        unique_after = dedupe_images_first_seen(
            after, perceptual=True, apply_cover_order=False
        )
        report["after_unique_count"] = unique_after["unique_count"]

        if len(after) != len(new_urls) or not all_ok or unique_after["unique_count"] != len(
            new_urls
        ):
            report["verify_failed"] = True
            logger.warning("Verify failed; restoring backup for %s", card_id)
            await replace_card_images(provider, card_id, tedarikci, before)
            report["restored_urls"] = _image_urls_from(
                await select_card(provider, card_id) or {}
            )
            report["ok"] = False
            raise RuntimeError(
                f"Verify failed for {card_id}: after={len(after)} expected={len(new_urls)} "
                f"unique={unique_after['unique_count']} http_ok={all_ok}; restored backup"
            )

        report["ok"] = True
        report["final_url_order"] = after
        return report
    finally:
        out = OUT_DIR / f"images-{card_id}-result-{stamp}.json"
        out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        report["result_path"] = str(out)
        logger.info("Wrote %s ok=%s", out, report.get("ok"))
        await provider.aclose()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--card-id", type=int, required=True)
    args = p.parse_args()
    report = asyncio.run(process_card(args.card_id))
    print(
        json.dumps(
            {
                "ok": report.get("ok"),
                "card_id": report.get("card_id"),
                "before_count": report.get("before_count"),
                "after_count": report.get("after_count"),
                "final_url_order": report.get("final_url_order")
                or report.get("after_urls"),
                "dedupe": {
                    "unique_count": (report.get("dedupe") or {}).get("unique_count"),
                    "dropped_dhash_count": (report.get("dedupe") or {}).get(
                        "dropped_dhash_count"
                    ),
                    "dropped_sha_count": (report.get("dedupe") or {}).get(
                        "dropped_sha_count"
                    ),
                    "borderline_duplicates": (report.get("dedupe") or {}).get(
                        "borderline_duplicates"
                    ),
                    "kept_whiteness": (report.get("dedupe") or {}).get("kept_whiteness"),
                },
                "backup_path": report.get("backup_path"),
                "result_path": report.get("result_path"),
                "wsdl_flags": report.get("wsdl_flags"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not report.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
