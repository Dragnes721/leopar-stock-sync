class OAuthTokenNotFoundError(Exception):
    """Raised when no OAuth token exists for the requested platform."""

    def __init__(self, platform: str) -> None:
        self.platform = platform
        super().__init__(f"No OAuth token found for platform '{platform}'")


class OAuthTokenRefreshError(Exception):
    """Raised when the OAuth provider rejects a token refresh request."""

    def __init__(self, platform: str, status_code: int, detail: str) -> None:
        self.platform = platform
        self.status_code = status_code
        self.detail = detail
        super().__init__(
            f"Failed to refresh OAuth token for '{platform}' "
            f"(HTTP {status_code}): {detail}"
        )


class OAuthTokenExchangeError(Exception):
    """Raised when exchanging an authorization code for tokens fails."""

    def __init__(self, platform: str, status_code: int, detail: str) -> None:
        self.platform = platform
        self.status_code = status_code
        self.detail = detail
        super().__init__(
            f"Failed to exchange OAuth code for '{platform}' "
            f"(HTTP {status_code}): {detail}"
        )
