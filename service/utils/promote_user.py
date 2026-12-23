from __future__ import annotations

from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from database.session import DatabaseManager
from Backend.database.tables.user import User, UserRole
from .._base import Base


def promote(identifier: str, role: str) -> bool:
    """Promote a user to the requested supported role."""
    role = role.lower()
    if role not in {UserRole.ADMIN.value, UserRole.TEST.value}:
        raise ValueError("role must be 'admin' or 'test'")

    return promote_user(identifier, Base().get_manager, role)


def promote_user(identifier: str, db_manager: DatabaseManager, role: str) -> bool:
    """Promote a user identified by email address or user ID."""

    def _promote(session: Session) -> Optional[tuple[str, str]]:
        user = session.query(User).filter(
            or_(User.email == identifier, User.id == identifier)
        ).first()
        if user is None:
            return None
        
        user.role = UserRole.ADMIN if role.lower() == "admin" else UserRole.TEST
        return user.id, user.email or ""

    try:
        promoted = db_manager.run(_promote)
    finally:
        db_manager.dispose()

    if promoted is None:
        print(f"No user found with email or id={identifier!r}")
        return False

    user_id, email = promoted
    print(f"User {email or user_id!r} is now a {role.upper()}.")
    return True
