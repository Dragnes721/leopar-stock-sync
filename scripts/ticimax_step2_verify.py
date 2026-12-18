"""Adım 2 doğrulama: KDV/fiyat, SelectSiparis filtre, tek barkod stok diff. .env commit etme."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lxml import etree
from zeep.helpers import serialize_object
from zeep.plugins import HistoryPlugin

from app.config import get_settings
from app.providers.soap_util import as_money, fill_type, find_xsd_type, pick, serialize
from app.providers.ticimax import TicimaxProvider

BARCODE = "1351821122257"
VOLATILE = {"StokGuncellemeTarihi", "UpdateKey", "TahminiTeslimSuresiTarih"}


def dump(title: str, payload: object) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def last_envelope(history: HistoryPlugin) -> str:
    if not history.last_sent:
        return ""
    envelope = history.last_sent.get("envelope")
    if envelope is None:
        return ""
    text = etree.tostring(envelope, pretty_print=True, encoding="unicode")
    return text.replace(get_settings().ticimax_uye_kodu, "***")


def flatten_diff(before: dict[str, Any], after: dict[str, Any], prefix: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    keys = sorted(set(before) | set(after))
    for key in keys:
        path = f"{prefix}.{key}" if prefix else key
        left, right = before.get(key), after.get(key)
        if isinstance(left, dict) and isinstance(right, dict):
            rows.extend(flatten_diff(left, right, path))
            continue
        if left != right:
            rows.append({"field": path, "before": left, "after": right})
    return rows


async def kdv_probe(provider: TicimaxProvider) -> dict[str, Any]:
    rows = await provider.probe_raw_variations(limit=1, barcode=BARCODE)
    if not rows:
        raise RuntimeError(f"variation not found: {BARCODE}")
    raw = rows[0]
    dto = provider._map_variation(raw)
    return {
        "barcode": BARCODE,
        "raw": {
            "KdvDahil": pick(raw, "KdvDahil"),
            "KdvOrani": pick(raw, "KdvOrani"),
            "SatisFiyati": pick(raw, "SatisFiyati"),
            "IndirimliFiyati": pick(raw, "IndirimliFiyati"),
            "SatisBirimFiyati": pick(raw, "SatisBirimFiyati"),
            "IndirimliBirimFiyati": pick(raw, "IndirimliBirimFiyati"),
            "PiyasaFiyati": pick(raw, "PiyasaFiyati"),
        },
        "dto": None if dto is None else dto.model_dump(mode="python"),
        "dto_types": None
        if dto is None
        else {
            "list_price": f"{type(dto.list_price).__name__}:{dto.list_price}",
            "sale_price": None
            if dto.sale_price is None
            else f"{type(dto.sale_price).__name__}:{dto.sale_price}",
            "tax_rate": dto.tax_rate,
            "tax_included": dto.tax_included,
        },
        "as_money_satis": str(as_money(pick(raw, "SatisFiyati"))),
    }


async def siparis_probe(provider: TicimaxProvider) -> dict[str, Any]:
    _urun, siparis = provider._require_clients()
    filtre_type = find_xsd_type(siparis, "WebSiparisFiltre")
    empty = serialize_object(filtre_type(), dict)
    sent = fill_type(
        filtre_type,
        {"EntegrasyonAktarildi": -1, "UrunGetir": True},
    )
    sent_dump = serialize_object(sent, dict)
    history = HistoryPlugin()
    siparis.plugins.append(history)
    result: dict[str, Any] = {
        "empty_filter_defaults": empty,
        "sent_filter": sent_dump,
        "sent_tedarikci_id": sent_dump.get("TedarikciID") if isinstance(sent_dump, dict) else None,
        "envelope": "",
        "error": None,
        "row_count": None,
    }
    sayfa = fill_type(
        find_xsd_type(siparis, "WebSiparisSayfalama"),
        {"BaslangicIndex": 0, "KayitSayisi": 1, "SiralamaDegeri": "ID", "SiralamaYonu": "DESC"},
    )
    try:
        raw = await siparis.service.SelectSiparis(provider._uye_kodu(), sent, sayfa)
        result["row_count"] = 0 if raw is None else len(raw) if isinstance(raw, list) else 1
        result["sample_type"] = type(raw).__name__
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["envelope"] = last_envelope(history)
    if history in siparis.plugins:
        siparis.plugins.remove(history)
    return result


async def stock_diff(provider: TicimaxProvider) -> dict[str, Any]:
    before_rows = await provider.probe_raw_variations(limit=1, barcode=BARCODE)
    before = before_rows[0]
    variation_id = int(before["ID"])
    before_stock = before.get("StokAdedi")
    await provider.push_stock(BARCODE, 1, variation_id=variation_id)
    after_rows = await provider.probe_raw_variations(limit=1, barcode=BARCODE)
    after = after_rows[0]
    await provider.push_stock(BARCODE, 0, variation_id=variation_id)
    restored_rows = await provider.probe_raw_variations(limit=1, barcode=BARCODE)
    restored = restored_rows[0]
    before_s, after_s, restored_s = serialize(before), serialize(after), serialize(restored)
    return {
        "variation_id": variation_id,
        "stocks": {
            "before": before_stock,
            "after_set_1": after.get("StokAdedi"),
            "restored": restored.get("StokAdedi"),
        },
        "diff_before_vs_after_1": flatten_diff(before_s, after_s),
        "diff_non_volatile_excluding_stock": [
            row
            for row in flatten_diff(before_s, after_s)
            if row["field"].split(".")[0] not in VOLATILE | {"StokAdedi"}
        ],
        "restored_ok": restored.get("StokAdedi") == before_stock,
        "diff_before_vs_restored": [
            row
            for row in flatten_diff(before_s, restored_s)
            if row["field"].split(".")[0] not in VOLATILE
        ],
    }


async def main() -> int:
    settings = get_settings()
    if not settings.ticimax_enabled:
        print("TICIMAX_DOMAIN / TICIMAX_UYE_KODU missing")
        return 2
    provider = TicimaxProvider(settings)
    await provider.start()
    try:
        dump("1 KDV/fiyat", await kdv_probe(provider))
        dump("2 SelectSiparis filtre", await siparis_probe(provider))
        dump("3 VaryasyonGuncelle diff", await stock_diff(provider))
        return 0
    finally:
        await provider.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
