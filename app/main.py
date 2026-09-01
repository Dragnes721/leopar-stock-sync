import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.routers.reports import router as reports_router
from app.routers.oauth import router as oauth_router
from app.routers.stock import router as stock_router
from app.routers.sync import router as sync_router
from app.services.ideasoft_outbox import (
    ensure_ideasoft_push_outbox_table,
    process_due_outbox,
)
from app.services.stock_pull import (
    ensure_ideasoft_stock_column,
    ensure_product_pricing_columns,
    pull_ideasoft_stock,
)
from app.services.trendyol_outbox import (
    ensure_trendyol_push_outbox_table,
    process_due_trendyol_outbox,
)
from app.services.trendyol_pull import ensure_trendyol_stock_column, pull_trendyol_stock
from app.services.sales_ledger import ensure_sale_events_table
from app.services.ideasoft_orders import ingest_ideasoft_orders
from app.services.trendyol_orders import ingest_trendyol_orders

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


async def _poll_ideasoft_stock() -> None:
    await asyncio.sleep(3)
    interval = max(15, get_settings().ideasoft_pull_interval_seconds)
    while True:
        try:
            stats = await pull_ideasoft_stock()
            logger.info(
                "IdeaSoft pull remote=%s baselined=%s applied=%s unchanged=%s "
                "missing=%s skipped_pending_push=%s",
                stats.remote_skus,
                stats.baselined,
                stats.applied,
                stats.unchanged,
                stats.missing_locally,
                stats.skipped_pending_push,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("IdeaSoft scheduled pull failed")
        await asyncio.sleep(interval)


async def _retry_ideasoft_pushes() -> None:
    await asyncio.sleep(5)
    interval = 15
    while True:
        try:
            processed = await process_due_outbox()
            if processed:
                logger.info("IdeaSoft outbox processed=%s", processed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("IdeaSoft outbox retry failed")
        await asyncio.sleep(interval)


async def _poll_trendyol_stock() -> None:
    await asyncio.sleep(8)
    interval = max(15, get_settings().trendyol_pull_interval_seconds)
    while True:
        try:
            if not get_settings().trendyol_enabled:
                await asyncio.sleep(interval)
                continue
            stats = await pull_trendyol_stock()
            logger.info(
                "Trendyol pull remote=%s baselined=%s applied=%s unchanged=%s "
                "missing=%s skipped_pending_push=%s",
                stats.remote_skus,
                stats.baselined,
                stats.applied,
                stats.unchanged,
                stats.missing_locally,
                stats.skipped_pending_push,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Trendyol scheduled pull failed")
        await asyncio.sleep(interval)


async def _retry_trendyol_pushes() -> None:
    await asyncio.sleep(6)
    interval = 15
    while True:
        try:
            processed = await process_due_trendyol_outbox()
            if processed:
                logger.info("Trendyol outbox processed=%s", processed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Trendyol outbox retry failed")
        await asyncio.sleep(interval)


async def _poll_orders() -> None:
    await asyncio.sleep(12)
    interval = 60
    while True:
        try:
            site = await ingest_ideasoft_orders()
            trendyol = await ingest_trendyol_orders()
            if site.get("sales") or site.get("returns") or trendyol.get("sales") or trendyol.get("returns"):
                logger.info(
                    "Order ingest ideasoft sales=%s returns=%s trendyol sales=%s returns=%s",
                    site.get("sales"),
                    site.get("returns"),
                    trendyol.get("sales"),
                    trendyol.get("returns"),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Order ingest failed")
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await ensure_ideasoft_stock_column()
    await ensure_product_pricing_columns()
    await ensure_ideasoft_push_outbox_table()
    await ensure_trendyol_stock_column()
    await ensure_trendyol_push_outbox_table()
    await ensure_sale_events_table()
    tasks = [
        asyncio.create_task(_poll_ideasoft_stock()),
        asyncio.create_task(_retry_ideasoft_pushes()),
        asyncio.create_task(_poll_trendyol_stock()),
        asyncio.create_task(_retry_trendyol_pushes()),
        asyncio.create_task(_poll_orders()),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="Leopar Stock Sync",
    version="1.0.0",
    lifespan=lifespan,
)

_STATIC_DIR = Path(__file__).resolve().parent / "static"

app.include_router(stock_router)
app.include_router(oauth_router)
app.include_router(sync_router)
app.include_router(reports_router)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


_NO_STORE = {"Cache-Control": "no-store"}


@app.get("/", include_in_schema=False)
async def pos_home() -> FileResponse:
    return FileResponse(_STATIC_DIR / "index.html", headers=_NO_STORE)


@app.get("/rapor", include_in_schema=False)
async def pos_report() -> FileResponse:
    return FileResponse(_STATIC_DIR / "report.html", headers=_NO_STORE)
