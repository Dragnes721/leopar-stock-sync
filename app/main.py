import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.providers.runtime import set_ecommerce_provider
from app.providers.ticimax import TicimaxProvider
from app.routers.reports import router as reports_router
from app.routers.stock import router as stock_router
from app.routers.sync import router as sync_router
from app.services.ecommerce_orders import ingest_ticimax_orders
from app.services.ecommerce_outbox import (
    ensure_ecommerce_push_outbox_table,
    process_due_ecommerce_outbox,
)
from app.services.sales_ledger import ensure_sale_events_table
from app.services.ticimax_pull import pull_ticimax_stock
from app.services.trendyol_orders import ingest_trendyol_orders
from app.services.trendyol_outbox import (
    ensure_trendyol_push_outbox_table,
    process_due_trendyol_outbox,
)
from app.services.trendyol_pull import ensure_trendyol_stock_column, pull_trendyol_stock

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


async def _poll_site_stock() -> None:
    await asyncio.sleep(3)
    while True:
        settings = get_settings()
        try:
            if not settings.ticimax_enabled:
                await asyncio.sleep(60)
                continue
            interval = max(15, settings.ticimax_pull_interval_seconds)
            stats = await pull_ticimax_stock()
            logger.info(
                "Ticimax pull cards=%s remote=%s baselined=%s applied=%s unchanged=%s "
                "products_created=%s upserted=%s linked=%s skipped_pending=%s "
                "skipped_no_barcode=%s",
                stats.remote_cards,
                stats.remote_skus,
                stats.baselined,
                stats.applied,
                stats.unchanged,
                stats.products_created,
                stats.upserted,
                stats.linked_existing,
                stats.skipped_pending_push,
                stats.skipped_no_barcode,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Site stock scheduled pull failed")
            interval = 60
        await asyncio.sleep(interval)


async def _retry_site_pushes() -> None:
    await asyncio.sleep(5)
    interval = 15
    while True:
        try:
            if get_settings().ticimax_enabled:
                processed = await process_due_ecommerce_outbox()
                if processed:
                    logger.info("Ecommerce outbox processed=%s", processed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Site outbox retry failed")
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
            site: dict[str, int] = {}
            if get_settings().ticimax_enabled:
                site = await ingest_ticimax_orders()
            trendyol = await ingest_trendyol_orders()
            if site.get("ingested") or site.get("sales") or site.get("returns") or trendyol.get("sales") or trendyol.get("returns"):
                logger.info(
                    "Order ingest ticimax ingested=%s sales=%s returns=%s trendyol sales=%s returns=%s",
                    site.get("ingested"),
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
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await ensure_ecommerce_push_outbox_table()
    await ensure_trendyol_stock_column()
    await ensure_trendyol_push_outbox_table()
    await ensure_sale_events_table()

    settings = get_settings()
    ticimax = TicimaxProvider(settings)
    ticimax_started = False
    app.state.ecommerce_provider = None
    set_ecommerce_provider(None)
    if settings.ticimax_enabled:
        try:
            await ticimax.start()
            ticimax_started = True
            app.state.ecommerce_provider = ticimax
            set_ecommerce_provider(ticimax)
            logger.info(
                "Ticimax provider ready (urun=%s)",
                settings.ticimax_urun_wsdl_url,
            )
        except Exception:
            logger.exception("Ticimax WSDL init failed")
            await ticimax.aclose()
    else:
        logger.warning("Ticimax disabled; set TICIMAX_DOMAIN and TICIMAX_UYE_KODU")

    tasks = [
        asyncio.create_task(_poll_site_stock()),
        asyncio.create_task(_retry_site_pushes()),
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
        set_ecommerce_provider(None)
        app.state.ecommerce_provider = None
        if ticimax_started:
            await ticimax.aclose()


app = FastAPI(
    title="Leopar Stock Sync",
    version="1.0.0",
    lifespan=lifespan,
)

_STATIC_DIR = Path(__file__).resolve().parent / "static"

app.include_router(stock_router)
app.include_router(sync_router)
app.include_router(reports_router)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


_NO_STORE = {"Cache-Control": "no-store"}


@app.get("/", include_in_schema=False)
async def pos_home() -> FileResponse:
    return FileResponse(
        _STATIC_DIR / "index.html",
        media_type="text/html",
        headers=_NO_STORE,
    )


@app.get("/rapor", include_in_schema=False)
async def pos_report() -> FileResponse:
    return FileResponse(
        _STATIC_DIR / "report.html",
        media_type="text/html",
        headers=_NO_STORE,
    )


@app.get("/stok", include_in_schema=False)
async def pos_stock() -> FileResponse:
    return FileResponse(
        _STATIC_DIR / "stok.html",
        media_type="text/html",
        headers=_NO_STORE,
    )


@app.get("/etiket", include_in_schema=False)
async def pos_label() -> FileResponse:
    return FileResponse(
        _STATIC_DIR / "etiket.html",
        media_type="text/html",
        headers=_NO_STORE,
    )
