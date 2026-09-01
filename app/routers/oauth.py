import html
import logging
import secrets
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.exceptions import OAuthTokenExchangeError
from app.models import Variant
from app.services.auth_manager import IdeaSoftAuthManager
from app.services.ideasoft_client import sync_stock_to_ideasoft

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/oauth/ideasoft", tags=["oauth"])

_STATE_TTL_SECONDS = 600
_pending_states: dict[str, float] = {}

_YZN1024_SIZE_40_SKU = "YZN1024-siyah-40"


def _prune_states() -> None:
    now = time.time()
    expired = [key for key, created_at in _pending_states.items() if now - created_at > _STATE_TTL_SECONDS]
    for key in expired:
        _pending_states.pop(key, None)


def _html_page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><title>{html.escape(title)}</title></head>
<body style="font-family:sans-serif;max-width:40rem;margin:3rem auto;line-height:1.5">
<h1>{html.escape(title)}</h1>
{body}
</body></html>"""
    )


@router.get("/connect")
async def connect_ideasoft() -> RedirectResponse:
    settings = get_settings()
    _prune_states()
    state = secrets.token_urlsafe(32)
    _pending_states[state] = time.time()

    params = urlencode(
        {
            "client_id": settings.ideasoft_client_id,
            "response_type": "code",
            "redirect_uri": settings.ideasoft_redirect_uri,
            "state": state,
        }
    )
    return RedirectResponse(
        url=f"{settings.ideasoft_oauth_authorize_url}?{params}",
        status_code=status.HTTP_302_FOUND,
    )


@router.get("/callback")
async def ideasoft_callback(
    db: AsyncSession = Depends(get_db),
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        detail = error_description or error
        logger.error("IdeaSoft OAuth denied: %s", detail)
        return _html_page(
            "IdeaSoft yetkilendirme reddedildi",
            f"<p>{html.escape(detail)}</p>",
        )

    if not code or not state or state not in _pending_states:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Geçersiz veya süresi dolmuş OAuth state",
        )
    _pending_states.pop(state, None)

    auth_manager = IdeaSoftAuthManager()
    try:
        token_payload = await auth_manager.exchange_authorization_code(code)
        await auth_manager.save_token_pair(db, token_payload)
    except OAuthTokenExchangeError as exc:
        logger.exception("IdeaSoft token exchange failed")
        return _html_page(
            "Token alınamadı",
            f"<p>{html.escape(str(exc))}</p>",
        )

    variant = (
        await db.execute(
            select(Variant).where(Variant.variant_code == _YZN1024_SIZE_40_SKU)
        )
    ).scalar_one_or_none()

    sync_ok = False
    remaining = None
    if variant is not None:
        remaining = variant.stock_amount
        sync_ok = (await sync_stock_to_ideasoft(variant.variant_code)).ok

    sync_line = (
        f"<p>YZN1024 Siyah 40 yerel stok <strong>{remaining}</strong> "
        f"IdeaSoft'a gönderildi: <strong>{'başarılı' if sync_ok else 'başarısız (sunucu loguna bakın)'}</strong>.</p>"
        if variant is not None
        else "<p>YZN1024-siyah-40 yerel kayıt bulunamadı; sadece token kaydedildi.</p>"
    )

    return _html_page(
        "IdeaSoft bağlandı",
        "<p>Token kaydedildi. Artık kasa taramaları IdeaSoft'a yazılabilir.</p>"
        + sync_line
        + "<p>IdeaSoft admin panelinde YZN1024 / 40 numara stoğunu kontrol edin.</p>",
    )
