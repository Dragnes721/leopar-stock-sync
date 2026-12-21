from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.providers.soap_util import as_money


def normalize_barcode(value: str | None) -> str:
    return (value or "").strip()


class ProductCardDTO(BaseModel):
    """Ticimax UrunKarti — ürün adı varyasyonda değil bu kartta durur."""

    external_id: int
    name: str
    sku: str = ""
    brand: str = ""
    main_category: str = ""
    image_url: str | None = None
    active: bool = True
    tax_rate: int = 0
    tax_included: bool = True
    variant_ids: list[int] = Field(default_factory=list)
    variant_barcodes: list[str] = Field(default_factory=list)


class VariationDTO(BaseModel):
    barcode: str
    sku: str = ""
    product_name: str = ""
    size: str = ""
    color: str = ""
    stock: int = 0
    list_price: Decimal = Decimal("0.00")
    sale_price: Decimal | None = None
    tax_rate: int = 0
    tax_included: bool = True
    active: bool = True
    external_id: int | None = None
    product_card_id: int | None = None

    @field_validator("list_price", mode="before")
    @classmethod
    def _list_price(cls, value: object) -> Decimal:
        return as_money(value) or Decimal("0.00")

    @field_validator("sale_price", mode="before")
    @classmethod
    def _sale_price(cls, value: object) -> Decimal | None:
        if value is None or value == "":
            return None
        amount = as_money(value)
        # Indirim yokken Ticimax IndirimliFiyati=0 gönderir → sale_price yok.
        if amount is None or amount <= 0:
            return None
        return amount

    @field_validator("barcode", mode="before")
    @classmethod
    def _barcode(cls, value: object) -> str:
        return normalize_barcode(str(value) if value is not None else "")

    @field_validator("stock", mode="before")
    @classmethod
    def _stock_floor(cls, value: object) -> int:
        try:
            qty = int(round(float(value)))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            qty = 0
        return max(0, qty)


class OrderItemDTO(BaseModel):
    barcode: str
    quantity: int
    product_name: str = ""
    unit_price: Decimal = Decimal("0.00")
    size: str = ""

    @field_validator("unit_price", mode="before")
    @classmethod
    def _money(cls, value: object) -> Decimal | None:
        if value is None or value == "":
            return Decimal("0.00")
        return as_money(value) or Decimal("0.00")

    @field_validator("barcode", mode="before")
    @classmethod
    def _barcode(cls, value: object) -> str:
        return normalize_barcode(str(value) if value is not None else "")


class OrderDTO(BaseModel):
    external_id: str
    occurred_at: datetime
    items: list[OrderItemDTO] = Field(default_factory=list)
    order_ref: str | None = None
    stock_dropped: bool = False
    cancelled: bool = False
    status_code: int | None = None
    status_text: str = ""
    payment_type: int | None = None
    payment_approved: int | None = None
