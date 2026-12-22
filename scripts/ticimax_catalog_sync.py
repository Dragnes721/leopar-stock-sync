"""Ticimax → POS catalog sync. Default is dry-run (no DB writes).

  python scripts/ticimax_catalog_sync.py
  python scripts/ticimax_catalog_sync.py --apply --confirm
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.ticimax_catalog_sync import sync_ticimax_catalog


async def main() -> int:
    parser = argparse.ArgumentParser(description="Ticimax catalog sync (dry-run default)")
    parser.add_argument("--apply", action="store_true", help="Write POS database")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required together with --apply",
    )
    args = parser.parse_args()
    if args.apply and not args.confirm:
        print("Kalıcı yazım için --apply --confirm birlikte gerekli. Dry-run çalıştırılmadı.")
        return 2
    dry_run = not args.apply
    report = await sync_ticimax_catalog(dry_run=dry_run)
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
