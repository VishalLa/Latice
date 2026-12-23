from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base, _uuid

class FirmModel(Base):

    __tablename__ = "firm"

    id:    Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name:  Mapped[str] = mapped_column(String(255), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False)

    require_four_eyes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)

class FirmMemberModel(Base):
    __tablename__ = "firm_member"
    __table_args__ = (UniqueConstraint("firm_id", "user_id", name="uq_firm_member"),)

    id:      Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firm.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False, index=True)
    role:    Mapped[str] = mapped_column(String(10), nullable=False)        

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)

class FirmClientModel(Base):

    __tablename__ = "firm_client"
    __table_args__ = (UniqueConstraint("client_user_id", name="uq_firm_client_workspace"),)

    id:             Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    firm_id:        Mapped[str] = mapped_column(ForeignKey("firm.id", ondelete="CASCADE"), nullable=False, index=True)
    client_user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False, index=True)
    display_name:   Mapped[str] = mapped_column(String(255), nullable=False)
    status:         Mapped[str] = mapped_column(String(10), nullable=False, default="active")      
    created_by:     Mapped[Optional[str]] = mapped_column(String(36))

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow)

class ClientAccessModel(Base):

    __tablename__ = "client_access"
    __table_args__ = (UniqueConstraint("client_user_id", "member_user_id", name="uq_client_access"),)

    id:             Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    firm_id:        Mapped[str] = mapped_column(ForeignKey("firm.id", ondelete="CASCADE"), nullable=False)
    client_user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False, index=True)
    member_user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False)

class ApprovalModel(Base):

    __tablename__ = "approval"
    __table_args__ = (UniqueConstraint("client_user_id", "kind", "period_label", name="uq_approval"),)

    id:             Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    firm_id:        Mapped[str] = mapped_column(ForeignKey("firm.id", ondelete="CASCADE"), nullable=False, index=True)
    client_user_id: Mapped[str] = mapped_column(ForeignKey("user.id"), nullable=False, index=True)

    kind:         Mapped[str] = mapped_column(String(8), nullable=False)         
    period_label: Mapped[str] = mapped_column(String(32), nullable=False)
    status:       Mapped[str] = mapped_column(String(10), nullable=False, default="draft")
    version:      Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    prepared_by: Mapped[Optional[str]]      = mapped_column(String(36))
    prepared_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    reviewed_by: Mapped[Optional[str]]      = mapped_column(String(36))
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    note:        Mapped[Optional[str]]      = mapped_column(String(500))

    snapshot:      Mapped[dict]          = mapped_column(JSON, nullable=False, default=dict)
    snapshot_hash: Mapped[Optional[str]] = mapped_column(String(64))

    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), default=datetime.utcnow, onupdate=datetime.utcnow)

class AuditLogModel(Base):

    __tablename__ = "audit_log"
    __table_args__ = (
        UniqueConstraint("firm_id", "seq", name="uq_audit_firm_seq"),
        Index("ix_audit_firm_client", "firm_id", "client_user_id"),
    )

    id:      Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    firm_id: Mapped[str] = mapped_column(ForeignKey("firm.id", ondelete="CASCADE"), nullable=False)
    seq:     Mapped[int] = mapped_column(Integer, nullable=False)

    actor_user_id:  Mapped[str]           = mapped_column(String(36), nullable=False)
    client_user_id: Mapped[Optional[str]] = mapped_column(String(36))
    action:         Mapped[str]           = mapped_column(String(64), nullable=False)
    entity_type:    Mapped[Optional[str]] = mapped_column(String(32))
    entity_id:      Mapped[Optional[str]] = mapped_column(String(64))
    details:        Mapped[dict]          = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    prev_hash:  Mapped[str]      = mapped_column(String(64), nullable=False)
    hash:       Mapped[str]      = mapped_column(String(64), nullable=False)
