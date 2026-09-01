import secrets

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import APIKeyHeader

from app.config import get_settings

POS_API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)


def _presented_key(
    api_key: str | None,
    authorization: str | None,
) -> str:
    if api_key and api_key.strip():
        return api_key.strip()
    if authorization:
        scheme, _, remainder = authorization.partition(" ")
        if scheme.lower() == "bearer" and remainder.strip():
            return remainder.strip()
    return ""


async def require_pos_api_key(
    api_key: str | None = Depends(POS_API_KEY_HEADER),
    authorization: str | None = Header(default=None),
) -> None:
    """Reject POS/admin routes unless X-API-Key or Bearer token matches POS_API_KEY."""
    expected = get_settings().pos_api_key
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Kasa API anahtarı tanımlı değil",
        )

    presented = _presented_key(api_key, authorization)
    if not presented or not secrets.compare_digest(presented, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Geçersiz veya eksik kasa API anahtarı",
            headers={"WWW-Authenticate": "ApiKey"},
        )
