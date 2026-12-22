"""Archived split parents stay off /stok; catalog sync skips inactive/OLD/dupes."""

from __future__ import annotations

import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.providers.dto import ProductCardDTO, VariationDTO
from app.services.pos_display import load_variant_by_barcode
from app.services.ticimax_catalog_sync import plan_catalog_sync
from app.services.ticimax_pull import CatalogBundle, apply_ticimax_catalog


def _card(
    card_id: int,
    sku: str,
    *,
    active: bool = True,
    name: str | None = None,
) -> ProductCardDTO:
    return ProductCardDTO(
        external_id=card_id,
        name=name or sku,
        sku=sku,
        brand="Leopar",
        main_category="Ayakkabi",
        image_url=f"https://cdn.example/{sku}_min.jpg",
        active=active,
    )


def _var(
    barcode: str,
    card_id: int,
    *,
    active: bool = True,
    size: str = "40",
    color: str = "SIYAH",
    stock: int = 2,
    sku: str = "",
) -> VariationDTO:
    return VariationDTO(
        barcode=barcode,
        sku=sku or barcode,
        product_name=sku,
        size=size,
        color=color,
        stock=stock,
        list_price=Decimal("100.00"),
        sale_price=None,
        active=active,
        external_id=card_id * 10,
        product_card_id=card_id,
    )


class CatalogSyncPlanTests(unittest.TestCase):
    def test_adds_new_active_product_and_skips_inactive_old_and_duplicates(self) -> None:
        cards = {
            10: _card(10, "NEW100", name="Yeni Model NEW100"),
            11: _card(11, "PASIF1", active=False),
            12: _card(12, "OLD1", active=True),
            13: _card(13, "DUP-A", name="Dup A"),
            14: _card(14, "DUP-B", name="Dup B"),
        }
        variations = [
            _var("8690000000001", 10, sku="NEW100"),
            _var("8690000000002", 11, sku="PASIF1"),
            _var("OLD-8690000000003", 12, sku="OLD1"),
            _var("8690000000004", 13, sku="DUP-A"),
            _var("8690000000004", 14, sku="DUP-B"),
        ]
        report = plan_catalog_sync(
            cards=cards,
            variations=variations,
            products=[],
            variants=[],
            pending_barcodes=set(),
            dry_run=True,
        )
        self.assertEqual([row.stock_code for row in report.new_cards], ["NEW100"])
        self.assertEqual([row.barcode for row in report.new_variants], ["8690000000001"])
        self.assertTrue(any(row.barcode == "8690000000002" for row in report.skipped_inactive))
        self.assertTrue(
            any(row.barcode == "OLD-8690000000003" for row in report.skipped_old_prefix)
        )
        self.assertEqual(len(report.duplicate_ticimax_barcode), 1)
        self.assertEqual(report.duplicate_ticimax_barcode[0].barcode, "8690000000004")
        self.assertFalse(
            any(row.barcode == "8690000000004" for row in report.new_variants)
        )

    def test_archives_local_card_when_ticimax_passivated_and_no_pending_outbox(self) -> None:
        cards = {20: _card(20, "SKN19", active=False, name="SKN19 parent")}
        products = [
            SimpleNamespace(
                id=1,
                stock_code="SKN19",
                name="SKN19 parent",
                image_url=None,
                is_active=True,
                ticimax_product_card_id=20,
            )
        ]
        variants = [
            SimpleNamespace(
                id=1,
                product_id=1,
                barcode="OLD-8690000000010",
                variant_code="SKN19-40",
                size="40",
                color="SIYAH",
                list_price=Decimal("100.00"),
                sale_price=None,
            )
        ]
        report = plan_catalog_sync(
            cards=cards,
            variations=[_var("OLD-8690000000010", 20, active=True)],
            products=products,
            variants=variants,
            pending_barcodes=set(),
        )
        self.assertEqual([row.stock_code for row in report.archives], ["SKN19"])

        blocked = plan_catalog_sync(
            cards=cards,
            variations=[_var("OLD-8690000000010", 20, active=True)],
            products=products,
            variants=variants,
            pending_barcodes={"OLD-8690000000010"},
        )
        self.assertEqual(blocked.archives, [])
        self.assertEqual(len(blocked.skipped_pending_outbox), 1)


class PullDoesNotInsertTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_barcode_is_not_created_during_stock_pull(self) -> None:
        bundle = CatalogBundle(
            cards={
                30: _card(30, "NEW200"),
            },
            variations=[_var("8690000000099", 30, sku="NEW200")],
        )
        db = AsyncMock()

        class _Rows:
            def __init__(self, rows):
                self._rows = rows

            def scalars(self):
                return self._rows

        db.execute = AsyncMock(side_effect=[_Rows([]), _Rows([])])
        with (
            patch(
                "app.services.ticimax_pull.pending_ecommerce_barcodes",
                AsyncMock(return_value=set()),
            ),
            patch(
                "app.services.ticimax_pull.get_settings",
                return_value=SimpleNamespace(ticimax_pull_cooldown_seconds=60),
            ),
        ):
            stats = await apply_ticimax_catalog(db, bundle)
        self.assertEqual(stats.missing_locally, 1)
        self.assertEqual(stats.products_created, 0)
        self.assertEqual(stats.upserted, 0)
        db.add.assert_not_called()


class StokCatalogActiveFilterTests(unittest.IsolatedAsyncioTestCase):
    async def test_archived_parent_hidden_color_cards_and_single_color_remain(self) -> None:
        from app.database import async_session_factory
        from app.models import Product, Variant
        from app.routers.stock import catalog_products

        async with async_session_factory() as db:
            trans = await db.begin()
            try:
                parent = Product(
                    stock_code="UT-SKN19",
                    name="UT SKN19 parent",
                    brand="Leopar",
                    main_category="Ayakkabi",
                    tax_rate=10,
                    base_price=Decimal("100.00"),
                    tax_included=True,
                    is_active=False,
                    ticimax_product_card_id=910019,
                )
                brown = Product(
                    stock_code="UT-SKN19-KAHVERENGI",
                    name="UT SKN19 Kahverengi",
                    brand="Leopar",
                    main_category="Ayakkabi",
                    tax_rate=10,
                    base_price=Decimal("100.00"),
                    tax_included=True,
                    is_active=True,
                    ticimax_product_card_id=910021,
                )
                black = Product(
                    stock_code="UT-SKN19-SIYAH",
                    name="UT SKN19 Siyah",
                    brand="Leopar",
                    main_category="Ayakkabi",
                    tax_rate=10,
                    base_price=Decimal("100.00"),
                    tax_included=True,
                    is_active=True,
                    ticimax_product_card_id=910022,
                )
                single = Product(
                    stock_code="UT-SKN11",
                    name="UT SKN11 tek renk",
                    brand="Leopar",
                    main_category="Ayakkabi",
                    tax_rate=10,
                    base_price=Decimal("100.00"),
                    tax_included=True,
                    is_active=True,
                    ticimax_product_card_id=910011,
                )
                hyphen_single = Product(
                    stock_code="UT-TKT10-SIYAH",
                    name="UT TKT10 Siyah tek renk kart",
                    brand="Leopar",
                    main_category="Ayakkabi",
                    tax_rate=10,
                    base_price=Decimal("100.00"),
                    tax_included=True,
                    is_active=True,
                    ticimax_product_card_id=910024,
                )
                db.add_all([parent, brown, black, single, hyphen_single])
                await db.flush()
                db.add_all(
                    [
                        Variant(
                            product_id=parent.id,
                            variant_code="UT-SKN19-OLD-40",
                            barcode="OLD-8690000091901",
                            size="40",
                            color="SIYAH",
                            stock_amount=1,
                        ),
                        Variant(
                            product_id=brown.id,
                            variant_code="UT-SKN19-kahverengi-40",
                            barcode="8690000091901",
                            size="40",
                            color="KAHVERENGI",
                            stock_amount=1,
                        ),
                        Variant(
                            product_id=black.id,
                            variant_code="UT-SKN19-siyah-40",
                            barcode="8690000091902",
                            size="40",
                            color="SIYAH",
                            stock_amount=0,
                        ),
                        Variant(
                            product_id=single.id,
                            variant_code="UT-SKN11-40",
                            barcode="8690000091911",
                            size="40",
                            color="SIYAH",
                            stock_amount=3,
                        ),
                        Variant(
                            product_id=hyphen_single.id,
                            variant_code="UT-TKT10-SIYAH-40",
                            barcode="8690000091924",
                            size="40",
                            color="SIYAH",
                            stock_amount=4,
                        ),
                    ]
                )
                await db.flush()

                split_rows = await catalog_products(q="UT-SKN19", stock="all", db=db)
                codes = {row.stock_code for row in split_rows}
                self.assertEqual(
                    codes,
                    {"UT-SKN19-KAHVERENGI", "UT-SKN19-SIYAH"},
                )
                self.assertNotIn("UT-SKN19", codes)

                single_rows = await catalog_products(q="UT-SKN11", stock="all", db=db)
                self.assertEqual({row.stock_code for row in single_rows}, {"UT-SKN11"})

                hyphen_rows = await catalog_products(
                    q="UT-TKT10-SIYAH", stock="all", db=db
                )
                self.assertEqual(
                    {row.stock_code for row in hyphen_rows},
                    {"UT-TKT10-SIYAH"},
                )

                hidden = await load_variant_by_barcode(db, "OLD-8690000091901")
                self.assertIsNone(hidden)
                visible = await load_variant_by_barcode(db, "8690000091901")
                self.assertIsNotNone(visible)
                self.assertEqual(visible[1].stock_code, "UT-SKN19-KAHVERENGI")
            finally:
                await trans.rollback()


if __name__ == "__main__":
    unittest.main()
