from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator


def _strip_barcode(value: object) -> object:
    if isinstance(value, str):
        return value.strip()
    return value


class StockQuantityRequest(BaseModel):
    barcode: str = Field(..., min_length=1, max_length=50)
    quantity: int = Field(default=1, ge=1)

    @field_validator("barcode", mode="before")
    @classmethod
    def strip_barcode(cls, value: object) -> object:
        return _strip_barcode(value)


class SizeAvailability(BaseModel):
    size: str
    stock: int


class FamilyVariant(BaseModel):
    barcode: str
    variant_code: str
    size: str
    stock_amount: int


class FamilyColorGroup(BaseModel):
    color: str
    sizes: list[FamilyVariant]


class FamilyPanel(BaseModel):
    product_name: str
    by_color: list[FamilyColorGroup]


class ProductDisplay(BaseModel):
    product_id: int
    barcode: str
    variant_code: str
    product_name: str
    brand: str
    color: str
    size: str
    stock_amount: int
    list_price: Decimal
    sale_price: Decimal
    discount_percent: Decimal
    tax_rate: int
    color_count: int
    variant_count: int
    colors: list[str]
    sizes_for_color: list[SizeAvailability]
    family: FamilyPanel


class StockQuantityResponse(ProductDisplay):
    quantity: int
    remaining_stock: int


class StockLookupResponse(ProductDisplay):
    pass


class CheckoutItem(BaseModel):
    barcode: str = Field(..., min_length=1, max_length=50)
    quantity: int = Field(default=1, ge=1, le=99)
    discount_base: Literal["sale", "list"] = "sale"
    discount_type: Literal["amount", "percent"] = "amount"
    discount_value: Decimal = Field(default=Decimal("0"), ge=0)

    @field_validator("barcode", mode="before")
    @classmethod
    def strip_barcode(cls, value: object) -> object:
        return _strip_barcode(value)


class CheckoutRequest(BaseModel):
    items: list[CheckoutItem] = Field(..., min_length=1, max_length=50)


class CheckoutLine(BaseModel):
    barcode: str
    product_name: str
    size: str
    color: str
    quantity: int
    list_price: Decimal
    catalog_sale_price: Decimal
    unit_price: Decimal
    line_total: Decimal
    remaining_stock: int


class CheckoutResponse(BaseModel):
    items: list[CheckoutLine]
    total_quantity: int
    total_amount: Decimal
    discount_total: Decimal


class CatalogProductRow(BaseModel):
    id: int
    stock_code: str
    name: str
    brand: str
    variant_count: int
    total_stock: int = 0
    image_url: str | None = None


class CatalogVariantRow(BaseModel):
    variant_id: int
    barcode: str
    variant_code: str
    size: str
    color: str
    stock_amount: int
    list_price: Decimal | None = None
    sale_price: Decimal | None = None


class CatalogProductDetail(BaseModel):
    id: int
    stock_code: str
    name: str
    brand: str
    list_price: Decimal
    sale_price: Decimal | None = None
    image_url: str | None = None
    total_stock: int = 0
    variants: list[CatalogVariantRow]


class ManualStockItem(BaseModel):
    variant_id: int = Field(..., ge=1)
    expected_stock: int = Field(..., ge=0)
    new_stock: int = Field(..., ge=0)


class ManualStockUpdateRequest(BaseModel):
    product_id: int = Field(..., ge=1)
    items: list[ManualStockItem] = Field(..., min_length=1, max_length=200)


class ManualStockConflict(BaseModel):
    variant_id: int
    barcode: str
    size: str
    color: str
    expected_stock: int
    actual_stock: int
    requested_stock: int


class ManualStockUpdateResponse(BaseModel):
    updated: int
    product_id: int
    variants: list[CatalogVariantRow]


class OutboxHealthItem(BaseModel):
    id: int
    barcode: str
    status: str
    attempts: int
    last_error: str | None
    next_retry_at: datetime | None = None
    product_name: str | None = None
    size: str | None = None
    color: str | None = None
    variant_code: str | None = None
    stock_amount: int | None = None


class OutboxHealthResponse(BaseModel):
    pending_due: int
    dead: int
    items: list[OutboxHealthItem]


class OutboxRetryRequest(BaseModel):
    ids: list[int] | None = None
    all_dead: bool = False


class OutboxRetryResponse(BaseModel):
    reset: int


# Backward-compatible aliases used by the original scan endpoint.
StockDecreaseRequest = StockQuantityRequest
StockDecreaseResponse = StockQuantityResponse
