from decimal import Decimal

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


class FamilyStockItem(BaseModel):
    barcode: str = Field(..., min_length=1, max_length=50)
    stock_amount: int = Field(..., ge=0)

    @field_validator("barcode", mode="before")
    @classmethod
    def strip_barcode(cls, value: object) -> object:
        return _strip_barcode(value)


class FamilyStockUpdateRequest(BaseModel):
    barcode: str = Field(..., min_length=1, max_length=50)
    items: list[FamilyStockItem] = Field(..., min_length=1)

    @field_validator("barcode", mode="before")
    @classmethod
    def strip_barcode(cls, value: object) -> object:
        return _strip_barcode(value)


class FamilyStockUpdateResponse(ProductDisplay):
    updated: int
    unchanged: int


# Backward-compatible aliases used by the original scan endpoint.
StockDecreaseRequest = StockQuantityRequest
StockDecreaseResponse = StockQuantityResponse
