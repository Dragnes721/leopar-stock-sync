from abc import ABC, abstractmethod

from app.providers.dto import OrderDTO, ProductCardDTO, VariationDTO


class EcommerceProvider(ABC):
    """POS / PostgreSQL iş mantığını e-ticaret SOAP/REST sağlayıcısından ayırır."""

    @abstractmethod
    async def start(self) -> None:
        """WSDL/HTTP istemcilerini aç (FastAPI lifespan)."""

    @abstractmethod
    async def aclose(self) -> None:
        """httpx / SOAP transport'u kapat."""

    @abstractmethod
    async def list_product_cards(
        self,
        *,
        page_start: int = 0,
        page_size: int = 100,
    ) -> list[ProductCardDTO]:
        """SelectUrun: UrunKartiID → UrunAdi (ve stok kodu / kategori)."""

    @abstractmethod
    async def list_variations(
        self,
        *,
        barcode: str | None = None,
        product_card_id: int | None = None,
        page_start: int = 0,
        page_size: int = 100,
    ) -> list[VariationDTO]:
        """SelectVaryasyon. Barkodsuz satırlar atlanır. product_card_id join için."""

    @abstractmethod
    async def get_variation_by_barcode(self, barcode: str) -> VariationDTO | None:
        """Tek barkod. Push için variation_id yoksa ve etiket yenileme için."""

    @abstractmethod
    async def push_stock(
        self,
        barcode: str,
        quantity: int,
        *,
        variation_id: int | None = None,
    ) -> int:
        """
        Stok bas: max(0, quantity). Fiyat gönderme.

        variation_id (variants.ticimax_variation_id) doluysa SelectVaryasyon
        atlanır; None ise barkodla sorulup dönen ID cache'lenmek üzere
        döndürülür.
        """

    @abstractmethod
    async def refresh_variation_price(self, barcode: str) -> VariationDTO | None:
        """Etiket ekranı 'Fiyatı Ticimax'tan Yenile' — isteğe bağlı SOAP."""

    @abstractmethod
    async def list_pending_orders(self) -> list[OrderDTO]:
        """EntegrasyonAktarildi=0 siparişler. Kalemler barkod zorunlu."""

    @abstractmethod
    async def get_order_by_id(self, order_id: str) -> OrderDTO | None:
        """Tek SiparisID. İptal/iade doğrulaması için."""

    @abstractmethod
    async def mark_order_exported(self, order_id: str) -> None:
        """İşlenen SiparisID'yi sağlayıcıda aktarıldı işaretle."""
