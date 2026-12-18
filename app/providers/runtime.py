from app.providers.base import EcommerceProvider

_provider: EcommerceProvider | None = None


def get_ecommerce_provider() -> EcommerceProvider | None:
    return _provider


def set_ecommerce_provider(provider: EcommerceProvider | None) -> None:
    global _provider
    _provider = provider
