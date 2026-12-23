from __future__ import annotations

from datetime import date as date_, datetime
from typing import Optional

from sqlalchemy import (
    JSON, Date, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base, _uuid

class ItcEventModel(Base):

    __tablename__ = "itc_event"
    __table_args__ = (
        Index("ix_itc_event_user_key", "user_id", "itc_key"),
        Index("ix_itc_event_user_period", "user_id", "period_label"),
    )

    id:      Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False)

    event_type:   Mapped[str] = mapped_column(String(12), nullable=False)       
    itc_key:      Mapped[str] = mapped_column(String(320), nullable=False)
    kind:         Mapped[str] = mapped_column(String(8), nullable=False, default="invoice")
    period_label: Mapped[str] = mapped_column(String(32), nullable=False)

    gstin:          Mapped[Optional[str]]   = mapped_column(String(15))
    vendor_name:    Mapped[Optional[str]]   = mapped_column(String(255))
    invoice_number: Mapped[Optional[str]]   = mapped_column(String(128))
    invoice_date:   Mapped[Optional[date_]] = mapped_column(Date)
    invoice_value:  Mapped[float]           = mapped_column(Float, nullable=False, default=0.0)

    igst: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cgst: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sgst: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cess: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    reason:  Mapped[Optional[str]] = mapped_column(String(255))
    source:  Mapped[Optional[str]] = mapped_column(String(16))                
    bill_id: Mapped[Optional[str]] = mapped_column(ForeignKey("bill.id", ondelete="SET NULL"))

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)

class ItcPeriodModel(Base):

    __tablename__ = "itc_period"
    __table_args__ = (UniqueConstraint("user_id", "period_label", name="uq_itc_period"),)

    id:      Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False, index=True)

    period_label:  Mapped[str]  = mapped_column(String(32), nullable=False)
    period_start:  Mapped[Optional[date_]] = mapped_column(Date)
    period_end:    Mapped[Optional[date_]] = mapped_column(Date)
    summary:       Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    snapshot_hash: Mapped[str]  = mapped_column(String(64), nullable=False)
    event_count:   Mapped[int]  = mapped_column(Integer, nullable=False, default=0)

    committed_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)

class BillPaymentModel(Base):

    __tablename__ = "bill_payment"
    __table_args__ = (
        UniqueConstraint("bill_id", "bank_statement_id", name="uq_bill_payment_bank_row"),
        Index("ix_bill_payment_user", "user_id"),
    )

    id:      Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False)
    bill_id: Mapped[str] = mapped_column(ForeignKey("bill.id", ondelete="CASCADE"), nullable=False, index=True)

    bank_statement_id: Mapped[Optional[int]] = mapped_column(ForeignKey("bank_statement.id", ondelete="SET NULL"))

    amount:    Mapped[float]           = mapped_column(Float, nullable=False)
    paid_date: Mapped[date_]           = mapped_column(Date, nullable=False)
    source:    Mapped[str]             = mapped_column(String(8), nullable=False, default="bank")   
    confidence: Mapped[Optional[str]]  = mapped_column(String(8))
    narration: Mapped[Optional[str]]   = mapped_column(String(512))
    note:      Mapped[Optional[str]]   = mapped_column(String(255))

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)
