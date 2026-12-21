"""Unit tests for Ticimax order skip / ingest / idempotency / no double-drop."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from zeep.exceptions import Fault

from app.providers.dto import OrderDTO, OrderItemDTO, VariationDTO
from app.providers.ticimax import (
    TicimaxProvider,
    is_empty_orders_fault,
    order_is_cancelled,
    pending_order_filter_values,
    soap_page_fingerprint,
)
from app.services.ecommerce_orders import (
    apply_online_sale_stock,
    ingest_ticimax_orders,
    return_external_id,
    sync_ticimax_cancellations,
)
from app.services.sales_ledger import KIND_RETURN


BARCODE = "1351821122841"
NOW = datetime(2026, 12, 21, 10, 42, 36, tzinfo=timezone.utc)


def _order(*, stock_dropped: bool, cancelled: bool = False, siparis_id: str = "6") -> OrderDTO:
    return OrderDTO(
        external_id=siparis_id,
        occurred_at=NOW,
        items=[OrderItemDTO(barcode=BARCODE, quantity=1, product_name="CRL1007")],
        order_ref="384FY8621G",
        stock_dropped=stock_dropped,
        cancelled=cancelled,
        status_code=8 if cancelled else 3,
        status_text="İptal Edildi" if cancelled else "Ödeme Bekliyor",
        payment_type=1,
        payment_approved=0,
    )


def _variant(stock: int = 1, ticimax: int | None = 1) -> SimpleNamespace:
    return SimpleNamespace(
        barcode=BARCODE,
        stock_amount=stock,
        ticimax_stock_amount=ticimax,
        variant_code="1122841",
        product_id=10,
        size="40",
        color="",
    )


def _apply_pull_delta(variant: SimpleNamespace, remote: int) -> None:
    if variant.ticimax_stock_amount is None:
        variant.stock_amount = remote
        variant.ticimax_stock_amount = remote
        return
    delta = remote - variant.ticimax_stock_amount
    if delta == 0:
        return
    variant.stock_amount = max(0, variant.stock_amount + delta)
    variant.ticimax_stock_amount = remote


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _Begin:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Session:
    def __init__(self, variant):
        self.variant = variant
        self.product = SimpleNamespace(name="CRL1007 Siyah")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return _Begin()

    async def execute(self, _stmt):
        return _ScalarResult(self.variant)

    async def get(self, _model, _pk):
        return self.product


class FilterAndFaultTests(unittest.TestCase):
    def test_pending_filter_uses_minus_one_and_14_days(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, tzinfo=ZoneInfo("Europe/Istanbul"))
        mapping = pending_order_filter_values(now=now)
        self.assertEqual(mapping["SiparisDurumu"], -1)
        self.assertEqual(mapping["OdemeDurumu"], -1)
        self.assertEqual(mapping["OdemeTipi"], -1)
        self.assertEqual(mapping["OdemeTamamlandi"], -1)
        self.assertEqual(mapping["EntegrasyonAktarildi"], 0)
        self.assertEqual(mapping["SiparisTarihiBas"], now - timedelta(days=14))

    def test_empty_fault_is_exact_only(self) -> None:
        self.assertTrue(
            is_empty_orders_fault(Fault("Tedarikçiye bağlı siparişler bulunamadı."))
        )
        self.assertFalse(is_empty_orders_fault(Fault("Yetkisiz kullanıcı")))
        self.assertFalse(
            is_empty_orders_fault(Fault("SOAP timeout while siparişler bulunamadı maybe"))
        )

    def test_cancelled_durum(self) -> None:
        self.assertTrue(order_is_cancelled(status_code=8, status_text="İptal Edildi"))
        self.assertFalse(order_is_cancelled(status_code=3, status_text="Ödeme Bekliyor"))


class StockAlignTests(unittest.TestCase):
    def test_ingest_first_drops_once(self) -> None:
        variant = _variant(1, 1)
        changed = apply_online_sale_stock(variant, 1, remote_stock=0)
        self.assertTrue(changed)
        self.assertEqual(variant.stock_amount, 0)
        self.assertEqual(variant.ticimax_stock_amount, 0)
        _apply_pull_delta(variant, remote=0)
        self.assertEqual(variant.stock_amount, 0)
        self.assertEqual(variant.ticimax_stock_amount, 0)

    def test_pull_first_then_ingest_does_not_drop_twice(self) -> None:
        variant = _variant(1, 1)
        _apply_pull_delta(variant, remote=0)
        self.assertEqual(variant.stock_amount, 0)
        changed = apply_online_sale_stock(variant, 1, remote_stock=0)
        self.assertFalse(changed)
        self.assertEqual(variant.stock_amount, 0)
        self.assertEqual(variant.ticimax_stock_amount, 0)


class IngestFlowTests(unittest.IsolatedAsyncioTestCase):
    async def _run_ingest(
        self,
        orders: list[OrderDTO],
        *,
        variant: SimpleNamespace,
        already: bool = False,
        remote: int = 0,
        record_inserted: bool = True,
    ):
        provider = MagicMock()
        provider.list_pending_orders = AsyncMock(return_value=orders)
        provider.mark_order_exported = AsyncMock()
        provider.get_variation_by_barcode = AsyncMock(
            return_value=VariationDTO(barcode=BARCODE, stock=remote)
        )
        session = _Session(variant)
        factory = MagicMock(return_value=session)
        record = AsyncMock(return_value=record_inserted)
        enqueue = AsyncMock()
        process = AsyncMock()
        already_fn = AsyncMock(return_value=already)
        sync_fn = AsyncMock(return_value=0)

        with (
            patch("app.services.ecommerce_orders.get_ecommerce_provider", return_value=provider),
            patch("app.services.ecommerce_orders.async_session_factory", factory),
            patch("app.services.ecommerce_orders.record_event", record),
            patch("app.services.ecommerce_orders.order_already_ingested", already_fn),
            patch("app.services.ecommerce_orders.enqueue_trendyol_push", enqueue),
            patch("app.services.ecommerce_orders.process_due_trendyol_outbox", process),
            patch("app.services.ecommerce_orders.sync_ticimax_cancellations", sync_fn),
        ):
            stats = await ingest_ticimax_orders()
        return stats, provider, record, enqueue, variant

    async def test_stok_dustu_false_skips_without_mark(self) -> None:
        variant = _variant(1, 1)
        stats, provider, record, enqueue, variant = await self._run_ingest(
            [_order(stock_dropped=False, siparis_id="5")],
            variant=variant,
            remote=1,
        )
        self.assertEqual(stats["seen"], 1)
        self.assertEqual(stats["skipped_no_stock"], 1)
        self.assertEqual(stats["ingested"], 0)
        self.assertEqual(stats["marked"], 0)
        self.assertEqual(variant.stock_amount, 1)
        record.assert_not_called()
        provider.mark_order_exported.assert_not_called()
        enqueue.assert_not_called()

    async def test_stok_dustu_true_drops_once_and_marks(self) -> None:
        variant = _variant(1, 1)
        stats, provider, record, enqueue, variant = await self._run_ingest(
            [_order(stock_dropped=True)],
            variant=variant,
            remote=0,
        )
        self.assertEqual(stats["seen"], 1)
        self.assertEqual(stats["skipped_no_stock"], 0)
        self.assertEqual(stats["ingested"], 1)
        self.assertEqual(stats["marked"], 1)
        self.assertEqual(variant.stock_amount, 0)
        self.assertEqual(variant.ticimax_stock_amount, 0)
        self.assertEqual(record.await_count, 1)
        provider.mark_order_exported.assert_awaited_once_with("6")
        enqueue.assert_awaited()

    async def test_idempotent_second_ingest_does_not_drop(self) -> None:
        variant = _variant(0, 0)
        stats, provider, record, enqueue, variant = await self._run_ingest(
            [_order(stock_dropped=True)],
            variant=variant,
            already=True,
            remote=0,
        )
        self.assertEqual(stats["ingested"], 0)
        self.assertEqual(stats["marked"], 1)
        self.assertEqual(variant.stock_amount, 0)
        record.assert_not_called()
        enqueue.assert_not_called()
        provider.mark_order_exported.assert_awaited_once_with("6")

    async def test_pull_then_ingest_keeps_single_drop(self) -> None:
        variant = _variant(1, 1)
        _apply_pull_delta(variant, remote=0)
        stats, _provider, record, enqueue, variant = await self._run_ingest(
            [_order(stock_dropped=True)],
            variant=variant,
            remote=0,
        )
        self.assertEqual(stats["ingested"], 1)
        self.assertEqual(variant.stock_amount, 0)
        self.assertEqual(variant.ticimax_stock_amount, 0)
        self.assertEqual(record.await_count, 1)
        enqueue.assert_not_called()

    async def test_cancelled_skips_without_mark(self) -> None:
        variant = _variant(1, 1)
        stats, provider, record, _enqueue, variant = await self._run_ingest(
            [_order(stock_dropped=False, cancelled=True, siparis_id="5")],
            variant=variant,
            remote=1,
        )
        self.assertEqual(stats["skipped_no_stock"], 1)
        self.assertEqual(variant.stock_amount, 1)
        record.assert_not_called()
        provider.mark_order_exported.assert_not_called()


class _ScalarListResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return list(self._rows)


class _CancelSession:
    def __init__(self, sales, returns):
        self.sales = sales
        self.returns = returns
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return _Begin()

    async def execute(self, _stmt):
        self.calls += 1
        if self.calls == 1:
            return _ScalarListResult(self.sales)
        return _ScalarListResult(self.returns)


class CancelReturnTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_sale_writes_one_return_and_is_idempotent(self) -> None:
        sale = SimpleNamespace(
            external_id="ticimax:6:item:0:1351821122841:1",
            order_ref="6",
            occurred_at=NOW,
            barcode=BARCODE,
            variant_code="1122841",
            product_name="CRL1007",
            size="40",
            color="",
            quantity=1,
            unit_price=4090,
        )
        provider = MagicMock()
        provider.get_order_by_id = AsyncMock(
            return_value=_order(stock_dropped=False, cancelled=True, siparis_id="6")
        )
        recorded: list[dict] = []

        async def _record(_db, **kwargs):
            recorded.append(kwargs)
            return True

        sessions = [
            _CancelSession([sale], []),
            _CancelSession([], []),
            _CancelSession([sale], [return_external_id(sale.external_id)]),
        ]
        factory = MagicMock(side_effect=sessions)

        with (
            patch("app.services.ecommerce_orders.async_session_factory", factory),
            patch("app.services.ecommerce_orders.record_event", side_effect=_record),
        ):
            first = await sync_ticimax_cancellations(provider)
            second = await sync_ticimax_cancellations(provider)

        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["kind"], KIND_RETURN)
        self.assertEqual(recorded[0]["external_id"], return_external_id(sale.external_id))
        self.assertEqual(recorded[0]["quantity"], 1)
        provider.get_order_by_id.assert_awaited_once_with("6")


class PagingGuardTests(unittest.IsolatedAsyncioTestCase):
    def _provider(self) -> TicimaxProvider:
        settings = SimpleNamespace(ticimax_uye_kodu="test")
        provider = TicimaxProvider(settings)  # type: ignore[arg-type]
        provider._require_clients = lambda: (None, None)  # type: ignore[method-assign]
        provider._paging = lambda *args, **kwargs: None  # type: ignore[method-assign]
        provider._uye_kodu = lambda: "test"  # type: ignore[method-assign]
        return provider

    async def test_repeated_page_stops_with_warning(self) -> None:
        provider = self._provider()
        calls = {"n": 0}

        async def _call(*_args, **_kwargs):
            calls["n"] += 1
            return [{"ID": 10}, {"ID": 11}]

        provider._call = _call  # type: ignore[method-assign]
        with self.assertLogs("app.providers.ticimax", level="WARNING") as captured:
            rows = await provider._paged(
                None,
                "SelectVaryasyon",
                filtre=None,
                sayfalama_type="UrunSayfalama",
                page_start=0,
                page_size=2,
                unwrap=("Varyasyon",),
            )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(rows), 2)
        self.assertTrue(any("repeated page" in line for line in captured.output))
        self.assertEqual(
            soap_page_fingerprint([{"ID": 10}, {"ID": 11}]),
            "10|11|2",
        )

    async def test_max_pages_stops_runaway_paging(self) -> None:
        provider = self._provider()
        calls = {"n": 0}

        async def _call(*_args, **_kwargs):
            calls["n"] += 1
            start = calls["n"] * 10
            return [{"ID": start}, {"ID": start + 1}]

        provider._call = _call  # type: ignore[method-assign]
        with (
            patch("app.providers.ticimax._MAX_PAGES", 3),
            self.assertLogs("app.providers.ticimax", level="WARNING") as captured,
        ):
            rows = await provider._paged(
                None,
                "SelectVaryasyon",
                filtre=None,
                sayfalama_type="UrunSayfalama",
                page_start=0,
                page_size=2,
                unwrap=("Varyasyon",),
            )
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(rows), 6)
        self.assertTrue(any("max_pages=3" in line for line in captured.output))


if __name__ == "__main__":
    unittest.main()

