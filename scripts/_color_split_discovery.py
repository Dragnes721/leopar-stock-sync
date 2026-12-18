"""Read-only discovery for multi-color card split feasibility. No writes."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.providers.soap_util import as_list, as_str, element_names, find_xsd_type, pick, serialize
from app.providers.ticimax import TicimaxProvider

OUT = Path("logs/color-split-discovery.json")
KEYWORDS = re.compile(
    r"save|ekle|ilgili|benzer|kombin|resim|sil|pasif|aktif|urun|varyasyon|bagla|bağla",
    re.I,
)


def _summarize_resimler(resimler: Any) -> dict[str, Any]:
    items = as_list(resimler, "string", "UrunResim", "Resim")
    urls: list[str] = []
    sample_shapes: list[Any] = []
    for item in items[:20]:
        if isinstance(item, dict):
            if len(sample_shapes) < 3:
                sample_shapes.append({k: type(v).__name__ for k, v in item.items()})
            url = as_str(pick(item, "Url", "ResimUrl", "Link", "ResimAdresi", "string"))
            if url:
                urls.append(url)
        else:
            url = as_str(item)
            if url:
                urls.append(url)
    return {
        "count": len(items),
        "http_urls": len([u for u in urls if u.startswith("http")]),
        "url_samples": urls[:8],
        "dict_shapes": sample_shapes,
    }


def _keys_with_resim(obj: Any, prefix: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if re.search(r"resim|image|foto|photo", str(k), re.I):
                hits.append(path)
            hits.extend(_keys_with_resim(v, path))
    elif isinstance(obj, list):
        for i, item in enumerate(obj[:5]):
            hits.extend(_keys_with_resim(item, f"{prefix}[{i}]"))
    return hits


async def _select_card(provider: TicimaxProvider, card_id: int) -> dict[str, Any] | None:
    urun, _ = provider._require_clients()
    filtre = provider._make(
        urun,
        "UrunFiltre",
        {
            "Aktif": -1,
            "Firsat": -1,
            "Indirimli": -1,
            "Vitrin": -1,
            "KategoriID": 0,
            "MarkaID": 0,
            "UrunKartiID": int(card_id),
            "TedarikciID": 0,
        },
    )
    rows = await provider._paged(
        urun,
        "SelectUrun",
        filtre=filtre,
        sayfalama_type="UrunSayfalama",
        page_start=0,
        page_size=20,
        unwrap=("UrunKarti",),
        max_records=5,
    )
    for row in rows:
        if int(pick(row, "ID", "Id") or 0) == card_id:
            return serialize(row)
    return serialize(rows[0]) if rows else None


async def _select_vars(provider: TicimaxProvider, card_id: int) -> list[dict[str, Any]]:
    urun, _ = provider._require_clients()
    filtre = provider._make(
        urun,
        "VaryasyonFiltre",
        {
            "Aktif": -1,
            "Barkod": "",
            "StokKodu": "",
            "UrunID": -1,
            "UrunKartiID": int(card_id),
        },
    )
    rows = await provider._paged(
        urun,
        "SelectVaryasyon",
        filtre=filtre,
        sayfalama_type="UrunSayfalama",
        page_start=0,
        page_size=100,
        unwrap=("Varyasyon",),
        max_records=200,
    )
    return [serialize(row) for row in rows]


def _op_detail(provider: TicimaxProvider, name: str) -> dict[str, Any]:
    urun, _ = provider._require_clients()
    report = {"name": name, "input_parts": [], "related_types": {}}
    services = getattr(getattr(urun, "wsdl", None), "services", {}) or {}
    for service in services.values():
        ports = getattr(service, "ports", {}) or {}
        for port in ports.values():
            ops = getattr(getattr(port, "binding", None), "_operations", {}) or {}
            op = ops.get(name)
            if op is None:
                continue
            body = getattr(getattr(op, "input", None), "body", None)
            parts = getattr(body, "parts", []) or []
            if isinstance(parts, dict):
                parts = list(parts.values())
            for part in parts:
                element = getattr(part, "element", None)
                type_ = getattr(part, "type", None) or getattr(element, "type", None)
                part_name = getattr(part, "name", None) or getattr(element, "name", "")
                fields = sorted(element_names(type_)) if type_ is not None else []
                report["input_parts"].append({"part": part_name, "fields": fields})
                type_name = getattr(type_, "name", None)
                if type_name and type_name not in {"String", "Int32", "Boolean", "Double"}:
                    try:
                        report["related_types"][type_name] = sorted(
                            element_names(find_xsd_type(urun, type_name))
                        )
                    except Exception:
                        pass
    return report


async def main() -> None:
    settings = get_settings()
    provider = TicimaxProvider(settings)
    await provider.start()
    try:
        urun, _ = provider._require_clients()
        all_ops = sorted(provider._urun_ops)
        interesting = [n for n in all_ops if KEYWORDS.search(n)]
        # Explicit buckets for the report
        save_like = [
            n
            for n in all_ops
            if re.search(r"Save|Ekle|Insert|Update|Guncelle|Güncelle", n, re.I)
        ]
        related_like = [
            n
            for n in all_ops
            if re.search(r"Ilgili|İlgili|Benzer|Kombin|Bagla|Cross|Related", n, re.I)
        ]
        delete_like = [
            n
            for n in all_ops
            if re.search(r"Sil|Delete|Remove|Pasif|Aktif", n, re.I)
        ]
        detail_names = sorted(
            set(
                related_like
                + [n for n in save_like if re.search(r"Urun|Resim|Varyasyon|Ilgili|Benzer|Kombin", n, re.I)]
                + [n for n in delete_like if re.search(r"Urun|Varyasyon|Resim|Sil|Aktif|Pasif", n, re.I)]
            )
        )
        op_details = [_op_detail(provider, name) for name in detail_names]

        # XSD types that look related even if no dedicated op
        type_hits = []
        types = getattr(getattr(urun, "wsdl", None), "types", None)
        catalog = list(getattr(types, "types", []) or []) if types is not None else []
        for t in catalog:
            name = getattr(t, "name", "") or ""
            if re.search(r"Ilgili|Benzer|Kombin|Resim|UrunKarti|Varyasyon", name, re.I):
                type_hits.append({"type": name, "fields": sorted(element_names(t))[:40]})

        samples = {}
        for label, card_id in (("CRL1004", 3730), ("CRL1005", 3681)):
            card = await _select_card(provider, card_id)
            vars_ = await _select_vars(provider, card_id)
            var_summaries = []
            for row in vars_:
                var_summaries.append(
                    {
                        "id": pick(row, "ID", "Id"),
                        "barkod": as_str(pick(row, "Barkod")),
                        "stok_kodu": as_str(pick(row, "StokKodu")),
                        "aktif": pick(row, "Aktif"),
                        "stok": pick(row, "StokAdedi"),
                        "ozellik_keys": list((pick(row, "Ozellikler") or {}).keys())
                        if isinstance(pick(row, "Ozellikler"), dict)
                        else type(pick(row, "Ozellikler")).__name__,
                        "resim_keys": _keys_with_resim(row),
                        "resimler": _summarize_resimler(pick(row, "Resimler", "VaryasyonResim", "Resim")),
                        "top_level_keys": sorted(row.keys()) if isinstance(row, dict) else [],
                    }
                )
            samples[label] = {
                "card_id": card_id,
                "card_found": card is not None,
                "card_top_level_keys": sorted(card.keys()) if isinstance(card, dict) else [],
                "card_resim_keys": _keys_with_resim(card) if card else [],
                "card_resimler": _summarize_resimler(pick(card, "Resimler")) if card else None,
                "nested_varyasyonlar_count": len(
                    as_list(pick(card, "Varyasyonlar", "Varyasyon"), "Varyasyon")
                )
                if card
                else 0,
                "select_varyasyon_count": len(vars_),
                "variations": var_summaries,
                # Keep a compact raw card dump for Resimler only
                "raw_card_resimler": serialize(pick(card, "Resimler")) if card else None,
                "raw_first_variation_resim_slice": {
                    k: vars_[0].get(k)
                    for k in (vars_[0] or {})
                    if re.search(r"resim|image|foto", k, re.I)
                }
                if vars_
                else {},
            }

        report = {
            "urun_ops_total": len(all_ops),
            "interesting_ops": interesting,
            "buckets": {
                "save_update_like": save_like,
                "related_product_like": related_like,
                "delete_or_active_like": delete_like,
            },
            "operation_details": op_details,
            "related_xsd_types": type_hits[:80],
            "samples": samples,
        }
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"wrote {OUT}")
        print("related_ops", related_like)
        print("save_like_count", len(save_like))
        print("delete_like", delete_like)
        for label, data in samples.items():
            print(
                label,
                "vars",
                data["select_varyasyon_count"],
                "card_resimler",
                data["card_resimler"],
                "var_resim_key_hits",
                sorted({k for v in data["variations"] for k in v["resim_keys"]}),
            )
    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
