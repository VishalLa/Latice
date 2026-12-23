from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base


class JournalAccountMemoryModel(Base):
    """User-approved mapping from a bank narration and direction to an account."""

    __tablename__ = "journal_account_memory"
    __table_args__ = (
        Index(
            "uq_journal_account_memory_user_direction_signature",
            "user_id",
            "direction",
            "narration_signature",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("user.id"), nullable=False, index=True
    )
    narration: Mapped[str] = mapped_column(Text, nullable=False)
    narration_signature: Mapped[str] = mapped_column(String(512), nullable=False)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)
    counter_account: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
