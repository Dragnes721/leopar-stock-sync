"""
CRL1004 (card 3730) isolated Ticimax color-split pilot.
Does NOT touch POS / ticimax_pull. Writes only to Ticimax SOAP.
"""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.providers.soap_util import as_list, as_str, pick, serialize
from app.providers.ticimax import TicimaxProvider

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("crl1004_pilot")

ROOT = Path(__file__).resolve().parents[1]
BACKUP_DIR = ROOT / "logs" / "crl1004-pilot-backup"
DRYRUN = ROOT / "logs" / "crl1004-pilot-dryrun.json"
RESULT = ROOT / "logs" / "crl1004-pilot-result.json"
SITE = "https://leoparbybronzeface.ticimaxeticaret.com"

OLD_CARD_ID = 3730


def _color_of(v: dict) -> str:
    for oz in as_list(pick(v, "Ozellikler"), "VaryasyonOzellik"):
        if isinstance(oz, dict) and "renk" in as_str(pick(oz, "Tanim", "Ad")).lower():
            return as_str(pick(oz, "Deger"))
    return ""


def _size_of(v: dict) -> str:
    for oz in as_list(pick(v, "Ozellikler"), "VaryasyonOzellik"):
        if isinstance(oz, dict) and any(
            x in as_str(pick(oz, "Tanim", "Ad")).lower() for x in ("numara", "beden", "size")
        ):
            return as_str(pick(oz, "Deger"))
    return ""


def _verify_backups() -> tuple[dict, list[dict]]:
    card_path = BACKUP_DIR / "card-3730.json"
    vars_path = BACKUP_DIR / "variations-3730.json"
    assert card_path.is_file() and card_path.stat().st_size > 1000, f"missing {card_path}"
    assert vars_path.is_file() and vars_path.stat().st_size > 1000, f"missing {vars_path}"
    card = json.loads(card_path.read_text(encoding="utf-8"))
    vars_ = json.loads(vars_path.read_text(encoding="utf-8"))
    assert int(card.get("ID") or 0) == OLD_CARD_ID
    assert len(vars_) == 12
    for v in vars_:
        assert as_str(pick(v, "Barkod")), "backup variation missing barcode"
    logger.info("Backups OK card=%s vars=%s", card["ID"], len(vars_))
    return card, vars_


def _make_array_string(provider: TicimaxProvider, urls: list[str]):
    urun, _ = provider._require_clients()
    arr = provider._make(urun, "ArrayOfstring", {})
    arr.string = list(urls)
    return arr


def _make_array_int(provider: TicimaxProvider, values: list[int]):
    urun, _ = provider._require_clients()
    arr = provider._make(urun, "ArrayOfint", {})
    arr.int = [int(x) for x in values]
    return arr


def _make_ozellikler(provider: TicimaxProvider, source_var: dict):
    urun, _ = provider._require_clients()
    items = []
    for oz in as_list(pick(source_var, "Ozellikler"), "VaryasyonOzellik"):
        if not isinstance(oz, dict):
            continue
        items.append(
            provider._make(
                urun,
                "VaryasyonOzellik",
                {
                    "Deger": as_str(pick(oz, "Deger")),
                    "EkSecenekId": pick(oz, "EkSecenekId"),
                    "EkSecenekTipiId": pick(oz, "EkSecenekTipiId"),
                    "RenkKodu": pick(oz, "RenkKodu"),
                    "Tanim": as_str(pick(oz, "Tanim")),
                    "Tur": as_str(pick(oz, "Tur")) or "Diger",
                    "XmlKod": pick(oz, "XmlKod"),
                },
            )
        )
    arr = provider._make(urun, "ArrayOfVaryasyonOzellik", {})
    arr.VaryasyonOzellik = items
    return arr


def _build_variation(
    provider: TicimaxProvider,
    *,
    source_var: dict,
    stock_code_card: str,
    empty_resimler: Any,
):
    urun, _ = provider._require_clients()
    size = _size_of(source_var) or "x"
    return provider._make(
        urun,
        "Varyasyon",
        {
            "ID": 0,
            "UrunKartiID": 0,
            "Aktif": True,
            "Barkod": as_str(pick(source_var, "Barkod")),
            "StokKodu": f"{stock_code_card}-{size}",
            "TedarikciKodu": f"{stock_code_card}-{size}",
            "StokAdedi": float(pick(source_var, "StokAdedi") or 0),
            "AlisFiyati": pick(source_var, "AlisFiyati"),
            "SatisFiyati": pick(source_var, "SatisFiyati"),
            "IndirimliFiyati": pick(source_var, "IndirimliFiyati"),
            "PiyasaFiyati": pick(source_var, "PiyasaFiyati"),
            "KdvOrani": pick(source_var, "KdvOrani"),
            "KdvDahil": pick(source_var, "KdvDahil"),
            "ParaBirimiID": pick(source_var, "ParaBirimiID") or 1,
            "ParaBirimiKodu": as_str(pick(source_var, "ParaBirimiKodu")) or "TRY",
            "Ozellikler": _make_ozellikler(provider, source_var),
            "Resimler": empty_resimler,
            "EksiStokAdedi": pick(source_var, "EksiStokAdedi") or 0,
            "Desi": pick(source_var, "Desi") or 0,
            "UyeAlimMin": pick(source_var, "UyeAlimMin") or 0,
            "UyeAlimMax": pick(source_var, "UyeAlimMax") or 0,
        },
    )


def _build_card(
    provider: TicimaxProvider,
    *,
    source_card: dict,
    stock_code: str,
    urun_adi: str,
    image_urls: list[str],
    source_vars: list[dict],
):
    urun, _ = provider._require_clients()
    empty_resimler = _make_array_string(provider, [])
    varyasyonlar = []
    for sv in sorted(source_vars, key=_size_of):
        varyasyonlar.append(
            _build_variation(
                provider,
                source_var=sv,
                stock_code_card=stock_code,
                empty_resimler=empty_resimler,
            )
        )
    var_arr = provider._make(urun, "ArrayOfVaryasyon", {})
    var_arr.Varyasyon = varyasyonlar

    kat_raw = pick(source_card, "Kategoriler")
    kat_ids = []
    if isinstance(kat_raw, dict):
        kat_ids = [int(x) for x in as_list(kat_raw, "int")]
    elif isinstance(kat_raw, list):
        kat_ids = [int(x) for x in kat_raw]

    return provider._make(
        urun,
        "UrunKarti",
        {
            "ID": 0,
            "UrunAdi": urun_adi,
            "TedarikciKodu": stock_code,
            "Aktif": True,
            "ListedeGoster": True,
            "Vitrin": bool(pick(source_card, "Vitrin")),
            "AnaKategoriID": int(pick(source_card, "AnaKategoriID") or 2),
            "MarkaID": int(pick(source_card, "MarkaID") or 2),
            "TedarikciID": int(pick(source_card, "TedarikciID") or 2),
            "Kategoriler": _make_array_int(provider, kat_ids or [2, 7]),
            "Resimler": _make_array_string(provider, image_urls),
            "Varyasyonlar": var_arr,
            "SatisBirimi": as_str(pick(source_card, "SatisBirimi")) or "Adet",
            "UcretsizKargo": bool(pick(source_card, "UcretsizKargo")),
            "SepetteUcretsizKargo": bool(pick(source_card, "SepetteUcretsizKargo")),
            "FBStoreGoster": bool(pick(source_card, "FBStoreGoster")),
            "FirsatUrunu": False,
            "YeniUrun": bool(pick(source_card, "YeniUrun")),
            "UrunTipi": pick(source_card, "UrunTipi") or 0,
            "KargoTipi": pick(source_card, "KargoTipi") or 0,
            "MaksTaksitSayisi": pick(source_card, "MaksTaksitSayisi") or 0,
            # Leave UrunSayfaAdresi unset so Ticimax generates a new URL.
        },
    )


def _uk_ayar(provider: TicimaxProvider):
    urun, _ = provider._require_clients()
    # Create path: enable image write on card Resimler.
    mapping = {name: False for name in []}
    obj = provider._make(urun, "UrunKartiAyar", mapping)
    # Explicitly set the flags we care about.
    for name, value in {
        "UrunResimGuncelle": True,
        "OncekiResimleriSil": False,
        "ResimOlmayanlaraResimEkle": True,
        "AktifGuncelle": True,
        "UrunAdiGuncelle": True,
        "KategoriGuncelle": True,
        "MarkaGuncelle": True,
        "TedarikciGuncelle": True,
    }.items():
        try:
            setattr(obj, name, value)
        except Exception:
            pass
    return obj


def _v_ayar(provider: TicimaxProvider):
    urun, _ = provider._require_clients()
    obj = provider._make(urun, "VaryasyonAyar", {})
    for name, value in {
        "AktifGuncelle": True,
        "BarkodGuncelle": True,
        "StokAdediGuncelle": True,
        "StokKoduGuncelle": True,
        "SatisFiyatiGuncelle": True,
        "IndirimliFiyatiGuncelle": True,
        "KdvOraniGuncelle": True,
        "KdvDahilGuncelle": True,
        "EkSecenekGuncelle": True,
        "UrunResimGuncelle": False,  # variations must stay image-empty
        "OncekiResimleriSil": False,
        "ResimOlmayanlaraResimEkle": False,
    }.items():
        try:
            setattr(obj, name, value)
        except Exception:
            pass
    return obj


async def _save_urun(provider: TicimaxProvider, card_obj) -> dict[str, Any]:
    urun, _ = provider._require_clients()
    cards = provider._make(urun, "ArrayOfUrunKarti", {})
    cards.UrunKarti = [card_obj]
    result = await urun.service.SaveUrun(
        provider._uye_kodu(),
        cards,
        _uk_ayar(provider),
        _v_ayar(provider),
    )
    return serialize(result)


async def _select_card(provider: TicimaxProvider, card_id: int) -> dict | None:
    urun, _ = provider._require_clients()
    rows = await provider._paged(
        urun,
        "SelectUrun",
        filtre=provider._make(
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
        ),
        sayfalama_type="UrunSayfalama",
        page_start=0,
        page_size=5,
        unwrap=("UrunKarti",),
        max_records=5,
    )
    for row in rows:
        if int(pick(row, "ID") or 0) == int(card_id):
            return serialize(row)
    return serialize(rows[0]) if rows else None


async def _select_vars(provider: TicimaxProvider, card_id: int) -> list[dict]:
    urun, _ = provider._require_clients()
    rows = await provider._paged(
        urun,
        "SelectVaryasyon",
        filtre=provider._make(
            urun,
            "VaryasyonFiltre",
            {
                "Aktif": -1,
                "Barkod": "",
                "StokKodu": "",
                "UrunID": -1,
                "UrunKartiID": int(card_id),
            },
        ),
        sayfalama_type="UrunSayfalama",
        page_start=0,
        page_size=100,
        unwrap=("Varyasyon",),
        max_records=200,
    )
    return [serialize(r) for r in rows]


async def _set_variation_barcode(
    provider: TicimaxProvider, variation_id: int, barcode: str
) -> None:
    urun, _ = provider._require_clients()
    varyasyon = provider._make(
        urun,
        "Varyasyon",
        {"ID": int(variation_id), "Barkod": barcode},
    )
    ayar = provider._make(urun, "VaryasyonAyar", {})
    for name in dir(ayar):
        if name.endswith("Guncelle") or name.endswith("Update"):
            try:
                setattr(ayar, name, False)
            except Exception:
                pass
    ayar.BarkodGuncelle = True
    await urun.service.VaryasyonGuncelle(provider._uye_kodu(), varyasyon, ayar)


async def _passivate_card(provider: TicimaxProvider, card_id: int) -> None:
    urun, _ = provider._require_clients()
    kart = provider._make(urun, "UrunKarti", {"ID": int(card_id), "Aktif": False})
    ayar = provider._make(urun, "UrunKartiAyar", {})
    for name in dir(ayar):
        if name.endswith("Guncelle"):
            try:
                setattr(ayar, name, False)
            except Exception:
                pass
    ayar.AktifGuncelle = True
    await urun.service.UrunKartiGuncelle(provider._uye_kodu(), kart, ayar)


async def _rename_old_barcodes(
    provider: TicimaxProvider, old_vars: list[dict], *, prefix: str = "OLD-"
) -> list[dict]:
    done = []
    for v in old_vars:
        vid = int(pick(v, "ID"))
        bc = as_str(pick(v, "Barkod"))
        if not bc:
            continue
        new_bc = bc if bc.startswith(prefix) else f"{prefix}{bc}"
        await _set_variation_barcode(provider, vid, new_bc)
        done.append({"variation_id": vid, "from": bc, "to": new_bc})
        logger.info("Renamed barcode %s -> %s (var %s)", bc, new_bc, vid)
    return done


async def _restore_old_barcodes(provider: TicimaxProvider, backup_vars: list[dict]) -> None:
    for v in backup_vars:
        vid = int(pick(v, "ID"))
        bc = as_str(pick(v, "Barkod"))
        await _set_variation_barcode(provider, vid, bc)
        logger.info("Restored barcode var=%s -> %s", vid, bc)


async def _save_ilgili(provider: TicimaxProvider, id_a: int, id_b: int) -> Any:
    urun, _ = provider._require_clients()
    items = [
        provider._make(
            urun,
            "IlgiliUrun",
            {"UrunKartiID": int(id_a), "IlgiliUrunKartiID": int(id_b), "Sira": 1},
        ),
        provider._make(
            urun,
            "IlgiliUrun",
            {"UrunKartiID": int(id_b), "IlgiliUrunKartiID": int(id_a), "Sira": 1},
        ),
    ]
    arr = provider._make(urun, "ArrayOfIlgiliUrun", {})
    arr.IlgiliUrun = items
    return serialize(await urun.service.SaveIlgiliUrun(provider._uye_kodu(), arr))


def _card_image_count(card: dict) -> int:
    return len(
        [
            u
            for u in as_list(pick(card, "Resimler"), "string")
            if as_str(u if not isinstance(u, dict) else pick(u, "Url", "string")).startswith(
                "http"
            )
        ]
    )


def _summarize_new_card(card: dict, vars_: list[dict]) -> dict:
    return {
        "id": int(pick(card, "ID") or 0),
        "urun_adi": as_str(pick(card, "UrunAdi")),
        "tedarikci_kodu": as_str(pick(card, "TedarikciKodu")),
        "aktif": pick(card, "Aktif"),
        "urun_sayfa_adresi": as_str(pick(card, "UrunSayfaAdresi")),
        "live_url": f"{SITE}{as_str(pick(card, 'UrunSayfaAdresi'))}"
        if as_str(pick(card, "UrunSayfaAdresi")).startswith("/")
        else as_str(pick(card, "UrunSayfaAdresi")),
        "card_image_count": _card_image_count(card),
        "variation_count": len(vars_),
        "barcodes": [as_str(pick(v, "Barkod")) for v in vars_],
        "stocks": [pick(v, "StokAdedi") for v in vars_],
        "prices": [pick(v, "SatisFiyati") for v in vars_],
        "variation_image_counts": [
            len(as_list(pick(v, "Resimler"), "string")) for v in vars_
        ],
    }


async def main() -> None:
    source_card, backup_vars = _verify_backups()
    dry = json.loads(DRYRUN.read_text(encoding="utf-8"))
    proposals = dry["proposed_new_cards"]
    assert len(proposals) == 2

    # Group backup vars by color
    by_color: dict[str, list[dict]] = {}
    for v in backup_vars:
        by_color.setdefault(_color_of(v), []).append(v)

    provider = TicimaxProvider(get_settings())
    await provider.start()
    result: dict[str, Any] = {
        "old_card_id": OLD_CARD_ID,
        "steps": [],
        "new_cards": [],
        "errors": [],
    }
    created_ids: list[int] = []
    barcodes_renamed_early = False

    try:
        built = []
        for prop in proposals:
            color = prop["source_color"]
            urls = list(prop["image_urls"])
            assert color in by_color, color
            if color.startswith("KAHVE"):
                assert len(urls) == 5, len(urls)
            if color.startswith("SİYAH") or color.upper() == "SIYAH":
                assert len(urls) == 4, len(urls)
            card_obj = _build_card(
                provider,
                source_card=source_card,
                stock_code=prop["proposed_stock_code"],
                urun_adi=prop["proposed_urun_adi"],
                image_urls=urls,
                source_vars=by_color[color],
            )
            # Safety: IDs must be 0
            assert int(getattr(card_obj, "ID", 0) or 0) == 0
            for var in card_obj.Varyasyonlar.Varyasyon:
                assert int(getattr(var, "ID", 0) or 0) == 0
                assert list(getattr(var.Resimler, "string", []) or []) == []
            built.append((prop, card_obj, urls))

        async def create_all() -> list[dict]:
            outs = []
            for prop, card_obj, urls in built:
                logger.info(
                    "SaveUrun %s (%s imgs, %s vars)",
                    prop["proposed_stock_code"],
                    len(urls),
                    len(by_color[prop["source_color"]]),
                )
                raw = await _save_urun(provider, card_obj)
                outs.append({"proposal": prop["proposed_stock_code"], "raw": raw})
                result["steps"].append(
                    {"save_urun": prop["proposed_stock_code"], "raw": raw}
                )
            return outs

        try:
            save_outs = await create_all()
        except Exception as exc:
            logger.warning("SaveUrun failed (%s); renaming old barcodes to OLD-*", exc)
            result["steps"].append({"save_urun_first_error": str(exc)})
            await _rename_old_barcodes(provider, backup_vars)
            barcodes_renamed_early = True
            result["steps"].append({"renamed_old_barcodes_before_retry": True})
            try:
                save_outs = await create_all()
            except Exception as exc2:
                logger.error("SaveUrun retry failed; restoring 3730 barcodes from backup")
                result["errors"].append(str(exc2))
                result["errors"].append(traceback.format_exc())
                await _restore_old_barcodes(provider, backup_vars)
                result["steps"].append({"rollback_barcodes_restored": True})
                RESULT.write_text(
                    json.dumps(result, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
                raise

        # Resolve new IDs from response and/or Select by TedarikciKodu
        for prop, _card_obj, urls in built:
            stock_code = prop["proposed_stock_code"]
            # Prefer SelectUrun by scanning cards with matching tedarikci — use list + filter
            cards = await provider.list_product_cards(page_size=100)
            match = next(
                (
                    c
                    for c in cards
                    if (c.sku or "") == stock_code
                    or stock_code in (c.sku or "")
                    or stock_code.replace("-", "") in (c.name or "").replace(" ", "")
                ),
                None,
            )
            # More reliable: filter by exact name
            if match is None:
                match = next(
                    (c for c in cards if c.name == prop["proposed_urun_adi"]), None
                )
            if match is None:
                # search save response
                for so in save_outs:
                    if so["proposal"] != stock_code:
                        continue
                    raw = so["raw"]
                    # raw may be dict with urunKartlari
                    for uk in as_list(pick(raw, "urunKartlari", "UrunKarti"), "UrunKarti"):
                        if isinstance(uk, dict) and as_str(pick(uk, "TedarikciKodu")) == stock_code:
                            match_id = int(pick(uk, "ID") or 0)
                            if match_id:
                                class _M:
                                    external_id = match_id
                                    name = as_str(pick(uk, "UrunAdi"))
                                    sku = stock_code

                                match = _M()
                                break

            if match is None:
                raise RuntimeError(f"Could not resolve new card id for {stock_code}")

            card_id = int(match.external_id)
            created_ids.append(card_id)
            card = await _select_card(provider, card_id)
            vars_ = await _select_vars(provider, card_id)
            summary = _summarize_new_card(card or {}, vars_)
            summary["expected_images"] = len(urls)
            summary["expected_variations"] = len(by_color[prop["source_color"]])
            summary["expected_barcodes"] = [
                as_str(pick(v, "Barkod")) for v in by_color[prop["source_color"]]
            ]
            # Validations
            if summary["variation_count"] != summary["expected_variations"]:
                raise RuntimeError(
                    f"{stock_code} variation count {summary['variation_count']} != {summary['expected_variations']}"
                )
            if set(summary["barcodes"]) != set(summary["expected_barcodes"]):
                raise RuntimeError(
                    f"{stock_code} barcode mismatch {summary['barcodes']} vs {summary['expected_barcodes']}"
                )
            if any(n not in (0, None) for n in summary["variation_image_counts"]):
                # Allow empty lists only
                if any(int(n or 0) > 0 for n in summary["variation_image_counts"]):
                    logger.warning(
                        "%s variations unexpectedly have images: %s",
                        stock_code,
                        summary["variation_image_counts"],
                    )
            result["new_cards"].append(summary)
            logger.info(
                "Verified %s id=%s imgs=%s vars=%s url=%s",
                stock_code,
                card_id,
                summary["card_image_count"],
                summary["variation_count"],
                summary["live_url"],
            )

        # After both verified: force OLD- barcodes on 3730 + passivate
        live_old_vars = await _select_vars(provider, OLD_CARD_ID)
        renamed = await _rename_old_barcodes(provider, live_old_vars)
        result["steps"].append({"final_old_barcode_rename": renamed})
        await _passivate_card(provider, OLD_CARD_ID)
        result["steps"].append({"old_card_passivated": OLD_CARD_ID})

        # Ilgili A↔B
        if len(created_ids) != 2:
            raise RuntimeError(f"expected 2 new cards, got {created_ids}")
        ilgili = await _save_ilgili(provider, created_ids[0], created_ids[1])
        result["steps"].append({"save_ilgili_urun": ilgili})
        result["ilgili"] = {
            "a": created_ids[0],
            "b": created_ids[1],
            "direction": "A↔B Sira=1",
        }

        # Final re-select for report freshness
        refreshed = []
        for summary in result["new_cards"]:
            card = await _select_card(provider, summary["id"])
            vars_ = await _select_vars(provider, summary["id"])
            refreshed.append(_summarize_new_card(card or {}, vars_))
        result["new_cards"] = refreshed
        result["ok"] = True
        result["rollback_script"] = str(
            ROOT / "scripts" / "crl1004_color_split_rollback.py"
        )
        RESULT.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        logger.info("PILOT OK -> %s", RESULT)
    except Exception:
        result["ok"] = False
        result["errors"].append(traceback.format_exc())
        RESULT.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        logger.exception("PILOT FAILED")
        raise
    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
