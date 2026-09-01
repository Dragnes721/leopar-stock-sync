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
    """
    Ana ürün (parent).

    IdeaSoft'ta rootProductStockCode = 0 olan kayıtlar buraya map edilir.
    Alt varyantlar (numara/renk) Variant tablosunda tutulur.
    """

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
    )


class Variant(Base):
    """
    Varyant / stok birimi.

    IdeaSoft'ta rootProductStockCode = ANA_URUN_KODU olan kayıtlar buraya map edilir.
    Kasa barkod okutmaları ve stok güncellemeleri (FOR UPDATE) bu tabloda döner.
    """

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
    trendyol_stock_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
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
    )


class IdeaSoftPushOutbox(Base):
    """
    Pending local → IdeaSoft stock pushes.

    One row per variant_code. POS commits the local change and this row
    in the same transaction; a background worker retries until IdeaSoft
    accepts the current local stock_amount.
    """

    __tablename__ = "ideasoft_push_outbox"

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
        Index("ix_ideasoft_push_outbox_variant_code", "variant_code", unique=True),
        Index("ix_ideasoft_push_outbox_next_retry_at", "next_retry_at"),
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


class SaleEvent(Base):
    """One sold or returned line, from store / IdeaSoft / Trendyol."""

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
