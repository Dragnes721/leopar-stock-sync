"""
Rollback CRL1004 color-split pilot:
- OLD- prefix barcodes on pilot cards (avoid unique-barcode clash)
- Restore card 3730 Aktif=True, original barcodes + StokAdedi from backup
- Passivate pilot cards listed in logs/crl1004-pilot-result.json
Does NOT delete cards (DeleteUrun unavailable). Never sends sale/list prices.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from app.config import get_settings
from app.providers.soap_util import as_str, pick
from app.providers.ticimax import TicimaxProvider
from scripts.ticimax_color_split import select_vars

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("crl1004_rollback")

ROOT = Path(__file__).resolve().parents[1]
BACKUP_VARS = ROOT / "logs" / "crl1004-pilot-backup" / "variations-3730.json"
RESULT = ROOT / "logs" / "crl1004-pilot-result.json"
OLD_CARD_ID = 3730


async def _set_barcode(provider: TicimaxProvider, variation_id: int, barcode: str) -> None:
    urun, _ = provider._require_clients()
    varyasyon = provider._make(urun, "Varyasyon", {"ID": int(variation_id), "Barkod": barcode})
    ayar = provider._make(urun, "VaryasyonAyar", {})
    for name in dir(ayar):
        if name.endswith("Guncelle") or name.endswith("Update"):
            try:
                setattr(ayar, name, False)
            except Exception:
                pass
    ayar.BarkodGuncelle = True
    await urun.service.VaryasyonGuncelle(provider._uye_kodu(), varyasyon, ayar)


async def _set_stock(provider: TicimaxProvider, variation_id: int, qty: float) -> None:
    """Quantity-only update — never touch SatisFiyati / IndirimliFiyati."""
    urun, _ = provider._require_clients()
    varyasyon = provider._make(
        urun,
        "Varyasyon",
        {"ID": int(variation_id), "StokAdedi": float(max(0.0, qty))},
    )
    ayar = provider._make(urun, "VaryasyonAyar", {})
    for name in dir(ayar):
        if name.endswith("Guncelle") or name.endswith("Update"):
            try:
                setattr(ayar, name, False)
            except Exception:
                pass
    ayar.StokAdediGuncelle = True
    await urun.service.VaryasyonGuncelle(provider._uye_kodu(), varyasyon, ayar)


async def _set_card_active(provider: TicimaxProvider, card_id: int, active: bool) -> None:
    urun, _ = provider._require_clients()
    kart = provider._make(urun, "UrunKarti", {"ID": int(card_id), "Aktif": bool(active)})
    ayar = provider._make(urun, "UrunKartiAyar", {})
    for name in dir(ayar):
        if name.endswith("Guncelle"):
            try:
                setattr(ayar, name, False)
            except Exception:
                pass
    ayar.AktifGuncelle = True
    await urun.service.UrunKartiGuncelle(provider._uye_kodu(), kart, ayar)


async def main() -> None:
    backup_vars = json.loads(BACKUP_VARS.read_text(encoding="utf-8"))
    pilot_ids: list[int] = []
    if RESULT.is_file():
        data = json.loads(RESULT.read_text(encoding="utf-8"))
        pilot_ids = [int(c["id"]) for c in data.get("new_cards", []) if c.get("id")]

    provider = TicimaxProvider(get_settings())
    await provider.start()
    try:
        # 1) Free barcodes on pilot cards first
        for cid in pilot_ids:
            vars_ = await select_vars(provider, cid)
            for v in vars_:
                vid = int(pick(v, "ID") or 0)
                bc = as_str(pick(v, "Barkod"))
                if not vid or not bc:
                    continue
                if bc.upper().startswith("OLD-"):
                    continue
                new_bc = f"OLD-{bc}"
                await _set_barcode(provider, vid, new_bc)
                await _set_stock(provider, vid, 0.0)
                logger.info("Pilot %s var=%s %s -> %s stock=0", cid, vid, bc, new_bc)

        # 2) Restore barcodes + stock on old card
        logger.info("Restoring barcodes+stock on card %s", OLD_CARD_ID)
        for v in backup_vars:
            vid = int(pick(v, "ID"))
            bc = as_str(pick(v, "Barkod"))
            qty = float(pick(v, "StokAdedi") or 0)
            await _set_barcode(provider, vid, bc)
            await _set_stock(provider, vid, qty)
            logger.info("Restored var=%s barcode=%s stock=%s", vid, bc, qty)

        await _set_card_active(provider, OLD_CARD_ID, True)
        logger.info("Card %s Aktif=True", OLD_CARD_ID)

        for cid in pilot_ids:
            await _set_card_active(provider, cid, False)
            logger.info("Passivated pilot card %s", cid)
        logger.info("Rollback complete. Pilot cards left passive (no DeleteUrun).")
    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
