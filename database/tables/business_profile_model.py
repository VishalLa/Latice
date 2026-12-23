from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import Base, _uuid

if TYPE_CHECKING:
    from .user import User


class BusinessProfileModel(Base):

    __tablename__ = "business_profile"
    __table_args__ = (
        UniqueConstraint("user_id", "gstin", name="uq_business_profile_user_gstin"),
    )

    id:        Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id:   Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False, index=True)

    legal_name: Mapped[str]           = mapped_column(String(255), nullable=False)
    trade_name: Mapped[Optional[str]] = mapped_column(String(255))

    gstin:      Mapped[Optional[str]] = mapped_column(String(15))
    pan:        Mapped[Optional[str]] = mapped_column(String(10))
    tan:        Mapped[Optional[str]] = mapped_column(String(10))
    state_code: Mapped[Optional[str]] = mapped_column(String(2))

    registration_type: Mapped[str] = mapped_column(String(16), nullable=False, default="regular")
    filing_frequency:  Mapped[str] = mapped_column(String(10), nullable=False, default="monthly")

    aato_over_5cr:            Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    buyer_turnover_over_10cr: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tax_audit_liable:         Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), default=datetime.utcnow, onupdate=datetime.utcnow
    )

    user: Mapped["User"] = relationship(back_populates="business_profiles")
