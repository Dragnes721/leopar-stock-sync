"""CRL1007 stale-read echo: marketplace pull must not undo POS stock."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.providers.dto import ProductCardDTO, VariationDTO
from app.services.stock_echo import channel_pull_blocked, in_push_cooldown
from app.services.ticimax_pull import CatalogBundle, apply_ticimax_catalog
from app.services.trendyol_orders import _ingest_package, apply_trendyol_order_stock
from app.services.trendyol_pull import apply_trendyol_stock_deltas


BARCODE = "CRL1007"
SKU = "CRL1007"
NOW = datetime(2026, 12, 21, 8, 10, 32, tzinfo=UTC)


class _ExecResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self._rows


def _trendyol_variant(
    *,
    stock: int,
    trendyol: int,
    pushed_at: datetime | None,
) -> SimpleNamespace:
    return SimpleNamespace(
        barcode=BARCODE,
        variant_code=SKU,
        stock_amount=stock,
        trendyol_stock_amount=trendyol,
        trendyol_pushed_at=pushed_at,
    )


def _settings(**overrides):
    values = {
        "trendyol_pull_overwrite_stock": False,
        "trendyol_pull_cooldown_seconds": 300,
        "ticimax_pull_cooldown_seconds": 60,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class MarketplaceEchoGuardTests(unittest.IsolatedAsyncioTestCase):
    async def _apply_trendyol(
        self,
        variant: SimpleNamespace,
        remote: int,
        *,
        pending: set[str] | None = None,
        settings: SimpleNamespace | None = None,
    ):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_ExecResult([variant]))
        enqueue = AsyncMock()
        cfg = settings or _settings()
        with (
            patch(
                "app.services.trendyol_pull.pending_trendyol_variant_codes",
                AsyncMock(return_value=pending or set()),
            ),
            patch("app.services.trendyol_pull.get_settings", return_value=cfg),
            patch("app.services.trendyol_pull.enqueue_ecommerce_push", enqueue),
        ):
            stats = await apply_trendyol_stock_deltas(db, {BARCODE: remote})
        return stats, enqueue

    async def test_crl1007_restore_survives_stale_trendyol_zero(self) -> None:
        """0→1 queued/pushed; listing still 0. POS stays 1; Ticimax is not sent 0."""
        variant = _trendyol_variant(stock=1, trendyol=1, pushed_at=datetime.now(UTC))
        stats, enqueue = await self._apply_trendyol(
            variant,
            remote=0,
            pending=set(),
        )
        self.assertEqual(variant.stock_amount, 1)
        enqueue.assert_not_called()
        self.assertEqual(stats.applied, 0)

        queued = _trendyol_variant(stock=1, trendyol=0, pushed_at=None)
        stats, enqueue = await self._apply_trendyol(
            queued,
            remote=0,
            pending={SKU},
        )
        self.assertEqual(queued.stock_amount, 1)
        enqueue.assert_not_called()
        self.assertEqual(stats.skipped_pending_push, 1)

    async def test_crl1007_sale_not_reopened_by_stale_trendyol_one(self) -> None:
        """1→0 sold and pushed 0; listing still 1. POS stays 0."""
        variant = _trendyol_variant(stock=0, trendyol=0, pushed_at=datetime.now(UTC))
        stats, enqueue = await self._apply_trendyol(variant, remote=1)
        self.assertEqual(variant.stock_amount, 0)
        enqueue.assert_not_called()
        self.assertEqual(stats.applied, 0)

        queued = _trendyol_variant(stock=0, trendyol=1, pushed_at=None)
        stats, enqueue = await self._apply_trendyol(
            queued,
            remote=1,
            pending={SKU},
        )
        self.assertEqual(queued.stock_amount, 0)
        enqueue.assert_not_called()
        self.assertEqual(stats.skipped_pending_push, 1)

    async def test_legacy_overwrite_still_blocked_by_cooldown(self) -> None:
        variant = _trendyol_variant(stock=1, trendyol=1, pushed_at=datetime.now(UTC))
        stats, enqueue = await self._apply_trendyol(
            variant,
            remote=0,
            settings=_settings(trendyol_pull_overwrite_stock=True),
        )
        self.assertEqual(variant.stock_amount, 1)
        self.assertEqual(variant.trendyol_stock_amount, 1)
        enqueue.assert_not_called()
        self.assertEqual(stats.skipped_pending_push, 1)

    async def test_ticimax_stale_read_does_not_undo_pos_after_push(self) -> None:
        product = SimpleNamespace(
            id=10,
            stock_code=SKU,
            name="CRL1007",
            brand="Leopar",
            main_category="Ayakkabi",
            tax_rate=10,
            base_price=0,
            discount_percent=None,
            tax_included=True,
            image_url=None,
            ticimax_product_card_id=7,
            is_active=True,
        )
        variant = SimpleNamespace(
            barcode=BARCODE,
            variant_code=SKU,
            product_id=10,
            size="40",
            color="",
            stock_amount=1,
            ticimax_stock_amount=1,
            ticimax_pushed_at=datetime.now(UTC),
            ticimax_variation_id=99,
            list_price=None,
            sale_price=None,
        )
        bundle = CatalogBundle(
            cards={
                7: ProductCardDTO(
                    external_id=7,
                    name="CRL1007",
                    sku=SKU,
                    variant_barcodes=[BARCODE],
                )
            },
            variations=[
                VariationDTO(
                    barcode=BARCODE,
                    sku=SKU,
                    stock=0,
                    product_card_id=7,
                    external_id=99,
                    size="40",
                )
            ],
        )
        db = AsyncMock()
        db.execute = AsyncMock(
            side_effect=[
                _ExecResult([product]),
                _ExecResult([variant]),
            ]
        )
        enqueue = AsyncMock()
        with (
            patch(
                "app.services.ticimax_pull.pending_ecommerce_barcodes",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.ticimax_pull.get_settings",
                return_value=_settings(),
            ),
            patch("app.services.ticimax_pull.enqueue_trendyol_push", enqueue),
        ):
            stats = await apply_ticimax_catalog(db, bundle)
        self.assertEqual(variant.stock_amount, 1)
        self.assertEqual(variant.ticimax_stock_amount, 1)
        enqueue.assert_not_called()
        self.assertEqual(stats.skipped_pending_push, 1)
        self.assertEqual(stats.applied, 0)

    async def test_cancel_without_prior_sale_does_not_restore_stock(self) -> None:
        variant = SimpleNamespace(
            barcode=BARCODE,
            variant_code=SKU,
            stock_amount=1,
            trendyol_stock_amount=1,
            size="40",
            color="",
        )
        package = {
            "status": "Cancelled",
            "orderDate": 1_766_300_000_000,
            "orderNumber": "TY-CANCEL-NOSALE",
            "lines": [
                {
                    "lineId": 9001,
                    "quantity": 1,
                    "barcode": BARCODE,
                    "stockCode": SKU,
                    "productName": "CRL1007",
                    "orderLineItemStatusName": "Cancelled",
                }
            ],
        }
        record = AsyncMock(return_value=True)
        apply_stock = AsyncMock()
        with (
            patch(
                "app.services.trendyol_orders._variant_lookup",
                AsyncMock(return_value=variant),
            ),
            patch(
                "app.services.trendyol_orders.sale_exists",
                AsyncMock(return_value=False),
            ),
            patch("app.services.trendyol_orders.record_event", record),
            patch(
                "app.services.trendyol_orders._apply_order_stock_and_enqueue",
                apply_stock,
            ),
        ):
            added = await _ingest_package(AsyncMock(), package)
        self.assertEqual(added["sales"], 0)
        self.assertEqual(added["returns"], 0)
        self.assertEqual(variant.stock_amount, 1)
        record.assert_not_called()
        apply_stock.assert_not_called()

    async def test_cancel_after_local_sale_restores_once(self) -> None:
        variant = SimpleNamespace(
            barcode=BARCODE,
            variant_code=SKU,
            stock_amount=0,
            trendyol_stock_amount=0,
            size="40",
            color="",
        )
        package = {
            "status": "Cancelled",
            "orderDate": 1_766_300_000_000,
            "orderNumber": "TY-CANCEL-SALE",
            "lines": [
                {
                    "lineId": 9002,
                    "quantity": 1,
                    "barcode": BARCODE,
                    "stockCode": SKU,
                    "productName": "CRL1007",
                    "orderLineItemStatusName": "Cancelled",
                }
            ],
        }
        record = AsyncMock(return_value=True)
        apply_stock = AsyncMock()
        with (
            patch(
                "app.services.trendyol_orders._variant_lookup",
                AsyncMock(return_value=variant),
            ),
            patch(
                "app.services.trendyol_orders.sale_exists",
                AsyncMock(return_value=True),
            ),
            patch("app.services.trendyol_orders.record_event", record),
            patch(
                "app.services.trendyol_orders._apply_order_stock_and_enqueue",
                apply_stock,
            ),
        ):
            added = await _ingest_package(AsyncMock(), package)
        self.assertEqual(added["returns"], 1)
        record.assert_awaited()
        apply_stock.assert_awaited_once()
        self.assertTrue(apply_stock.await_args.kwargs["restore"])

    def test_order_stock_sale_and_cancel_are_symmetric(self) -> None:
        variant = SimpleNamespace(stock_amount=1, trendyol_stock_amount=1)
        self.assertTrue(apply_trendyol_order_stock(variant, 1, restore=False))
        self.assertEqual(variant.stock_amount, 0)
        self.assertEqual(variant.trendyol_stock_amount, 0)
        self.assertTrue(apply_trendyol_order_stock(variant, 1, restore=True))
        self.assertEqual(variant.stock_amount, 1)
        self.assertEqual(variant.trendyol_stock_amount, 1)

    def test_cooldown_window(self) -> None:
        pushed = NOW
        self.assertTrue(in_push_cooldown(pushed, 60, now=NOW + timedelta(seconds=30)))
        self.assertFalse(in_push_cooldown(pushed, 60, now=NOW + timedelta(seconds=61)))
        self.assertTrue(
            channel_pull_blocked(
                pending_push=False,
                pushed_at=pushed,
                cooldown_seconds=300,
                now=NOW + timedelta(seconds=10),
            )
        )
        self.assertFalse(
            channel_pull_blocked(
                pending_push=False,
                pushed_at=pushed,
                cooldown_seconds=300,
                now=NOW + timedelta(seconds=301),
            )
        )


if __name__ == "__main__":
    unittest.main()
