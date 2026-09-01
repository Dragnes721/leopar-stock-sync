from functools import lru_cache

from pydantic import Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    database_url: str = Field(..., validation_alias="DATABASE_URL")
    ideasoft_store_name: str = Field(..., validation_alias="IDEASOFT_STORE_NAME")
    ideasoft_client_id: str = Field(..., validation_alias="IDEASOFT_CLIENT_ID")
    ideasoft_client_secret: str = Field(..., validation_alias="IDEASOFT_CLIENT_SECRET")
    ideasoft_redirect_uri: str = Field(
        default="http://127.0.0.1:8000/api/v1/oauth/ideasoft/callback",
        validation_alias="IDEASOFT_REDIRECT_URI",
    )

    token_refresh_buffer_minutes: int = 5
    ideasoft_pull_interval_seconds: int = Field(
        default=60,
        validation_alias="IDEASOFT_PULL_INTERVAL_SECONDS",
    )
    pos_api_key: str = Field(
        ...,
        min_length=16,
        validation_alias="POS_API_KEY",
    )

    trendyol_seller_id: str = Field(
        default="",
        validation_alias="TRENDYOL_SELLER_ID",
    )
    trendyol_api_key: str = Field(
        default="",
        validation_alias="TRENDYOL_API_KEY",
    )
    trendyol_api_secret: str = Field(
        default="",
        validation_alias="TRENDYOL_API_SECRET",
    )
    trendyol_pull_interval_seconds: int = Field(
        default=60,
        validation_alias="TRENDYOL_PULL_INTERVAL_SECONDS",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ideasoft_store_base_url(self) -> str:
        return f"https://{self.ideasoft_store_name}.myideasoft.com"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ideasoft_api_base_url(self) -> str:
        return f"{self.ideasoft_store_base_url}/api"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ideasoft_oauth_token_url(self) -> str:
        return f"{self.ideasoft_store_base_url}/oauth/v2/token"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ideasoft_oauth_authorize_url(self) -> str:
        return f"{self.ideasoft_store_base_url}/panel/auth"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def trendyol_enabled(self) -> bool:
        return bool(
            self.trendyol_seller_id
            and self.trendyol_api_key
            and self.trendyol_api_secret
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def trendyol_api_base_url(self) -> str:
        return "https://apigw.trendyol.com/integration"


@lru_cache
def get_settings() -> Settings:
    return Settings()
