from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.exceptions import (
    OAuthTokenExchangeError,
    OAuthTokenNotFoundError,
    OAuthTokenRefreshError,
)
from app.models import OAuthToken

PLATFORM_IDEASOFT = "ideasoft"


class IdeaSoftAuthManager:
    """Thread-safe OAuth2 token manager with pessimistic row locking."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def get_valid_token(self, db: AsyncSession) -> str:
        """
        Return a valid access token, refreshing under row-level lock when needed.

        Uses SELECT ... FOR UPDATE to serialize concurrent refresh attempts
        and prevent thundering herd against the IdeaSoft token endpoint.
        """
        async with db.begin():
            token_row = await self._lock_token_row(db)

            if not self._needs_refresh(token_row.expires_at):
                return token_row.access_token

            refreshed = await self._refresh_access_token(token_row.refresh_token)

            token_row.access_token = refreshed["access_token"]
            if new_refresh := refreshed.get("refresh_token"):
                token_row.refresh_token = new_refresh
            token_row.expires_at = datetime.now(UTC) + timedelta(
                seconds=int(refreshed["expires_in"])
            )
            token_row.updated_at = datetime.now(UTC)

            return token_row.access_token

    async def exchange_authorization_code(self, code: str) -> dict[str, Any]:
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._settings.ideasoft_redirect_uri,
            "client_id": self._settings.ideasoft_client_id,
            "client_secret": self._settings.ideasoft_client_secret,
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                self._settings.ideasoft_oauth_token_url,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

        if response.is_error:
            raise OAuthTokenExchangeError(
                PLATFORM_IDEASOFT,
                response.status_code,
                response.text,
            )

        data = response.json()
        if "access_token" not in data or "expires_in" not in data:
            raise OAuthTokenExchangeError(
                PLATFORM_IDEASOFT,
                response.status_code,
                f"Malformed token response: {data}",
            )
        return data

    async def save_token_pair(
        self, db: AsyncSession, token_payload: dict[str, Any]
    ) -> None:
        expires_at = datetime.now(UTC) + timedelta(
            seconds=int(token_payload["expires_in"])
        )
        now = datetime.now(UTC)
        access_token = token_payload["access_token"]
        refresh_token = token_payload.get("refresh_token")

        async with db.begin():
            result = await db.execute(
                select(OAuthToken)
                .where(OAuthToken.platform == PLATFORM_IDEASOFT)
                .with_for_update()
            )
            token_row = result.scalar_one_or_none()

            if token_row is None:
                if not refresh_token:
                    raise OAuthTokenExchangeError(
                        PLATFORM_IDEASOFT,
                        0,
                        "Token response did not include a refresh_token",
                    )
                db.add(
                    OAuthToken(
                        platform=PLATFORM_IDEASOFT,
                        access_token=access_token,
                        refresh_token=refresh_token,
                        expires_at=expires_at,
                    )
                )
                return

            token_row.access_token = access_token
            if refresh_token:
                token_row.refresh_token = refresh_token
            token_row.expires_at = expires_at
            token_row.updated_at = now

    async def _lock_token_row(self, db: AsyncSession) -> OAuthToken:
        result = await db.execute(
            select(OAuthToken)
            .where(OAuthToken.platform == PLATFORM_IDEASOFT)
            .with_for_update()
        )
        token_row = result.scalar_one_or_none()

        if token_row is None:
            raise OAuthTokenNotFoundError(PLATFORM_IDEASOFT)

        return token_row

    def _needs_refresh(self, expires_at: datetime) -> bool:
        threshold = datetime.now(UTC) + timedelta(
            minutes=self._settings.token_refresh_buffer_minutes
        )
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return expires_at <= threshold

    async def _refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self._settings.ideasoft_client_id,
            "client_secret": self._settings.ideasoft_client_secret,
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                self._settings.ideasoft_oauth_token_url,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

        if response.is_error:
            raise OAuthTokenRefreshError(
                PLATFORM_IDEASOFT,
                response.status_code,
                response.text,
            )

        data = response.json()
        if "access_token" not in data or "expires_in" not in data:
            raise OAuthTokenRefreshError(
                PLATFORM_IDEASOFT,
                response.status_code,
                f"Malformed token response: {data}",
            )

        return data
