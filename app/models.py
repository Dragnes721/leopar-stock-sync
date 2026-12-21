from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_oauth_tokens_platform", "platform", unique=True),
    )


class Product(Base):
    """Ana ürün (parent). Alt varyantlar (numara/renk) Variant tablosunda tutulur."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    stock_code: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    brand: Mapped[str] = mapped_column(String(255), nullable=False)
    main_category: Mapped[str] = mapped_column(String(255), nullable=False)
    tax_rate: Mapped[int] = mapped_column(Integer, nullable=False)
    base_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    discount_percent: Mapped[Decimal | None] = mapped_column(
        Numeric(5, 2),
        nullable=True,
    )
    tax_included: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    ticimax_product_card_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    variants: Mapped[list["Variant"]] = relationship(
        back_populates="product",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index("ix_products_stock_code", "stock_code", unique=True),
        Index("ix_products_ticimax_product_card_id", "ticimax_product_card_id", unique=True),
    )


class Variant(Base):
    """Varyant / stok birimi. Kasa barkod ve stok güncellemeleri (FOR UPDATE) burada."""

    __tablename__ = "variants"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
    )
    variant_code: Mapped[str] = mapped_column(String(50), nullable=False)
    barcode: Mapped[str] = mapped_column(String(50), nullable=False)
    size: Mapped[str] = mapped_column(String(50), nullable=False)
    color: Mapped[str] = mapped_column(String(100), nullable=False)
    stock_amount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ideasoft_stock_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ticimax_stock_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ticimax_variation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    trendyol_stock_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ticimax_pushed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    trendyol_pushed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    list_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    sale_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    product: Mapped["Product"] = relationship(back_populates="variants")

    __table_args__ = (
        Index("ix_variants_product_id", "product_id"),
        Index("ix_variants_variant_code", "variant_code", unique=True),
        Index("ix_variants_barcode", "barcode", unique=True),
        Index("ix_variants_ticimax_variation_id", "ticimax_variation_id"),
    )


class EcommercePushOutbox(Base):
    """
    Pending local → Ticimax stock pushes (quantity only).

    One row per normalized barcode. POS commits the local change and this row
    in the same transaction; a background worker retries until Ticimax accepts
    the current local stock_amount. Successful push also writes
    variants.ticimax_stock_amount = pushed_qty and ticimax_pushed_at
    (echo / stale-read guard).
    """

    __tablename__ = "ecommerce_push_outbox"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    barcode: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_ecommerce_push_outbox_barcode", "barcode", unique=True),
        Index("ix_ecommerce_push_outbox_next_retry_at", "next_retry_at"),
        Index("ix_ecommerce_push_outbox_status_retry", "status", "next_retry_at"),
    )


class TrendyolPushOutbox(Base):
    """
    Pending local → Trendyol stock pushes (quantity only, never price).

    One row per variant_code. POS commits the local change and this row
    in the same transaction; a background worker retries until Trendyol
    accepts the current local stock_amount.
    """

    __tablename__ = "trendyol_push_outbox"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    variant_code: Mapped[str] = mapped_column(String(50), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        Index("ix_trendyol_push_outbox_variant_code", "variant_code", unique=True),
        Index("ix_trendyol_push_outbox_next_retry_at", "next_retry_at"),
    )


class StockAdjustment(Base):
    """Manual POS stock correction audit (never mixed into sale_events reports)."""

    __tablename__ = "stock_adjustments"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    variant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    barcode: Mapped[str] = mapped_column(String(50), nullable=False)
    variant_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    product_id: Mapped[int] = mapped_column(Integer, nullable=False)
    product_name: Mapped[str] = mapped_column(String(500), nullable=False)
    size: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    color: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    old_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    new_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        Index("ix_stock_adjustments_created_at", "created_at"),
        Index("ix_stock_adjustments_variant_id", "variant_id"),
        Index("ix_stock_adjustments_product_id", "product_id"),
    )


class SaleEvent(Base):
    """One sold or returned line (magaza / ticimax / ideasoft legacy / trendyol)."""

    __tablename__ = "sale_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    external_id: Mapped[str] = mapped_column(String(120), nullable=False)
    order_ref: Mapped[str | None] = mapped_column(String(80), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    barcode: Mapped[str] = mapped_column(String(50), nullable=False)
    variant_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    product_name: Mapped[str] = mapped_column(String(500), nullable=False)
    size: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    color: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        Index("ix_sale_events_channel_external", "channel", "external_id", unique=True),
        Index("ix_sale_events_occurred_at", "occurred_at"),
        Index("ix_sale_events_channel_occurred", "channel", "occurred_at"),
    )
