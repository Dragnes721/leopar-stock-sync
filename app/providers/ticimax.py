from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from zeep import AsyncClient
from zeep.cache import SqliteCache
from zeep.exceptions import Fault
from zeep.transports import AsyncTransport

from app.config import Settings
from app.providers.base import EcommerceProvider
from app.providers.dto import (
    OrderDTO,
    OrderItemDTO,
    ProductCardDTO,
    VariationDTO,
    normalize_barcode,
)
from app.providers.soap_util import (
    as_bool,
    as_int,
    as_list,
    as_money,
    as_str,
    brand_name,
    describe_operations,
    element_names,
    fill_type,
    find_xsd_type,
    first_image,
    operation_names,
    pick,
    serialize,
)


def _gross_price(net_or_gross: Decimal, tax_rate: int, tax_included: bool) -> Decimal:
    """Normalize Ticimax prices to KDV-included for POS/etiket."""
    if tax_included or tax_rate <= 0:
        return as_money(net_or_gross) or Decimal("0.00")
    gross = net_or_gross * (Decimal("100") + Decimal(tax_rate)) / Decimal("100")
    return as_money(gross) or Decimal("0.00")

logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
_MAX_PAGES = 200
_SIZE_EXACT = {"numara", "beden", "size"}
_SIZE_HINTS = ("numara", "beden", "size", "ayak")
_COLOR_HINTS = ("renk", "color", "colour")
_STOCK_FLAG = "StokAdediGuncelle"
_REQUIRED_URUN = ("SelectUrun", "SelectVaryasyon", "VaryasyonGuncelle")
_REQUIRED_SIPARIS = ("SelectSiparis", "SetSiparisAktarildi")
_EMPTY_ORDERS_FAULT = "tedarikçiye bağlı siparişler bulunamadı"
_ORDER_LOOKBACK_DAYS = 14
_ISTANBUL = ZoneInfo("Europe/Istanbul")
_CANCELLED_DURUM = 8


def is_empty_orders_fault(exc: BaseException) -> bool:
    """True only for the exact Ticimax empty-result Fault with -1 filters."""
    raw = str(getattr(exc, "message", None) or exc).strip()
    normalized = raw.casefold().rstrip(".")
    return normalized == _EMPTY_ORDERS_FAULT


def pending_order_filter_values(
    *,
    now: datetime | None = None,
    lookback_days: int = _ORDER_LOOKBACK_DAYS,
) -> dict[str, object]:
    current = now or datetime.now(_ISTANBUL)
    if current.tzinfo is None:
        current = current.replace(tzinfo=_ISTANBUL)
    return {
        "EntegrasyonAktarildi": 0,
        "IptalEdilmisUrunler": False,
        "UrunGetir": True,
        "OdemeGetir": True,
        "SiparisDurumu": -1,
        "OdemeDurumu": -1,
        "OdemeTipi": -1,
        "OdemeTamamlandi": -1,
        "SiparisTarihiBas": current - timedelta(days=lookback_days),
        "SiparisTarihiSon": current + timedelta(days=1),
    }


def soap_page_fingerprint(page: list[dict[str, Any]]) -> str:
    if not page:
        return ""
    first = page[0]
    last = page[-1]
    first_id = first.get("ID", first.get("Id", first.get("Barkod", first.get("SiparisID"))))
    last_id = last.get("ID", last.get("Id", last.get("Barkod", last.get("SiparisID"))))
    return f"{first_id}|{last_id}|{len(page)}"


def order_is_cancelled(*, status_code: int | None, status_text: str) -> bool:
    if status_code == _CANCELLED_DURUM:
        return True
    folded = (
        (status_text or "")
        .replace("İ", "i")
        .replace("I", "ı")
        .casefold()
    )
    return "iptal" in folded


class TicimaxProvider(EcommerceProvider):
    """zeep.AsyncClient + httpx.AsyncClient. Senkron zeep.Client yok."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http: httpx.AsyncClient | None = None
        self._wsdl_http: httpx.Client | None = None
        self._transport: AsyncTransport | None = None
        self._urun: AsyncClient | None = None
        self._siparis: AsyncClient | None = None
        self._urun_ops: set[str] = set()
        self._siparis_ops: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self._settings.ticimax_enabled

    async def start(self) -> None:
        if not self.enabled:
            logger.info("Ticimax provider disabled (TICIMAX_DOMAIN / TICIMAX_UYE_KODU empty)")
            return
        if self._urun is not None:
            return

        timeout = httpx.Timeout(self._settings.ticimax_soap_timeout_seconds)
        cache_path = Path(self._settings.ticimax_wsdl_cache_path)
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        self._http = httpx.AsyncClient(timeout=timeout)
        self._wsdl_http = httpx.Client(timeout=timeout)
        self._transport = AsyncTransport(
            client=self._http,
            wsdl_client=self._wsdl_http,
            cache=SqliteCache(path=str(cache_path), timeout=86400 * 7),
            timeout=self._settings.ticimax_soap_timeout_seconds,
            operation_timeout=self._settings.ticimax_soap_timeout_seconds,
        )

        urun_url = self._settings.ticimax_urun_wsdl_url
        siparis_url = self._settings.ticimax_siparis_wsdl_url
        logger.info("Loading Ticimax WSDL urun=%s siparis=%s", urun_url, siparis_url)

        transport = self._transport
        self._urun = await asyncio.to_thread(AsyncClient, urun_url, transport=transport)
        self._siparis = await asyncio.to_thread(AsyncClient, siparis_url, transport=transport)
        self._urun_ops = operation_names(self._urun)
        self._siparis_ops = operation_names(self._siparis)
        missing = [name for name in _REQUIRED_URUN if name not in self._urun_ops]
        missing += [name for name in _REQUIRED_SIPARIS if name not in self._siparis_ops]
        if missing:
            raise RuntimeError(f"Ticimax WSDL missing operations: {missing}")
        logger.info(
            "Ticimax SOAP ready urun_ops=%s siparis_ops=%s",
            len(self._urun_ops),
            len(self._siparis_ops),
        )

    async def aclose(self) -> None:
        self._urun = None
        self._siparis = None
        self._urun_ops = set()
        self._siparis_ops = set()
        transport = self._transport
        self._transport = None
        self._http = None
        self._wsdl_http = None
        if transport is None:
            return
        aclose = getattr(transport, "aclose", None)
        if callable(aclose):
            await aclose()
            return
        client = getattr(transport, "client", None)
        if client is not None:
            await client.aclose()
        wsdl_client = getattr(transport, "wsdl_client", None)
        if wsdl_client is not None:
            wsdl_client.close()

    async def probe_raw_product_cards(self, *, limit: int = 2) -> list[dict[str, Any]]:
        urun, _siparis = self._require_clients()
        filtre = self._make(
            urun,
            "UrunFiltre",
            {
                "Aktif": -1,
                "Firsat": -1,
                "Indirimli": -1,
                "Vitrin": -1,
                "KategoriID": 0,
                "MarkaID": 0,
                "UrunKartiID": 0,
                "TedarikciID": 0,
            },
        )
        return await self._paged(
            urun,
            "SelectUrun",
            filtre=filtre,
            sayfalama_type="UrunSayfalama",
            page_start=0,
            page_size=max(limit, 1),
            unwrap=("UrunKarti",),
            max_records=limit,
        )

    async def probe_raw_variations(self, *, limit: int = 2, barcode: str | None = None) -> list[dict[str, Any]]:
        urun, _siparis = self._require_clients()
        filtre = self._make(
            urun,
            "VaryasyonFiltre",
            {
                "Aktif": -1,
                "Barkod": normalize_barcode(barcode),
                "StokKodu": "",
                "UrunID": -1,
                "UrunKartiID": -1,
            },
        )
        return await self._paged(
            urun,
            "SelectVaryasyon",
            filtre=filtre,
            sayfalama_type="UrunSayfalama",
            page_start=0,
            page_size=max(limit, 1),
            unwrap=("Varyasyon",),
            max_records=limit,
        )

    def wsdl_report(self) -> dict[str, Any]:
        urun, siparis = self._require_clients()
        return {
            "urun_url": self._settings.ticimax_urun_wsdl_url,
            "siparis_url": self._settings.ticimax_siparis_wsdl_url,
            "urun_operations": describe_operations(urun),
            "siparis_operations": describe_operations(siparis),
        }

    def _require_clients(self) -> tuple[AsyncClient, AsyncClient]:
        if self._urun is None or self._siparis is None:
            raise RuntimeError("TicimaxProvider.start() called before use, or provider disabled")
        return self._urun, self._siparis

    def _uye_kodu(self) -> str:
        return self._settings.ticimax_uye_kodu.strip()

    async def _call(self, client: AsyncClient, operation: str, *args: Any, **kwargs: Any) -> Any:
        method = getattr(client.service, operation, None)
        if method is None:
            raise AttributeError(f"SOAP operation not found: {operation}")
        return await method(*args, **kwargs)

    def _make(self, client: AsyncClient, type_name: str, mapping: dict[str, Any]) -> Any:
        return fill_type(find_xsd_type(client, type_name), mapping)

    def _paging(self, client: AsyncClient, type_name: str, start: int, size: int) -> Any:
        return self._make(
            client,
            type_name,
            {
                "BaslangicIndex": start,
                "KayitSayisi": size,
                "SiralamaDegeri": "ID",
                "SiralamaDeger": "ID",
                "SiralamaYonu": "ASC",
            },
        )

    async def _paged(
        self,
        client: AsyncClient,
        operation: str,
        *,
        filtre: Any,
        sayfalama_type: str,
        page_start: int,
        page_size: int,
        unwrap: tuple[str, ...],
        max_records: int | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        start = max(0, page_start)
        chunk = max(1, min(page_size, 500))
        seen_pages: set[str] = set()
        pages = 0
        while True:
            pages += 1
            if pages > _MAX_PAGES:
                logger.warning(
                    "SOAP %s paging stopped at max_pages=%s start=%s collected=%s",
                    operation,
                    _MAX_PAGES,
                    start,
                    len(rows),
                )
                return rows
            sayfa = self._paging(client, sayfalama_type, start, chunk)
            raw = await self._call(client, operation, self._uye_kodu(), filtre, sayfa)
            page = [item for item in as_list(serialize(raw), *unwrap) if isinstance(item, dict)]
            fingerprint = soap_page_fingerprint(page)
            if fingerprint and fingerprint in seen_pages:
                logger.warning(
                    "SOAP %s paging repeated page fingerprint=%s start=%s; stopping",
                    operation,
                    fingerprint,
                    start,
                )
                return rows
            if fingerprint:
                seen_pages.add(fingerprint)
            rows.extend(page)
            if max_records is not None and len(rows) >= max_records:
                return rows[:max_records]
            if len(page) < chunk:
                return rows
            start += chunk

    async def list_product_cards(
        self,
        *,
        page_start: int = 0,
        page_size: int = _PAGE_SIZE,
    ) -> list[ProductCardDTO]:
        return await self._list_product_cards(page_start=page_start, page_size=page_size)

    async def _list_product_cards(
        self,
        *,
        page_start: int = 0,
        page_size: int = _PAGE_SIZE,
        max_records: int | None = None,
    ) -> list[ProductCardDTO]:
        urun, _siparis = self._require_clients()
        filtre = self._make(
            urun,
            "UrunFiltre",
            {
                "Aktif": -1,
                "Firsat": -1,
                "Indirimli": -1,
                "Vitrin": -1,
                "KategoriID": 0,
                "MarkaID": 0,
                "UrunKartiID": 0,
                "TedarikciID": 0,
            },
        )
        cards = await self._paged(
            urun,
            "SelectUrun",
            filtre=filtre,
            sayfalama_type="UrunSayfalama",
            page_start=page_start,
            page_size=page_size,
            unwrap=("UrunKarti",),
            max_records=max_records,
        )
        mapped = [self._map_product_card(card) for card in cards]
        return [item for item in mapped if item is not None]

    async def list_variations(
        self,
        *,
        barcode: str | None = None,
        product_card_id: int | None = None,
        page_start: int = 0,
        page_size: int = _PAGE_SIZE,
    ) -> list[VariationDTO]:
        rows, _skipped_n, _samples = await self.list_variations_detailed(
            barcode=barcode,
            product_card_id=product_card_id,
            page_start=page_start,
            page_size=page_size,
        )
        return rows

    async def list_variations_detailed(
        self,
        *,
        barcode: str | None = None,
        product_card_id: int | None = None,
        page_start: int = 0,
        page_size: int = _PAGE_SIZE,
        max_records: int | None = None,
    ) -> tuple[list[VariationDTO], int, list[str]]:
        return await self._list_variations(
            barcode=barcode,
            product_card_id=product_card_id,
            page_start=page_start,
            page_size=page_size,
            max_records=max_records,
        )

    async def _list_variations(
        self,
        *,
        barcode: str | None = None,
        product_card_id: int | None = None,
        page_start: int = 0,
        page_size: int = _PAGE_SIZE,
        max_records: int | None = None,
    ) -> tuple[list[VariationDTO], int, list[str]]:
        urun, _siparis = self._require_clients()
        code = normalize_barcode(barcode)
        card_id = int(product_card_id) if product_card_id else -1
        filtre = self._make(
            urun,
            "VaryasyonFiltre",
            {
                "Aktif": -1,
                "Barkod": code,
                "StokKodu": "",
                "UrunID": -1,
                "UrunKartiID": card_id,
            },
        )
        rows = await self._paged(
            urun,
            "SelectVaryasyon",
            filtre=filtre,
            sayfalama_type="UrunSayfalama",
            page_start=page_start,
            page_size=page_size,
            unwrap=("Varyasyon",),
            max_records=max_records,
        )
        mapped: list[VariationDTO] = []
        skipped_n = 0
        samples: list[str] = []
        for row in rows:
            dto = self._map_variation(row)
            if dto is None:
                skipped_n += 1
                logger.warning(
                    "Ticimax variation skipped: empty barcode id=%s",
                    pick(row, "ID"),
                )
                if len(samples) < 10:
                    name = as_str(pick(row, "UrunAdi")) or "?"
                    sku = as_str(pick(row, "StokKodu", "TedarikciKodu")) or "?"
                    samples.append(f"{name} / {sku}")
                continue
            mapped.append(dto)
        return mapped, skipped_n, samples

    async def get_variation_by_barcode(self, barcode: str) -> VariationDTO | None:
        code = normalize_barcode(barcode)
        if not code:
            logger.warning("Ticimax get_variation_by_barcode skipped: empty barcode")
            return None
        rows, _skipped_n, _samples = await self._list_variations(
            barcode=code, page_size=20, max_records=5
        )
        matches = [row for row in rows if row.barcode == code] or list(rows)
        if not matches:
            return None
        # Same dedupe rule as catalog pull: active first, then higher external_id.
        matches.sort(
            key=lambda row: (1 if row.active else 0, row.external_id or 0),
            reverse=True,
        )
        if len(matches) > 1:
            logger.warning(
                "duplicate_ticimax_barcode barcode=%s kept_id=%s dropped=%s",
                code,
                matches[0].external_id,
                [row.external_id for row in matches[1:]],
            )
        return matches[0]

    async def push_stock(
        self,
        barcode: str,
        quantity: int,
        *,
        variation_id: int | None = None,
    ) -> int:
        code = normalize_barcode(barcode)
        if not code:
            raise ValueError("push_stock requires a barcode")
        qty = max(0, int(quantity))
        resolved_id = variation_id
        if resolved_id is None:
            found = await self.get_variation_by_barcode(code)
            if found is None or found.external_id is None:
                raise LookupError("Barkod Ticimax'ta bulunamadı")
            resolved_id = found.external_id

        urun, _siparis = self._require_clients()
        varyasyon = self._make(
            urun,
            "Varyasyon",
            {"ID": int(resolved_id), "StokAdedi": float(qty)},
        )
        ayar = self._stock_only_ayar(urun)
        logger.info(
            "Ticimax VaryasyonGuncelle stock-only id=%s barcode=%s qty=%s",
            resolved_id,
            code,
            qty,
        )
        await self._call(urun, "VaryasyonGuncelle", self._uye_kodu(), varyasyon, ayar)
        return int(resolved_id)

    async def refresh_variation_price(self, barcode: str) -> VariationDTO | None:
        return await self.get_variation_by_barcode(barcode)

    async def list_pending_orders(self) -> list[OrderDTO]:
        return await self._list_orders(entegrasyon_aktarildi=0)

    async def get_order_by_id(self, order_id: str) -> OrderDTO | None:
        siparis_id = as_int(order_id)
        if siparis_id is None:
            return None
        _urun, siparis = self._require_clients()
        mapping = pending_order_filter_values(lookback_days=30)
        mapping["EntegrasyonAktarildi"] = -1
        mapping["SiparisID"] = siparis_id
        filtre = self._make(siparis, "WebSiparisFiltre", mapping)
        try:
            rows = await self._paged(
                siparis,
                "SelectSiparis",
                filtre=filtre,
                sayfalama_type="WebSiparisSayfalama",
                page_start=0,
                page_size=_PAGE_SIZE,
                unwrap=("WebSiparis",),
                max_records=20,
            )
        except Fault as exc:
            if is_empty_orders_fault(exc):
                logger.warning(
                    "SelectSiparis empty-result fault siparis=%s: %s",
                    siparis_id,
                    exc,
                )
                return None
            logger.error("SelectSiparis SOAP Fault siparis=%s: %s", siparis_id, exc)
            raise
        except Exception:
            logger.exception("SelectSiparis connection/API error siparis=%s", siparis_id)
            raise
        for row in rows:
            order = self._map_order(row)
            if order is not None and order.external_id == str(siparis_id):
                return order
        return None

    async def _list_orders(
        self,
        *,
        entegrasyon_aktarildi: int,
        max_records: int | None = None,
    ) -> list[OrderDTO]:
        _urun, siparis = self._require_clients()
        mapping = pending_order_filter_values()
        mapping["EntegrasyonAktarildi"] = entegrasyon_aktarildi
        filtre = self._make(siparis, "WebSiparisFiltre", mapping)
        try:
            rows = await self._paged(
                siparis,
                "SelectSiparis",
                filtre=filtre,
                sayfalama_type="WebSiparisSayfalama",
                page_start=0,
                page_size=_PAGE_SIZE,
                unwrap=("WebSiparis",),
                max_records=max_records,
            )
        except Fault as exc:
            # -1 status filters can still surface this exact Fault when the
            # supplier-scoped üye kodu has zero matching orders.
            if is_empty_orders_fault(exc):
                logger.warning("SelectSiparis empty-result fault: %s", exc)
                return []
            logger.error("SelectSiparis SOAP Fault: %s", exc)
            raise
        except Exception:
            logger.exception("SelectSiparis connection/API error")
            raise
        mapped: list[OrderDTO] = []
        for row in rows:
            order = self._map_order(row)
            if order is not None:
                mapped.append(order)
        return mapped

    async def mark_order_exported(self, order_id: str) -> None:
        _urun, siparis = self._require_clients()
        siparis_id = as_int(order_id)
        if siparis_id is None:
            raise ValueError(f"invalid SiparisID: {order_id!r}")
        await self._call(siparis, "SetSiparisAktarildi", self._uye_kodu(), siparis_id)

    def _stock_only_ayar(self, client: AsyncClient) -> Any:
        xsd = find_xsd_type(client, "VaryasyonAyar")
        obj = xsd()
        flags: dict[str, bool] = {}
        for name in sorted(element_names(xsd)):
            wanted = name == _STOCK_FLAG
            flags[name] = wanted
            try:
                setattr(obj, name, wanted)
            except Exception:
                continue
        if _STOCK_FLAG not in flags:
            raise RuntimeError("VaryasyonAyar.StokAdediGuncelle missing from WSDL")
        true_flags = [name for name, value in flags.items() if value]
        if true_flags != [_STOCK_FLAG]:
            raise RuntimeError(f"stock-only ayar leaked flags: {true_flags}")
        logger.info("Ticimax VaryasyonAyar stock-only flags=%s", flags)
        return obj

    def _map_product_card(self, card: dict[str, Any]) -> ProductCardDTO | None:
        card_id = as_int(pick(card, "ID", "Id", "UrunKartiID"))
        name = as_str(pick(card, "UrunAdi", "Ad", "Tanim"))
        if card_id is None or not name:
            logger.warning("Ticimax UrunKarti skipped: id=%s name=%r", card_id, name)
            return None
        nested = as_list(pick(card, "Varyasyonlar", "Varyasyon"), "Varyasyon")
        variant_ids: list[int] = []
        barcodes: list[str] = []
        tax = 0
        tax_included = True
        # Prefer card TedarikciKodu (CRL1005-SIYAH) over nested size-level StokKodu.
        tedarikci = as_str(pick(card, "TedarikciKodu"))
        sku = tedarikci.split("|")[-1].strip() if tedarikci else ""
        for item in nested:
            if not isinstance(item, dict):
                continue
            vid = as_int(pick(item, "ID", "Id"))
            if vid is not None:
                variant_ids.append(vid)
            code = normalize_barcode(as_str(pick(item, "Barkod")))
            if code:
                barcodes.append(code)
            if not sku:
                sku = as_str(pick(item, "StokKodu"))
            kdv = as_int(pick(item, "KdvOrani"))
            if kdv:
                tax = kdv
            tax_included = as_bool(pick(item, "KdvDahil"), tax_included)
        if not sku:
            sku = f"TX-{card_id}"
        return ProductCardDTO(
            external_id=card_id,
            name=name,
            sku=sku,
            brand=brand_name(card),
            main_category=as_str(pick(card, "AnaKategori")) or "-",
            image_url=first_image(pick(card, "Resimler")),
            active=as_bool(pick(card, "Aktif"), True),
            tax_rate=tax,
            tax_included=tax_included,
            variant_ids=variant_ids,
            variant_barcodes=barcodes,
        )

    def _map_variation(self, row: dict[str, Any]) -> VariationDTO | None:
        barcode = normalize_barcode(as_str(pick(row, "Barkod")))
        if not barcode:
            return None
        size, color, _pairs = parse_ozellikler(pick(row, "Ozellikler"))
        tax_rate = as_int(pick(row, "KdvOrani")) or 0
        tax_included = as_bool(pick(row, "KdvDahil"), True)
        raw_list = as_money(pick(row, "SatisFiyati")) or Decimal("0.00")
        raw_sale = as_money(pick(row, "IndirimliFiyati", "İndirimliFiyati"))
        list_price = _gross_price(raw_list, tax_rate, tax_included)
        sale_price = None
        if raw_sale is not None and raw_sale > 0:
            sale_price = _gross_price(raw_sale, tax_rate, tax_included)
            if sale_price >= list_price:
                sale_price = None
        return VariationDTO(
            barcode=barcode,
            sku=as_str(pick(row, "StokKodu", "TedarikciKodu")),
            product_name=as_str(pick(row, "UrunAdi")),
            size=size,
            color=color,
            stock=as_int(pick(row, "StokAdedi")) or 0,
            list_price=list_price,
            sale_price=sale_price,
            # After gross-up, POS always treats stored prices as tax-included.
            tax_rate=tax_rate,
            tax_included=True,
            active=as_bool(pick(row, "Aktif"), True),
            external_id=as_int(pick(row, "ID", "Id")),
            product_card_id=as_int(pick(row, "UrunKartiID", "UrunKartiId")),
        )

    def _map_order(self, row: dict[str, Any]) -> OrderDTO | None:
        order_id = as_int(pick(row, "ID", "Id", "SiparisID"))
        if order_id is None:
            return None
        occurred = pick(row, "SiparisTarihi")
        if isinstance(occurred, datetime):
            occurred_at = occurred if occurred.tzinfo else occurred.replace(tzinfo=timezone.utc)
        else:
            occurred_at = datetime.now(timezone.utc)
        status_code = as_int(pick(row, "Durum", "SiparisDurumu"))
        status_text = as_str(pick(row, "SiparisDurumu"))
        payment_type = as_int(pick(row, "OdemeTipi"))
        payment_approved = as_int(pick(row, "Onaylandi"))
        for pay in as_list(pick(row, "Odemeler"), "WebSiparisOdeme"):
            if not isinstance(pay, dict):
                continue
            if payment_type is None:
                payment_type = as_int(pick(pay, "OdemeTipi"))
            if payment_approved is None:
                payment_approved = as_int(pick(pay, "Onaylandi"))
            break
        items: list[OrderItemDTO] = []
        for item in as_list(pick(row, "Urunler"), "WebSiparisUrun"):
            if not isinstance(item, dict):
                continue
            barcode = normalize_barcode(as_str(pick(item, "Barkod")))
            qty = as_int(pick(item, "Adet", "Miktar")) or 0
            if not barcode:
                logger.warning("Ticimax order item skipped: no barcode siparis=%s", order_id)
                continue
            if qty == 0:
                continue
            items.append(
                OrderItemDTO(
                    barcode=barcode,
                    quantity=qty,
                    product_name=as_str(pick(item, "UrunAdi")) or barcode,
                    unit_price=as_money(pick(item, "Tutar", "Fiyati")) or Decimal("0.00"),
                    size=as_str(pick(item, "StokKodu")),
                )
            )
        return OrderDTO(
            external_id=str(order_id),
            occurred_at=occurred_at,
            items=items,
            order_ref=as_str(pick(row, "SiparisKodu", "SiparisNo")) or str(order_id),
            stock_dropped=as_bool(pick(row, "StokDustu"), False),
            cancelled=order_is_cancelled(status_code=status_code, status_text=status_text),
            status_code=status_code,
            status_text=status_text,
            payment_type=payment_type,
            payment_approved=payment_approved,
        )


def parse_ozellikler(raw: Any) -> tuple[str, str, list[dict[str, str]]]:
    size = ""
    color = ""
    pairs: list[dict[str, str]] = []
    numeric_fallback = ""
    for item in as_list(raw, "VaryasyonOzellik"):
        if not isinstance(item, dict):
            continue
        tanim = as_str(pick(item, "Tanim", "Tanım", "Ad", "Adi"))
        deger = as_str(pick(item, "Deger", "Değer", "Value"))
        if not deger:
            continue
        pairs.append({"tanim": tanim, "deger": deger})
        key = tanim.casefold()
        if key in _SIZE_EXACT or any(hint == key for hint in _SIZE_HINTS):
            if not size:
                size = deger
        elif any(hint in key for hint in _COLOR_HINTS):
            if not color:
                color = deger
        elif not numeric_fallback and _looks_like_shoe_size(deger):
            numeric_fallback = deger
    if not size:
        size = numeric_fallback
    return size, color, pairs


def _looks_like_shoe_size(value: str) -> bool:
    text = value.replace(",", ".").strip()
    try:
        number = float(text)
    except ValueError:
        return False
    return 30 <= number <= 50


def dump_variation_probe(row: dict[str, Any]) -> dict[str, Any]:
    size, color, pairs = parse_ozellikler(pick(row, "Ozellikler"))
    return {
        "id": pick(row, "ID"),
        "barkod": as_str(pick(row, "Barkod")),
        "stok_kodu": as_str(pick(row, "StokKodu")),
        "urun_karti_id": pick(row, "UrunKartiID", "UrunKartiId"),
        "stok_adedi": pick(row, "StokAdedi"),
        "satis_fiyati": pick(row, "SatisFiyati"),
        "indirimli_fiyati": pick(row, "IndirimliFiyati", "İndirimliFiyati"),
        "ozellikler": pairs,
        "parsed_size": size,
        "parsed_color": color,
        "keys": sorted(row.keys()),
    }
