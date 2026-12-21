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
    trendyol_pull_overwrite_stock: bool = Field(
        default=False,
        validation_alias="TRENDYOL_PULL_OVERWRITE_STOCK",
    )
    trendyol_pull_cooldown_seconds: int = Field(
        default=300,
        validation_alias="TRENDYOL_PULL_COOLDOWN_SECONDS",
    )

    ticimax_domain: str = Field(
        default="",
        validation_alias="TICIMAX_DOMAIN",
    )
    ticimax_uye_kodu: str = Field(
        default="",
        validation_alias="TICIMAX_UYE_KODU",
    )
    ticimax_pull_interval_seconds: int = Field(
        default=60,
        validation_alias="TICIMAX_PULL_INTERVAL_SECONDS",
    )
    ticimax_pull_cooldown_seconds: int = Field(
        default=60,
        validation_alias="TICIMAX_PULL_COOLDOWN_SECONDS",
    )
    ticimax_soap_timeout_seconds: float = Field(
        default=30.0,
        validation_alias="TICIMAX_SOAP_TIMEOUT_SECONDS",
    )
    ticimax_wsdl_cache_path: str = Field(
        default=".cache/ticimax-wsdl.sqlite",
        validation_alias="TICIMAX_WSDL_CACHE_PATH",
    )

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

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ticimax_host(self) -> str:
        value = self.ticimax_domain.strip()
        if value.startswith("https://"):
            value = value[8:]
        elif value.startswith("http://"):
            value = value[7:]
        return value.split("/")[0].strip()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ticimax_enabled(self) -> bool:
        return bool(self.ticimax_host and self.ticimax_uye_kodu.strip())

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ticimax_urun_wsdl_url(self) -> str:
        return f"https://{self.ticimax_host}/Servis/UrunServis.svc?wsdl"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ticimax_siparis_wsdl_url(self) -> str:
        return f"https://{self.ticimax_host}/Servis/SiparisServis.svc?wsdl"


@lru_cache
def get_settings() -> Settings:
    return Settings()
