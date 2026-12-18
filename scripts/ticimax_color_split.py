"""
Parameterized Ticimax multi-color → per-color card split.

Usage:
  python scripts/ticimax_color_split.py --card-id 3681
  python scripts/ticimax_color_split.py --sku CRL1005
  python scripts/ticimax_color_split.py --auto --min-colors 3 --max-colors 4
  python scripts/ticimax_color_split.py --dry-run --card-id 3681
  python scripts/ticimax_color_split.py --rollback logs/color-split/CRL1005-3681-backup.json
  python scripts/ticimax_color_split.py --batch --limit 10 \\
      --state-file logs/color-split/batch-state.json --delay 1.0

Writes only Ticimax SOAP (plus local backup/result JSON). Does not mutate POS DB.
New cards use SaveUrun with deduped cover-ordered URLs — never UrunResimYukle wipe.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import logging
import re
import traceback
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar
from urllib.request import Request, urlopen

from PIL import Image

from app.config import get_settings
from app.providers.soap_util import as_list, as_str, pick, serialize
from app.providers.ticimax import TicimaxProvider, parse_ozellikler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("ticimax_color_split")

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "logs" / "color-split"
SITE = "https://leoparbybronzeface.ticimaxeticaret.com"
UA = "Mozilla/5.0 (compatible; leopar-color-split/1.0)"
DEFAULT_STATE_FILE = OUT_DIR / "batch-state.json"
DEFAULT_QUEUE_SOURCE = OUT_DIR / "remaining-multicolor-dryrun-structure-20261217T143312Z.json"
ALREADY_SPLIT_OLD = {3730, 3681}
ALREADY_SPLIT_NEW = {3778, 3779, 3780, 3781, 3782, 3783}

T = TypeVar("T")


class AbortSplit(RuntimeError):
    """Non-retryable abort before/during write."""


async def read_with_retry(
    factory: Callable[[], Awaitable[T]],
    *,
    label: str,
    attempts: int = 3,
    base_delay: float = 1.0,
) -> T:
    """Retry transient SOAP/network failures on read-only calls only."""
    last: BaseException | None = None
    for i in range(1, attempts + 1):
        try:
            return await factory()
        except AbortSplit:
            raise
        except Exception as exc:
            last = exc
            if i >= attempts:
                break
            delay = base_delay * i
            logger.warning(
                "Read retry %s/%s for %s after %s; sleep %.1fs",
                i,
                attempts,
                label,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    assert last is not None
    raise last


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _ascii_slug(text: str) -> str:
    table = str.maketrans(
        {
            "ı": "i",
            "İ": "I",
            "ş": "s",
            "Ş": "S",
            "ğ": "g",
            "Ğ": "G",
            "ü": "u",
            "Ü": "U",
            "ö": "o",
            "Ö": "O",
            "ç": "c",
            "Ç": "C",
        }
    )
    raw = unicodedata.normalize("NFKD", text.translate(table))
    raw = "".join(ch for ch in raw if not unicodedata.combining(ch))
    raw = re.sub(r"[^A-Za-z0-9]+", "-", raw).strip("-").upper()
    return raw or "COLOR"


def _color_title(color: str) -> str:
    text = " ".join(color.split()).strip()
    if not text:
        return text
    # Prefer Turkish title-case for known all-caps labels
    return text[:1].upper() + text[1:].lower() if text.isupper() or text.isascii() else text


def _color_of(v: dict) -> str:
    _size, color, _ = parse_ozellikler(pick(v, "Ozellikler"))
    return (color or "").strip()


def _size_of(v: dict) -> str:
    size, _color, _ = parse_ozellikler(pick(v, "Ozellikler"))
    return (size or "").strip()


def _is_renk_ozellik(oz: dict) -> bool:
    tanim = as_str(pick(oz, "Tanim", "Ad")).casefold()
    return "renk" in tanim or tanim in {"color", "colour"}


def _is_beden_ozellik(oz: dict) -> bool:
    tanim = as_str(pick(oz, "Tanim", "Ad")).casefold()
    return any(x in tanim for x in ("numara", "beden", "size", "ayak"))


def _model_code(card: dict) -> str:
    sku = as_str(pick(card, "TedarikciKodu"))
    if "|" in sku:
        sku = sku.split("|")[-1].strip()
    # Prefer bare CRL#### from name if tedarikci is messy
    name = as_str(pick(card, "UrunAdi"))
    m = re.search(r"\b(CRL\d+)\b", name, re.I) or re.search(r"\b(CRL\d+)\b", sku, re.I)
    if m:
        return m.group(1).upper()
    return sku.strip() or f"TX-{pick(card, 'ID')}"


def _proposed_stock_code(model: str, color: str) -> str:
    return f"{model}-{_ascii_slug(color)}"


def _proposed_urun_adi(card: dict, model: str, color: str) -> str:
    base = as_str(pick(card, "UrunAdi"))
    color_disp = _color_title(color)
    if model and base.upper().startswith(model.upper()):
        rest = base[len(model) :].lstrip(" -–")
        return f"{model} {color_disp} {rest}".strip()
    return f"{base} {color_disp}".strip()


def _image_urls_from(obj: dict) -> list[str]:
    out: list[str] = []
    for u in as_list(pick(obj, "Resimler"), "string"):
        if isinstance(u, dict):
            s = as_str(pick(u, "Url", "string", "ResimAdi", "ResimYolu"))
        else:
            s = as_str(u)
        if not s:
            continue
        if s.startswith("//"):
            s = "https:" + s
        if s.startswith("http"):
            out.append(s)
    return out


# dHash: auto-drop only when Hamming ≤ this; 5–BORDERLINE_MAX are reported, not dropped.
PERCEPTUAL_HAMMING_DROP_MAX = 4
PERCEPTUAL_HAMMING_BORDERLINE_MAX = 8
# Cover ordering: studio/white-bg bucket threshold.
COVER_WHITENESS_BUCKET = 0.92


def _download_bytes(url: str) -> bytes:
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=60) as resp:
        return resp.read()


def dhash_hex(image_bytes: bytes, *, hash_size: int = 8) -> str:
    """Difference hash (dHash): grayscale, resize to (hash_size+1) x hash_size, compare neighbors."""
    img = Image.open(io.BytesIO(image_bytes)).convert("L")
    img = img.resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
    pixels = list(img.getdata())
    bits = 0
    bit_i = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            left = pixels[row_start + col]
            right = pixels[row_start + col + 1]
            if left > right:
                bits |= 1 << bit_i
            bit_i += 1
    width = hash_size * hash_size
    return f"{bits:0{width // 4}x}"


def hamming_hex(a: str, b: str) -> int:
    if len(a) != len(b):
        # Different hash sizes → treat as far apart
        return 64
    return int(a, 16) ^ int(b, 16)


def hamming_distance(a: str, b: str) -> int:
    x = hamming_hex(a, b)
    return x.bit_count()


def corner_whiteness_score(image_bytes: bytes) -> float:
    """
    0..1 heuristic: mean luminance of four corner patches.
    Higher ≈ more white/studio background (useful for cover ordering).
    """
    img = Image.open(io.BytesIO(image_bytes)).convert("L")
    w, h = img.size
    pw, ph = max(1, w // 10), max(1, h // 10)
    patches = [
        img.crop((0, 0, pw, ph)),
        img.crop((w - pw, 0, w, ph)),
        img.crop((0, h - ph, pw, h)),
        img.crop((w - pw, h - ph, w, h)),
    ]
    vals: list[float] = []
    for p in patches:
        pixels = list(p.getdata())
        vals.append(sum(pixels) / max(1, len(pixels)))
    return (sum(vals) / len(vals)) / 255.0


def order_cover_bucket_stable(
    kept: list[dict[str, Any]],
    *,
    whiteness_threshold: float = COVER_WHITENESS_BUCKET,
) -> list[dict[str, Any]]:
    """
    Two-bucket stable cover order:
      bucket0: corner_whiteness >= threshold (studio / white bg) — first-seen order
      bucket1: below threshold (lifestyle / standing) — first-seen order
    """
    studio: list[dict[str, Any]] = []
    lifestyle: list[dict[str, Any]] = []
    for item in kept:
        if float(item.get("corner_whiteness") or 0) >= whiteness_threshold:
            studio.append(item)
        else:
            lifestyle.append(item)
    return studio + lifestyle


def dedupe_images_first_seen(
    urls: list[str],
    *,
    perceptual: bool = True,
    hamming_drop_max: int = PERCEPTUAL_HAMMING_DROP_MAX,
    hamming_borderline_max: int = PERCEPTUAL_HAMMING_BORDERLINE_MAX,
    apply_cover_order: bool = True,
) -> dict[str, Any]:
    """
    Dedupe preserving first-seen URL order, then optional cover bucket sort:
      1) exact SHA256
      2) dHash auto-drop when Hamming ≤ hamming_drop_max (default 4)
      3) Hamming drop_max+1 .. borderline_max → keep both, list in borderline_duplicates
      4) cover: studio (whiteness≥0.92) before lifestyle; stable within bucket
    Raises AbortSplit if nothing left.
    """
    unique_urls: list[str] = []
    kept_meta: list[dict[str, Any]] = []  # sha256 + dhash for kept
    seen_sha: set[str] = set()
    details: list[dict[str, Any]] = []
    dropped_perceptual: list[dict[str, Any]] = []
    borderline_duplicates: list[dict[str, Any]] = []

    for url in urls:
        try:
            raw = _download_bytes(url)
        except Exception as exc:
            logger.warning("Image download failed %s: %s", url, exc)
            details.append({"url": url, "error": str(exc)})
            continue
        digest = hashlib.sha256(raw).hexdigest()
        nbytes = len(raw)
        try:
            dhash = dhash_hex(raw)
            white = round(corner_whiteness_score(raw), 4)
        except Exception as exc:
            logger.warning("Image hash failed %s: %s", url, exc)
            details.append(
                {"url": url, "sha256": digest, "bytes": nbytes, "hash_error": str(exc)}
            )
            continue
        entry = {
            "url": url,
            "sha256": digest,
            "bytes": nbytes,
            "dhash": dhash,
            "corner_whiteness": white,
        }
        details.append(entry)

        if digest in seen_sha:
            entry["dropped"] = "sha256"
            continue
        if perceptual:
            drop_near = None
            borderline_near = None
            for kept in kept_meta:
                dist = hamming_distance(dhash, kept["dhash"])
                if dist <= hamming_drop_max:
                    drop_near = {
                        "kept_url": kept["url"],
                        "hamming": dist,
                        "kept_dhash": kept["dhash"],
                    }
                    break
                if (
                    hamming_drop_max < dist <= hamming_borderline_max
                    and borderline_near is None
                ):
                    borderline_near = {
                        "kept_url": kept["url"],
                        "hamming": dist,
                        "kept_dhash": kept["dhash"],
                    }
            if drop_near is not None:
                entry["dropped"] = "dhash"
                entry["near_duplicate_of"] = drop_near
                dropped_perceptual.append(
                    {
                        "dropped_url": url,
                        "kept_url": drop_near["kept_url"],
                        "hamming": drop_near["hamming"],
                        "dropped_bytes": nbytes,
                        "dropped_sha256": digest,
                        "dropped_dhash": dhash,
                        "kept_dhash": drop_near["kept_dhash"],
                    }
                )
                continue
            if borderline_near is not None:
                entry["borderline"] = borderline_near
                borderline_duplicates.append(
                    {
                        "url_a": borderline_near["kept_url"],
                        "url_b": url,
                        "hamming": borderline_near["hamming"],
                        "bytes_a": next(
                            (
                                k["bytes"]
                                for k in kept_meta
                                if k["url"] == borderline_near["kept_url"]
                            ),
                            None,
                        ),
                        "bytes_b": nbytes,
                        "dhash_a": borderline_near["kept_dhash"],
                        "dhash_b": dhash,
                        "note": "kept both; review manually",
                    }
                )

        seen_sha.add(digest)
        unique_urls.append(url)
        kept_meta.append(
            {
                "url": url,
                "sha256": digest,
                "dhash": dhash,
                "bytes": nbytes,
                "corner_whiteness": white,
            }
        )

    if not unique_urls:
        raise AbortSplit(
            f"0 unique images after SHA256/dHash dedupe (tried {len(urls)} urls)"
        )

    ordered_meta = (
        order_cover_bucket_stable(kept_meta)
        if apply_cover_order
        else list(kept_meta)
    )
    ordered_urls = [m["url"] for m in ordered_meta]
    if borderline_duplicates:
        logger.warning(
            "borderline_duplicates n=%s (hamming %s–%s, not dropped)",
            len(borderline_duplicates),
            hamming_drop_max + 1,
            hamming_borderline_max,
        )
    return {
        "source_count": len(urls),
        "unique_count": len(ordered_urls),
        "unique_urls": ordered_urls,
        "unique_urls_first_seen": unique_urls,
        "details": details,
        "dropped_perceptual": dropped_perceptual,
        "borderline_duplicates": borderline_duplicates,
        "hamming_drop_max": hamming_drop_max,
        "hamming_borderline_max": hamming_borderline_max,
        "cover_whiteness_bucket": COVER_WHITENESS_BUCKET if apply_cover_order else None,
        "kept": ordered_meta,
    }


# ---------------------------------------------------------------------------
# SOAP helpers
# ---------------------------------------------------------------------------


async def select_card(provider: TicimaxProvider, card_id: int) -> dict | None:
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


async def select_vars(provider: TicimaxProvider, card_id: int) -> list[dict]:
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
        max_records=500,
    )
    return [serialize(r) for r in rows]


async def select_ilgili(provider: TicimaxProvider, card_id: int) -> Any:
    urun, _ = provider._require_clients()
    return serialize(await urun.service.SelectIlgiliUrun(provider._uye_kodu(), int(card_id), 0))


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


def _make_ozellikler_beden_only(provider: TicimaxProvider, source_var: dict):
    """Keep only Beden/Numara; drop Renk. Abort if nothing left."""
    urun, _ = provider._require_clients()
    items = []
    dropped_renk = 0
    for oz in as_list(pick(source_var, "Ozellikler"), "VaryasyonOzellik"):
        if not isinstance(oz, dict):
            continue
        if _is_renk_ozellik(oz):
            dropped_renk += 1
            continue
        if not _is_beden_ozellik(oz):
            # Keep non-color extras only if they look like size; otherwise skip unknowns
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
    if not items:
        raise AbortSplit(
            f"Beden-only Ozellikler empty for barcode={as_str(pick(source_var, 'Barkod'))} "
            f"(dropped_renk={dropped_renk}). Ticimax would reject or create invalid SKU."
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
            "Ozellikler": _make_ozellikler_beden_only(provider, source_var),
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
    varyasyonlar = [
        _build_variation(
            provider,
            source_var=sv,
            stock_code_card=stock_code,
            empty_resimler=empty_resimler,
        )
        for sv in sorted(source_vars, key=_size_of)
    ]
    var_arr = provider._make(urun, "ArrayOfVaryasyon", {})
    var_arr.Varyasyon = varyasyonlar

    kat_raw = pick(source_card, "Kategoriler")
    kat_ids: list[int] = []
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
            "Kategoriler": _make_array_int(provider, kat_ids or [2]),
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
        },
    )


def _uk_ayar(provider: TicimaxProvider):
    urun, _ = provider._require_clients()
    obj = provider._make(urun, "UrunKartiAyar", {})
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
        "UrunResimGuncelle": False,
        "OncekiResimleriSil": False,
        "ResimOlmayanlaraResimEkle": False,
    }.items():
        try:
            setattr(obj, name, value)
        except Exception:
            pass
    return obj


async def save_urun(provider: TicimaxProvider, card_obj) -> dict[str, Any]:
    urun, _ = provider._require_clients()
    cards = provider._make(urun, "ArrayOfUrunKarti", {})
    cards.UrunKarti = [card_obj]
    return serialize(
        await urun.service.SaveUrun(
            provider._uye_kodu(),
            cards,
            _uk_ayar(provider),
            _v_ayar(provider),
        )
    )


async def set_variation_barcode(provider: TicimaxProvider, variation_id: int, barcode: str) -> None:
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


async def set_card_active(provider: TicimaxProvider, card_id: int, active: bool) -> None:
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


async def rename_barcodes_old(
    provider: TicimaxProvider, vars_: list[dict], *, prefix: str = "OLD-"
) -> list[dict]:
    done = []
    for v in vars_:
        vid = int(pick(v, "ID"))
        bc = as_str(pick(v, "Barkod"))
        if not bc:
            continue
        new_bc = bc if bc.startswith(prefix) else f"{prefix}{bc}"
        await set_variation_barcode(provider, vid, new_bc)
        done.append({"variation_id": vid, "from": bc, "to": new_bc})
        logger.info("Renamed barcode %s -> %s (var %s)", bc, new_bc, vid)
    return done


async def restore_barcodes(provider: TicimaxProvider, backup_vars: list[dict]) -> None:
    for v in backup_vars:
        vid = int(pick(v, "ID"))
        bc = as_str(pick(v, "Barkod"))
        # Strip OLD- if present when restoring from live OLD state vs backup original
        await set_variation_barcode(provider, vid, bc)
        logger.info("Restored barcode var=%s -> %s", vid, bc)


async def save_ilgili_full_mesh(provider: TicimaxProvider, card_ids: list[int]) -> Any:
    """Link every sibling to every other sibling with Sira=1..n-1."""
    urun, _ = provider._require_clients()
    items = []
    for src in card_ids:
        sira = 1
        for dst in card_ids:
            if src == dst:
                continue
            items.append(
                provider._make(
                    urun,
                    "IlgiliUrun",
                    {
                        "UrunKartiID": int(src),
                        "IlgiliUrunKartiID": int(dst),
                        "Sira": sira,
                    },
                )
            )
            sira += 1
    arr = provider._make(urun, "ArrayOfIlgiliUrun", {})
    arr.IlgiliUrun = items
    return serialize(await urun.service.SaveIlgiliUrun(provider._uye_kodu(), arr))


def _card_image_count(card: dict) -> int:
    return len(_image_urls_from(card))


def _summarize_new_card(card: dict, vars_: list[dict], *, color: str = "") -> dict:
    page = as_str(pick(card, "UrunSayfaAdresi"))
    return {
        "id": int(pick(card, "ID") or 0),
        "color": color,
        "urun_adi": as_str(pick(card, "UrunAdi")),
        "tedarikci_kodu": as_str(pick(card, "TedarikciKodu")),
        "aktif": pick(card, "Aktif"),
        "urun_sayfa_adresi": page,
        "live_url": f"{SITE}{page}" if page.startswith("/") else page,
        "card_image_count": _card_image_count(card),
        "variation_count": len(vars_),
        "barcodes": [as_str(pick(v, "Barkod")) for v in vars_],
        "total_stock": sum(float(pick(v, "StokAdedi") or 0) for v in vars_),
        "stocks": [pick(v, "StokAdedi") for v in vars_],
        "prices": [pick(v, "SatisFiyati") for v in vars_],
        "ozellik_tanims": [
            [
                as_str(pick(oz, "Tanim"))
                for oz in as_list(pick(v, "Ozellikler"), "VaryasyonOzellik")
                if isinstance(oz, dict)
            ]
            for v in vars_
        ],
        "variation_image_counts": [len(_image_urls_from(v)) for v in vars_],
    }


def _new_id_from_save(raw: Any, stock_code: str) -> int | None:
    for uk in as_list(pick(raw, "urunKartlari", "UrunKarti"), "UrunKarti"):
        if isinstance(uk, dict) and as_str(pick(uk, "TedarikciKodu")) == stock_code:
            cid = int(pick(uk, "ID") or 0)
            if cid:
                return cid
    return None


async def resolve_new_card_id(
    provider: TicimaxProvider, *, stock_code: str, urun_adi: str, save_raw: Any
) -> int:
    cid = _new_id_from_save(save_raw, stock_code)
    if cid:
        return cid
    cards = await provider.list_product_cards(page_size=100)
    match = next((c for c in cards if (c.sku or "") == stock_code), None)
    if match is None:
        match = next((c for c in cards if c.name == urun_adi), None)
    if match is None:
        raise RuntimeError(f"Could not resolve new card id for {stock_code}")
    return int(match.external_id)


# ---------------------------------------------------------------------------
# target selection / backup
# ---------------------------------------------------------------------------


async def find_card_by_sku(provider: TicimaxProvider, sku: str) -> int | None:
    needle = sku.strip().upper()
    cards = await provider.list_product_cards(page_size=100)
    for c in cards:
        if (c.sku or "").upper() == needle or needle in (c.name or "").upper():
            return int(c.external_id)
    return None


async def auto_pick_card(
    provider: TicimaxProvider, *, min_colors: int, max_colors: int, prefer_id: int | None
) -> tuple[int, dict]:
    if prefer_id:
        card = await select_card(provider, prefer_id)
        vars_ = await select_vars(provider, prefer_id) if card else []
        colors = {c for c in (_color_of(v) for v in vars_) if c}
        if (
            card
            and bool(pick(card, "Aktif"))
            and min_colors <= len(colors) <= max_colors
        ):
            return prefer_id, {"colors": sorted(colors), "reason": "prefer_ok"}
        logger.warning(
            "Preferred card %s not usable (aktif=%s colors=%s); scanning",
            prefer_id,
            pick(card, "Aktif") if card else None,
            sorted(colors),
        )

    cards = await provider.list_product_cards(page_size=100)
    candidates = []
    for c in cards:
        if not c.active:
            continue
        sku = (c.sku or "").upper()
        name = (c.name or "").upper()
        if not (sku.startswith("CRL") or "CRL" in name):
            continue
        vs = await select_vars(provider, c.external_id)
        colors = sorted({_color_of(v) for v in vs if _color_of(v)})
        if min_colors <= len(colors) <= max_colors:
            candidates.append(
                {
                    "id": c.external_id,
                    "sku": c.sku,
                    "name": c.name,
                    "colors": colors,
                    "n_colors": len(colors),
                    "n_vars": len(vs),
                }
            )
        if len(candidates) >= 12:
            break
    if not candidates:
        raise AbortSplit(f"No active CRL card with {min_colors}-{max_colors} colors")
    # Prefer higher color count, then lower id
    candidates.sort(key=lambda x: (-x["n_colors"], x["id"]))
    best = candidates[0]
    return int(best["id"]), {"picked": best, "candidates": candidates}


async def build_backup(provider: TicimaxProvider, card_id: int) -> dict[str, Any]:
    card = await select_card(provider, card_id)
    if not card:
        raise AbortSplit(f"SelectUrun empty for card {card_id}")
    vars_ = await select_vars(provider, card_id)
    ilgili = await select_ilgili(provider, card_id)
    by_color: dict[str, list[dict]] = {}
    for v in vars_:
        by_color.setdefault(_color_of(v) or "?", []).append(v)
    return {
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "old_card_id": int(card_id),
        "model": _model_code(card),
        "card": card,
        "variations": vars_,
        "ilgili": ilgili,
        "colors": {k: len(v) for k, v in by_color.items()},
        "total_stock": sum(float(pick(v, "StokAdedi") or 0) for v in vars_),
    }


# ---------------------------------------------------------------------------
# live storefront check
# ---------------------------------------------------------------------------


def verify_live_color_box(live_url: str) -> dict[str, Any]:
    if not live_url.startswith("http"):
        return {"ok": False, "error": f"bad url {live_url}"}
    req = Request(live_url, headers={"User-Agent": UA})
    with urlopen(req, timeout=60) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    # productDetailModel may include variantType* on richer payloads; also check related API
    m = re.search(r"variantTypeProductType\"?\s*[:=]\s*(\d+)", html)
    has_related_tpl = "ticimax-IlgiliUrunlerSecenek" in html
    has_partial = "variantTypeRelatedProduct" in html or "productDetailRelated" in html
    # Fetch GetRelatedProducts for this product id from URL suffix
    pid_m = re.search(r"-(\d+)/?$", live_url.rstrip("/"))
    ajax: dict[str, Any] | None = None
    if pid_m:
        api = f"{SITE}/api/product/GetRelatedProducts?ProductId={pid_m.group(1)}"
        try:
            with urlopen(Request(api, headers={"User-Agent": UA, "Accept": "application/json"}), timeout=60) as r:
                ajax = json.loads(r.read().decode("utf-8"))
        except Exception as exc:
            ajax = {"error": str(exc)}
    return {
        "live_url": live_url,
        "variantTypeProductType_in_html": int(m.group(1)) if m else None,
        "has_IlgiliUrunlerSecenek_template": has_related_tpl,
        "has_productDetailRelated_hint": has_partial,
        "ajax_related_count": len((ajax or {}).get("relatedProducts") or []) if isinstance(ajax, dict) else None,
        "ajax_related_ids": [
            p.get("productId") for p in ((ajax or {}).get("relatedProducts") or [])
        ]
        if isinstance(ajax, dict)
        else None,
        "ajax_sample_variantTypeProductType": (
            ((ajax or {}).get("relatedProducts") or [{}])[0].get("variantTypeProductType")
            if isinstance(ajax, dict) and (ajax or {}).get("relatedProducts")
            else None
        ),
    }


# ---------------------------------------------------------------------------
# main flows
# ---------------------------------------------------------------------------


async def run_split(
    *,
    card_id: int | None,
    sku: str | None,
    auto: bool,
    dry_run: bool,
    min_colors: int,
    max_colors: int,
    prefer_id: int | None,
    provider: TicimaxProvider | None = None,
    touch_old_before_success: bool = True,
    close_provider: bool | None = None,
) -> dict[str, Any]:
    """
    Split one multi-color card into per-color cards.

    touch_old_before_success=False (batch fail-closed): never rename/passivate the
    old card until all new cards are verified and ilgili mesh is saved. Also skips
    the OLD-barcode rename retry path so a failed SaveUrun cannot leave the parent
    half-mutated.
    """
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    owns_provider = provider is None
    if close_provider is None:
        close_provider = owns_provider
    if owns_provider:
        provider = TicimaxProvider(get_settings())
        await provider.start()
    assert provider is not None
    result: dict[str, Any] = {
        "ok": False,
        "dry_run": dry_run,
        "steps": [],
        "new_cards": [],
        "errors": [],
        "touch_old_before_success": touch_old_before_success,
    }
    try:
        if card_id:
            target_id = int(card_id)
        elif sku:
            found = await find_card_by_sku(provider, sku)
            if not found:
                raise AbortSplit(f"SKU not found: {sku}")
            target_id = found
        elif auto:
            target_id, meta = await auto_pick_card(
                provider,
                min_colors=min_colors,
                max_colors=max_colors,
                prefer_id=prefer_id,
            )
            result["auto_pick"] = meta
        else:
            raise AbortSplit("Provide --card-id, --sku, or --auto")

        backup = await read_with_retry(
            lambda: build_backup(provider, target_id),
            label=f"build_backup({target_id})",
        )
        colors = [c for c in backup["colors"] if c and c != "?"]
        if not bool(pick(backup["card"], "Aktif")):
            raise AbortSplit(f"Card {target_id} is not active")
        if len(colors) < min_colors:
            raise AbortSplit(
                f"Card {target_id} has {len(colors)} colors {colors}; need >= {min_colors}"
            )

        model = backup["model"]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = OUT_DIR / f"{model}-{target_id}-backup-{stamp}.json"
        backup_path.write_text(
            json.dumps(backup, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        result["old_card_id"] = target_id
        result["model"] = model
        result["backup_path"] = str(backup_path)
        result["rollback_cmd"] = (
            f'python scripts/ticimax_color_split.py --rollback "{backup_path}"'
        )
        logger.info("Backup written %s colors=%s", backup_path, colors)

        # Group + image dedupe (abort before any write if a color has 0 unique imgs)
        by_color: dict[str, list[dict]] = {}
        for v in backup["variations"]:
            by_color.setdefault(_color_of(v) or "?", []).append(v)
        if "?" in by_color:
            raise AbortSplit("Some variations have no Renk ozellik; abort")

        proposals: list[dict[str, Any]] = []
        for color in sorted(by_color.keys(), key=lambda c: _ascii_slug(c)):
            vars_c = by_color[color]
            # first-seen URL order across sizes
            urls: list[str] = []
            for v in sorted(vars_c, key=_size_of):
                for u in _image_urls_from(v):
                    if u not in urls:
                        urls.append(u)
            # also include card-level images only if variation had none? No — per-color from vars
            dedupe = dedupe_images_first_seen(urls)
            stock_code = _proposed_stock_code(model, color)
            urun_adi = _proposed_urun_adi(backup["card"], model, color)
            proposals.append(
                {
                    "color": color,
                    "stock_code": stock_code,
                    "urun_adi": urun_adi,
                    "source_vars": vars_c,
                    "expected_barcodes": [as_str(pick(v, "Barkod")) for v in vars_c],
                    "expected_stock": sum(float(pick(v, "StokAdedi") or 0) for v in vars_c),
                    "images": dedupe,
                }
            )
            logger.info(
                "Color %s -> %s imgs %s→%s stock=%s vars=%s borderline=%s dropped_dhash=%s",
                color,
                stock_code,
                dedupe["source_count"],
                dedupe["unique_count"],
                proposals[-1]["expected_stock"],
                len(vars_c),
                len(dedupe.get("borderline_duplicates") or []),
                len(dedupe.get("dropped_perceptual") or []),
            )

        result["proposals"] = [
            {
                "color": p["color"],
                "stock_code": p["stock_code"],
                "urun_adi": p["urun_adi"],
                "unique_images": p["images"]["unique_count"],
                "image_urls": p["images"]["unique_urls"],
                "expected_stock": p["expected_stock"],
                "expected_barcodes": p["expected_barcodes"],
            }
            for p in proposals
        ]

        # Proposed TedarikciKodu uniqueness (within batch + against live Ticimax)
        proposed_codes = [p["stock_code"] for p in proposals]
        if len(proposed_codes) != len(set(c.upper() for c in proposed_codes)):
            raise AbortSplit(f"Duplicate proposed TedarikciKodu in proposals: {proposed_codes}")
        live_cards = await read_with_retry(
            lambda: provider.list_product_cards(page_size=100),
            label="list_product_cards",
        )
        # Only active cards block reuse — passivated pilots (rollback) may keep old codes.
        existing_skus = {
            (c.sku or "").strip().upper()
            for c in live_cards
            if c.sku and bool(getattr(c, "active", True))
        }
        clashes = [c for c in proposed_codes if c.upper() in existing_skus]
        if clashes:
            raise AbortSplit(
                f"TedarikciKodu already exists on Ticimax (abort before write): {clashes}"
            )
        result["steps"].append(
            {"tedarikci_kodu_unique_ok": proposed_codes, "checked_against": len(existing_skus)}
        )

        if dry_run:
            result["ok"] = True
            result["steps"].append({"dry_run": True})
            out = OUT_DIR / f"{model}-{target_id}-dryrun-{stamp}.json"
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            result["result_path"] = str(out)
            logger.info("DRY-RUN OK -> %s", out)
            return result

        # Build SOAP objects (validates Beden-only ozellikler)
        built = []
        for prop in proposals:
            card_obj = _build_card(
                provider,
                source_card=backup["card"],
                stock_code=prop["stock_code"],
                urun_adi=prop["urun_adi"],
                image_urls=prop["images"]["unique_urls"],
                source_vars=prop["source_vars"],
            )
            assert int(getattr(card_obj, "ID", 0) or 0) == 0
            for var in card_obj.Varyasyonlar.Varyasyon:
                assert int(getattr(var, "ID", 0) or 0) == 0
                assert list(getattr(var.Resimler, "string", []) or []) == []
            built.append((prop, card_obj))

        async def create_all() -> list[dict]:
            outs = []
            for prop, card_obj in built:
                # New cards: SaveUrun only (ID=0). Never UrunResimYukle wipe.
                assert int(getattr(card_obj, "ID", 0) or 0) == 0
                logger.info("SaveUrun %s (no wipe path)", prop["stock_code"])
                try:
                    # Intentionally no retry — blind SaveUrun retry can create duplicates.
                    raw = await save_urun(provider, card_obj)
                except Exception as exc:
                    raise AbortSplit(
                        f"SaveUrun failed for {prop['stock_code']}: {exc}"
                    ) from exc
                outs.append({"stock_code": prop["stock_code"], "raw": raw})
                result["steps"].append(
                    {
                        "save_urun": prop["stock_code"],
                        "raw_id_hint": _new_id_from_save(raw, prop["stock_code"]),
                    }
                )
            return outs

        try:
            save_outs = await create_all()
        except AbortSplit as first_exc:
            msg = str(first_exc).lower()
            if any(
                token in msg
                for token in ("renk", "özellik", "ozellik", "eksecenek", "ek seçenek")
            ) and "barkod" not in msg:
                raise AbortSplit(
                    "SaveUrun rejected Beden-only Ozellikler (Renk appears required). "
                    f"Detail: {first_exc}"
                ) from first_exc
            if not touch_old_before_success:
                # Fail-closed batch: leave old card untouched.
                raise AbortSplit(
                    f"SaveUrun failed; old card left active (fail-closed): {first_exc}"
                ) from first_exc
            logger.warning("SaveUrun failed (%s); trying OLD- rename then retry", first_exc)
            result["steps"].append({"save_urun_first_error": str(first_exc)})
            renamed = await rename_barcodes_old(provider, backup["variations"])
            result["steps"].append({"renamed_old_barcodes_before_retry": renamed})
            try:
                built.clear()
                for prop in proposals:
                    card_obj = _build_card(
                        provider,
                        source_card=backup["card"],
                        stock_code=prop["stock_code"],
                        urun_adi=prop["urun_adi"],
                        image_urls=prop["images"]["unique_urls"],
                        source_vars=prop["source_vars"],
                    )
                    built.append((prop, card_obj))
                save_outs = await create_all()
            except Exception as exc2:
                logger.error("Retry failed; restoring barcodes from backup")
                await restore_barcodes(provider, backup["variations"])
                result["steps"].append({"rollback_barcodes_restored": True})
                raise AbortSplit(f"SaveUrun retry failed: {exc2}") from exc2

        created_ids: list[int] = []
        by_stock_save = {s["stock_code"]: s["raw"] for s in save_outs}
        expected_total_barcodes = sum(len(p["expected_barcodes"]) for p in proposals)
        expected_total_stock = sum(float(p["expected_stock"]) for p in proposals)

        for prop, _obj in built:
            cid = await resolve_new_card_id(
                provider,
                stock_code=prop["stock_code"],
                urun_adi=prop["urun_adi"],
                save_raw=by_stock_save[prop["stock_code"]],
            )
            created_ids.append(cid)
            card = await read_with_retry(
                lambda cid=cid: select_card(provider, cid),
                label=f"SelectUrun({cid})",
            )
            vars_ = await read_with_retry(
                lambda cid=cid: select_vars(provider, cid),
                label=f"SelectVaryasyon({cid})",
            )
            summary = _summarize_new_card(card or {}, vars_, color=prop["color"])
            summary["expected_images"] = prop["images"]["unique_count"]
            summary["expected_variations"] = len(prop["source_vars"])
            summary["expected_barcodes"] = prop["expected_barcodes"]
            summary["expected_stock"] = prop["expected_stock"]

            if summary["variation_count"] != summary["expected_variations"]:
                raise AbortSplit(
                    f"{prop['stock_code']} vars {summary['variation_count']} != {summary['expected_variations']}"
                )
            if set(summary["barcodes"]) != set(summary["expected_barcodes"]):
                raise AbortSplit(
                    f"{prop['stock_code']} barcode mismatch {summary['barcodes']} vs {summary['expected_barcodes']}"
                )
            got_stock = float(summary["total_stock"])
            if abs(got_stock - float(prop["expected_stock"])) > 0.01:
                raise AbortSplit(
                    f"{prop['stock_code']} stock {got_stock} != {prop['expected_stock']}"
                )
            for tanims in summary["ozellik_tanims"]:
                if any("renk" in t.casefold() for t in tanims):
                    raise AbortSplit(
                        f"{prop['stock_code']} still has Renk ozellik after save: {tanims}"
                    )
            if any(int(n or 0) > 0 for n in summary["variation_image_counts"]):
                logger.warning(
                    "%s variations unexpectedly have images: %s",
                    prop["stock_code"],
                    summary["variation_image_counts"],
                )
            result["new_cards"].append(summary)
            logger.info(
                "Verified %s id=%s imgs=%s/%s stock=%s url=%s",
                prop["stock_code"],
                cid,
                summary["card_image_count"],
                summary["expected_images"],
                summary["total_stock"],
                summary["live_url"],
            )

        got_total_barcodes = sum(len(c["barcodes"]) for c in result["new_cards"])
        got_total_stock = sum(float(c["total_stock"]) for c in result["new_cards"])
        if got_total_barcodes != expected_total_barcodes:
            raise AbortSplit(
                f"Total barcode count {got_total_barcodes} != {expected_total_barcodes}"
            )
        if abs(got_total_stock - expected_total_stock) > 0.01:
            raise AbortSplit(
                f"Total stock {got_total_stock} != {expected_total_stock}"
            )
        result["steps"].append(
            {
                "totals_ok": {
                    "barcodes": got_total_barcodes,
                    "stock": got_total_stock,
                }
            }
        )

        # Full-mesh ilgili — still before touching old card
        ilgili_raw = await save_ilgili_full_mesh(provider, created_ids)
        result["steps"].append(
            {"save_ilgili_full_mesh": {"ids": created_ids, "raw": ilgili_raw}}
        )
        result["ilgili_mesh"] = created_ids

        # Only now mutate the old card
        live_old = await read_with_retry(
            lambda: select_vars(provider, target_id),
            label=f"SelectVaryasyon(old:{target_id})",
        )
        renamed = await rename_barcodes_old(provider, live_old)
        result["steps"].append({"final_old_barcode_rename": renamed})
        await set_card_active(provider, target_id, False)
        result["steps"].append({"old_card_passivated": target_id})

        refreshed = []
        for summary in result["new_cards"]:
            card = await read_with_retry(
                lambda sid=summary["id"]: select_card(provider, sid),
                label=f"SelectUrun({summary['id']})",
            )
            vars_ = await read_with_retry(
                lambda sid=summary["id"]: select_vars(provider, sid),
                label=f"SelectVaryasyon({summary['id']})",
            )
            refreshed.append(
                _summarize_new_card(card or {}, vars_, color=summary.get("color", ""))
            )
        result["new_cards"] = refreshed

        # Live verify first new card
        if refreshed and refreshed[0].get("live_url"):
            live = verify_live_color_box(refreshed[0]["live_url"])
            result["live_verify"] = live
            logger.info("Live verify: %s", json.dumps(live, ensure_ascii=False))

        result["ok"] = True
        result_path = OUT_DIR / f"{model}-{target_id}-result-{stamp}.json"
        # Embed backup path into a companion pointer for rollback convenience
        result["result_path"] = str(result_path)
        # Also write a pointer next to backup listing new ids
        pointer = {
            "backup_path": str(backup_path),
            "result_path": str(result_path),
            "old_card_id": target_id,
            "new_card_ids": [c["id"] for c in refreshed],
            "rollback_cmd": result["rollback_cmd"],
        }
        # Enrich backup file with new ids for rollback
        backup["new_card_ids"] = [c["id"] for c in refreshed]
        backup["result_path"] = str(result_path)
        backup_path.write_text(
            json.dumps(backup, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        (OUT_DIR / f"{model}-{target_id}-pointer-{stamp}.json").write_text(
            json.dumps(pointer, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        result_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        logger.info("SPLIT OK -> %s", result_path)
        return result
    except Exception as exc:
        result["ok"] = False
        result["errors"].append(str(exc))
        result["errors"].append(traceback.format_exc())
        err_path = OUT_DIR / f"error-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
        err_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        result["result_path"] = str(err_path)
        logger.exception("SPLIT FAILED -> %s", err_path)
        raise
    finally:
        if close_provider:
            await provider.aclose()


def _load_batch_queue(queue_source: Path) -> list[dict[str, Any]]:
    data = json.loads(queue_source.read_text(encoding="utf-8"))
    cards = data.get("cards") or []
    out = []
    for c in cards:
        cid = int(c["card_id"])
        if cid in ALREADY_SPLIT_OLD or cid in ALREADY_SPLIT_NEW:
            continue
        out.append(
            {
                "card_id": cid,
                "sku": c.get("sku"),
                "name": c.get("name"),
                "n_colors": c.get("n_colors"),
                "colors": c.get("colors"),
            }
        )
    return out


def _empty_batch_state(queue: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "queue": [q["card_id"] for q in queue],
        "consecutive_failures": 0,
        "cards": {
            str(q["card_id"]): {
                "status": "pending",
                "sku": q.get("sku"),
                "name": q.get("name"),
                "n_colors": q.get("n_colors"),
                "colors": q.get("colors"),
                "old_card_id": q["card_id"],
                "new_card_ids": [],
                "photo_counts": [],
                "expected_stock": None,
                "got_stock": None,
                "stock_ok": None,
                "error": None,
                "backup_path": None,
                "result_path": None,
                "finished_at": None,
            }
            for q in queue
        },
    }


def _load_or_init_state(state_file: Path, queue: list[dict[str, Any]]) -> dict[str, Any]:
    if state_file.is_file():
        state = json.loads(state_file.read_text(encoding="utf-8"))
        # Ensure new queue ids appear as pending without wiping completed
        for q in queue:
            key = str(q["card_id"])
            if key not in state.setdefault("cards", {}):
                state["cards"][key] = {
                    "status": "pending",
                    "sku": q.get("sku"),
                    "name": q.get("name"),
                    "n_colors": q.get("n_colors"),
                    "colors": q.get("colors"),
                    "old_card_id": q["card_id"],
                    "new_card_ids": [],
                    "photo_counts": [],
                    "expected_stock": None,
                    "got_stock": None,
                    "stock_ok": None,
                    "error": None,
                    "backup_path": None,
                    "result_path": None,
                    "finished_at": None,
                }
        state["queue"] = [q["card_id"] for q in queue]
        return state
    return _empty_batch_state(queue)


def _save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = state_file.with_suffix(state_file.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(state_file)


async def run_batch(
    *,
    state_file: Path,
    queue_source: Path,
    limit: int | None,
    delay: float,
    min_colors: int,
    dry_run: bool,
    stop_after_consecutive_failures: int = 3,
) -> dict[str, Any]:
    queue = _load_batch_queue(queue_source)
    if not queue:
        raise AbortSplit(f"No cards in queue source {queue_source}")
    state = _load_or_init_state(state_file, queue)
    _save_state(state_file, state)

    provider = TicimaxProvider(get_settings())
    await provider.start()
    ran: list[dict[str, Any]] = []
    consecutive_failures = int(state.get("consecutive_failures") or 0)
    processed = 0
    try:
        for q in queue:
            if limit is not None and processed >= int(limit):
                break
            key = str(q["card_id"])
            entry = state["cards"][key]
            if entry.get("status") == "completed":
                logger.info("Skip completed card %s %s", q["card_id"], q.get("sku"))
                continue

            processed += 1
            logger.info(
                "=== BATCH card %s/%s id=%s sku=%s ===",
                processed,
                limit or len(queue),
                q["card_id"],
                q.get("sku"),
            )
            entry["status"] = "pending"
            entry["error"] = None
            _save_state(state_file, state)

            try:
                result = await run_split(
                    card_id=int(q["card_id"]),
                    sku=None,
                    auto=False,
                    dry_run=dry_run,
                    min_colors=min_colors,
                    max_colors=99,
                    prefer_id=None,
                    provider=provider,
                    touch_old_before_success=False,
                    close_provider=False,
                )
                new_cards = result.get("new_cards") or []
                expected_stock = sum(
                    float(p.get("expected_stock") or 0)
                    for p in (result.get("proposals") or [])
                )
                got_stock = sum(float(c.get("total_stock") or 0) for c in new_cards)
                entry.update(
                    {
                        "status": "completed" if result.get("ok") else "failed",
                        "new_card_ids": [c.get("id") for c in new_cards],
                        "photo_counts": [
                            {
                                "id": c.get("id"),
                                "color": c.get("color"),
                                "imgs": c.get("card_image_count"),
                            }
                            for c in new_cards
                        ],
                        "expected_stock": expected_stock,
                        "got_stock": got_stock,
                        "stock_ok": abs(got_stock - expected_stock) <= 0.01,
                        "error": None
                        if result.get("ok")
                        else "; ".join(result.get("errors") or ["unknown"]),
                        "backup_path": result.get("backup_path"),
                        "result_path": result.get("result_path"),
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                        "sku": result.get("model") or entry.get("sku"),
                    }
                )
                if result.get("ok"):
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    entry["status"] = "failed"
            except Exception as exc:
                logger.exception("Batch card %s failed; leaving old card active", q["card_id"])
                entry.update(
                    {
                        "status": "failed",
                        "error": str(exc),
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
                consecutive_failures += 1

            state["consecutive_failures"] = consecutive_failures
            _save_state(state_file, state)
            ran.append({"card_id": q["card_id"], **entry})

            if consecutive_failures >= stop_after_consecutive_failures:
                logger.error(
                    "Stopping batch after %s consecutive failures",
                    consecutive_failures,
                )
                break

            if delay > 0:
                await asyncio.sleep(delay)
    finally:
        await provider.aclose()

    summary = {
        "ok": all(r.get("status") == "completed" for r in ran) if ran else False,
        "state_file": str(state_file),
        "queue_source": str(queue_source),
        "processed": len(ran),
        "limit": limit,
        "consecutive_failures": consecutive_failures,
        "completed": sum(
            1 for v in state["cards"].values() if v.get("status") == "completed"
        ),
        "failed": sum(1 for v in state["cards"].values() if v.get("status") == "failed"),
        "pending": sum(1 for v in state["cards"].values() if v.get("status") == "pending"),
        "ran": ran,
    }
    report_path = (
        OUT_DIR
        / f"batch-run-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    report_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    summary["report_path"] = str(report_path)
    return summary


async def run_rollback(backup_path: Path) -> dict[str, Any]:
    data = json.loads(backup_path.read_text(encoding="utf-8"))
    old_id = int(data["old_card_id"])
    backup_vars = data["variations"]
    new_ids = [int(x) for x in data.get("new_card_ids") or []]
    # Also try companion result
    if not new_ids and data.get("result_path"):
        rp = Path(data["result_path"])
        if rp.is_file():
            res = json.loads(rp.read_text(encoding="utf-8"))
            new_ids = [int(c["id"]) for c in res.get("new_cards") or [] if c.get("id")]

    provider = TicimaxProvider(get_settings())
    await provider.start()
    out: dict[str, Any] = {"ok": False, "old_card_id": old_id, "new_card_ids": new_ids}
    try:
        logger.info("Restoring barcodes on card %s", old_id)
        await restore_barcodes(provider, backup_vars)
        await set_card_active(provider, old_id, True)
        for cid in new_ids:
            await set_card_active(provider, cid, False)
            logger.info("Passivated split card %s", cid)
        out["ok"] = True
        out["message"] = "Old card restored + activated; split cards passivated (no DeleteUrun)."
        logger.info("Rollback complete")
        return out
    finally:
        await provider.aclose()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ticimax per-color card split")
    p.add_argument("--card-id", type=int, default=None)
    p.add_argument("--sku", type=str, default=None)
    p.add_argument("--auto", action="store_true")
    p.add_argument("--prefer-id", type=int, default=3681, help="Preferred card for --auto")
    p.add_argument("--min-colors", type=int, default=3)
    p.add_argument("--max-colors", type=int, default=4)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--rollback", type=str, default=None, help="Path to backup JSON")
    p.add_argument(
        "--batch",
        action="store_true",
        help="Resumable batch over remaining multi-color queue",
    )
    p.add_argument(
        "--state-file",
        type=str,
        default=str(DEFAULT_STATE_FILE),
        help="Checkpoint JSON for --batch",
    )
    p.add_argument(
        "--queue-source",
        type=str,
        default=str(DEFAULT_QUEUE_SOURCE),
        help="Dry-run structure JSON listing remaining multi-color cards",
    )
    p.add_argument("--limit", type=int, default=None, help="Max cards to process this run")
    p.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Seconds to sleep between cards in --batch",
    )
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.rollback:
        out = asyncio.run(run_rollback(Path(args.rollback)))
        print(json.dumps(out, ensure_ascii=False, indent=2))
        if not out.get("ok"):
            raise SystemExit(1)
        return

    if args.batch:
        out = asyncio.run(
            run_batch(
                state_file=Path(args.state_file),
                queue_source=Path(args.queue_source),
                limit=args.limit,
                delay=float(args.delay),
                min_colors=min(2, int(args.min_colors)),
                dry_run=args.dry_run,
            )
        )
        print("\n=== BATCH COLOR SPLIT ===")
        print(
            f"processed={out.get('processed')} completed={out.get('completed')} "
            f"failed={out.get('failed')} pending={out.get('pending')} "
            f"consec_fail={out.get('consecutive_failures')}"
        )
        print(f"state={out.get('state_file')}")
        print(f"report={out.get('report_path')}")
        print(
            f"{'old_id':>8} {'sku':<12} {'status':<10} {'new_ids':<28} "
            f"{'photos':<18} {'stock_ok':<8} error"
        )
        for r in out.get("ran") or []:
            photos = ",".join(
                f"{p.get('color')}:{p.get('imgs')}" for p in (r.get("photo_counts") or [])
            )
            new_ids = ",".join(str(x) for x in (r.get("new_card_ids") or []))
            print(
                f"{r.get('card_id'):>8} {str(r.get('sku') or '-'):<12} "
                f"{str(r.get('status') or '-'):<10} {new_ids:<28} "
                f"{photos:<18} {str(r.get('stock_ok')):<8} "
                f"{(r.get('error') or '')[:80]}"
            )
        if out.get("failed") or not out.get("ran"):
            # Exit non-zero if this run had failures; completed-only resume is ok.
            if any(r.get("status") == "failed" for r in (out.get("ran") or [])):
                raise SystemExit(1)
        return

    out = asyncio.run(
        run_split(
            card_id=args.card_id,
            sku=args.sku,
            auto=args.auto,
            dry_run=args.dry_run,
            min_colors=args.min_colors,
            max_colors=args.max_colors,
            prefer_id=args.prefer_id,
        )
    )
    # Print compact table
    print("\n=== COLOR SPLIT RESULT ===")
    print(f"ok={out.get('ok')} old_card={out.get('old_card_id')} model={out.get('model')}")
    print(f"backup={out.get('backup_path')}")
    print(f"rollback: {out.get('rollback_cmd')}")
    for c in out.get("new_cards") or []:
        print(
            f"  {c.get('color')}: id={c.get('id')} imgs={c.get('card_image_count')} "
            f"stock={c.get('total_stock')} url={c.get('live_url')}"
        )
    if out.get("live_verify"):
        print("live_verify:", json.dumps(out["live_verify"], ensure_ascii=False))
    if not out.get("ok"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
