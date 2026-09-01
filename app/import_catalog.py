import argparse
import asyncio
import logging
from pathlib import Path

from app.database import async_session_factory
from app.services.catalog_import import import_catalog

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Import IdeaSoft catalog Excel into PostgreSQL.")
    parser.add_argument(
        "path",
        nargs="?",
        default="12.06.2026-KATALOG-CIKTISI.xlsx",
        help="Path to catalog xlsx (default: 12.06.2026-KATALOG-CIKTISI.xlsx)",
    )
    args = parser.parse_args()
    path = Path(args.path)
    if not path.is_file():
        raise SystemExit(f"Catalog file not found: {path}")

    async with async_session_factory() as db:
        async with db.begin():
            stats = await import_catalog(path, db)

    print(
        "products created={0} updated={1} | variants created={2} updated={3}".format(
            stats.products_created,
            stats.products_updated,
            stats.variants_created,
            stats.variants_updated,
        )
    )
    if stats.barcode_collisions:
        print(f"barcode collisions ({len(stats.barcode_collisions)}):")
        for line in stats.barcode_collisions:
            print(" ", line)


if __name__ == "__main__":
    asyncio.run(main())
