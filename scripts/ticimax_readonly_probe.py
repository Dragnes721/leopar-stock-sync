"""Salt-okunur Ticimax WSDL + SelectUrun/SelectVaryasyon örneği. Stok yazmaz."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.providers.ticimax import TicimaxProvider, dump_variation_probe


def _print(title: str, payload: object) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


async def main() -> int:
    parser = argparse.ArgumentParser(description="Ticimax read-only SOAP probe")
    parser.add_argument("--limit", type=int, default=2)
    args = parser.parse_args()

    settings = get_settings()
    if not settings.ticimax_enabled:
        print(
            "TICIMAX_DOMAIN ve TICIMAX_UYE_KODU .env içinde boş. "
            "Canlı WSDL için bunları doldur; UyeKodu commit edilmez."
        )
        return 2

    provider = TicimaxProvider(settings)
    try:
        await provider.start()
        report = provider.wsdl_report()
        urun_names = [row["name"] for row in report["urun_operations"]]
        siparis_names = [row["name"] for row in report["siparis_operations"]]
        required = {
            "SelectUrun": urun_names,
            "SelectVaryasyon": urun_names,
            "VaryasyonGuncelle": urun_names,
            "SelectSiparis": siparis_names,
            "SetSiparisAktarildi": siparis_names,
        }
        missing = [name for name, names in required.items() if name not in names]
        _print(
            "WSDL",
            {
                "urun_url": report["urun_url"],
                "siparis_url": report["siparis_url"],
                "urun_operations": urun_names,
                "siparis_operations": siparis_names,
                "required_missing": missing,
            },
        )
        if missing:
            return 1

        cards = await provider.probe_raw_product_cards(limit=args.limit)
        _print(
            "SelectUrun raw",
            [
                {
                    "id": card.get("ID"),
                    "urun_adi": card.get("UrunAdi"),
                    "tedarikci_kodu": card.get("TedarikciKodu"),
                    "ana_kategori": card.get("AnaKategori"),
                    "keys": sorted(card.keys()),
                    "varyasyon_count": len(card.get("Varyasyonlar") or card.get("Varyasyon") or [])
                    if isinstance(card.get("Varyasyonlar") or card.get("Varyasyon"), list)
                    else card.get("Varyasyonlar") or card.get("Varyasyon"),
                }
                for card in cards
            ],
        )
        mapped_cards = await provider._list_product_cards(max_records=args.limit)
        _print("SelectUrun DTO", [item.model_dump(mode="json") for item in mapped_cards])

        variations = await provider.probe_raw_variations(limit=args.limit)
        _print("SelectVaryasyon raw/parse", [dump_variation_probe(row) for row in variations])
        mapped_vars = await provider._list_variations(max_records=args.limit)
        _print("SelectVaryasyon DTO", [item.model_dump(mode="json") for item in mapped_vars])
        return 0
    finally:
        await provider.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
