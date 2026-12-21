from __future__ import annotations

from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from database import BusinessProfileModel, DatabaseManager
from ledger.business_profile import clean_profile, describe_entity

from ..utils.helper import _fail, _log_db_errors

_MAX_PROFILES_PER_USER = 50

class ProfileService:
    """Validate and manage the business profiles owned by each user.

    A user can keep multiple registrations, but only one profile should be the
    default. Profile data is normalized by ``clean_profile`` before it is
    stored, and each query is scoped by ``user_id``.
    """

    def __init__(self, db_manager: DatabaseManager) -> None:
        """Create the service with the shared database manager."""
        self.db_manager = db_manager
        
    @staticmethod
    def _profile_dict(profile: BusinessProfileModel) -> Dict[str, Any]:
        """Serialize a business profile for API responses."""
        return {
            "id": profile.id,
            "legal_name": profile.legal_name,
            "trade_name": profile.trade_name,
            "gstin": profile.gstin,
            "pan": profile.pan,
            "tan": profile.tan,
            "state_code": profile.state_code,
            "registration_type": profile.registration_type,
            "filing_frequency": profile.filing_frequency,
            "aato_over_5cr": bool(profile.aato_over_5cr),
            "buyer_turnover_over_10cr": bool(profile.buyer_turnover_over_10cr),
            "tax_audit_liable": bool(profile.tax_audit_liable),
            "is_default": bool(profile.is_default),
            "entity_type": describe_entity(profile.pan),
            "created_at": profile.created_at.isoformat() if profile.created_at else None,
            "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
        }
        

    @staticmethod
    def _owned_profile(
        session: Session,
        user_id: str,
        profile_id: str,
    ) -> Optional[BusinessProfileModel]:
        """Find a profile only when it belongs to the requesting user."""
        return session.query(BusinessProfileModel).filter(
            BusinessProfileModel.id == profile_id,
            BusinessProfileModel.user_id == user_id,
        ).one_or_none()


    @staticmethod
    def _clear_default(
        session: Session,
        user_id: str,
        except_id: Optional[str] = None,
    ) -> None:
        """Unset the user's current default profile, except for one selected row."""
        profiles = session.query(BusinessProfileModel).filter(
            BusinessProfileModel.user_id == user_id,
            BusinessProfileModel.is_default.is_(True),
        ).all()
        for profile in profiles:
            if profile.id != except_id:
                profile.is_default = False

    def list_profiles(self, user_id: str) -> Dict[str, Any]:
        """List the user's profiles, with the default profile first."""
        def _op(session: Session) -> Dict[str, Any]:
            profiles = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id
            ).order_by(
                BusinessProfileModel.is_default.desc(),
                BusinessProfileModel.created_at,
            ).all()
            return {
                "ok": True,
                "profiles": [self._profile_dict(profile) for profile in profiles],
            }

        return self.db_manager.run(_op)

    def get_profile(
        self,
        user_id: str,
        profile_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get a profile by ID or return the user's default profile."""
        def _op(session: Session) -> Dict[str, Any]:
            if profile_id:
                profile = self._owned_profile(session, user_id, profile_id)
            else:
                profile = session.query(BusinessProfileModel).filter(
                    BusinessProfileModel.user_id == user_id,
                    BusinessProfileModel.is_default.is_(True),
                ).order_by(BusinessProfileModel.created_at).first()

            if profile is None:
                return _fail("not_found", "Business profile not found.")
            return {"ok": True, "profile": self._profile_dict(profile)}

        return self.db_manager.run(_op)

    @_log_db_errors("creating business profile")
    def create_profile(
        self,
        user_id: str,
        data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate and create a profile, selecting a default when needed."""
        checked = clean_profile(data, partial=False)
        if not checked.ok:
            return _fail("validation", *checked.errors)

        def _op(session: Session) -> Dict[str, Any]:
            existing = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == user_id
            ).all()
            if len(existing) >= _MAX_PROFILES_PER_USER:
                return _fail(
                    "validation",
                    f"At most {_MAX_PROFILES_PER_USER} profiles are allowed.",
                )

            gstin = checked.clean.get("gstin")
            if gstin and any(profile.gstin == gstin for profile in existing):
                return _fail("conflict", f"A profile with GSTIN {gstin} already exists.")

            make_default = not existing or bool(checked.clean.get("is_default"))
            if make_default:
                self._clear_default(session, user_id)

            values = {**checked.clean, "is_default": make_default}
            profile = BusinessProfileModel(user_id=user_id, **values)
            session.add(profile)
            session.flush()
            return {
                "ok": True,
                "profile": self._profile_dict(profile),
                "warnings": checked.warnings,
            }

        return self.db_manager.run(_op)

    @_log_db_errors("updating business profile")
    def update_profile(
        self,
        user_id: str,
        profile_id: str,
        data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Apply a validated partial update to one of the user's profiles.

        GSTIN, PAN, and state values are revalidated together. When a supplied
        GSTIN has no explicit PAN or state, ``clean_profile`` derives those
        values from that registration before the update is stored.
        """
        checked = clean_profile(data, partial=True)
        if not checked.ok:
            return _fail("validation", *checked.errors)

        def _op(session: Session) -> Dict[str, Any]:
            profile = self._owned_profile(session, user_id, profile_id)
            if profile is None:
                return _fail("not_found", "Business profile not found.")

            merged = {
                "legal_name": profile.legal_name,
                "trade_name": profile.trade_name,
                "gstin": profile.gstin,
                "pan": profile.pan,
                "tan": profile.tan,
                "state_code": profile.state_code,
                "registration_type": profile.registration_type,
                "filing_frequency": profile.filing_frequency,
                "aato_over_5cr": profile.aato_over_5cr,
                "buyer_turnover_over_10cr": profile.buyer_turnover_over_10cr,
                "tax_audit_liable": profile.tax_audit_liable,
                "is_default": profile.is_default,
            }
            merged.update(checked.clean)

            if checked.clean.get("gstin") and "pan" not in checked.clean:
                merged["pan"] = None
            if checked.clean.get("gstin") and "state_code" not in checked.clean:
                merged["state_code"] = None

            full = clean_profile(
                {
                    key: value
                    for key, value in merged.items()
                    if value is not None or key in checked.clean
                },
                partial=False,
            )
            if not full.ok:
                return _fail("validation", *full.errors)

            new_gstin = full.clean.get("gstin")
            if new_gstin and new_gstin != profile.gstin:
                conflict = session.query(BusinessProfileModel).filter(
                    BusinessProfileModel.user_id == user_id,
                    BusinessProfileModel.gstin == new_gstin,
                    BusinessProfileModel.id != profile.id,
                ).first()
                if conflict:
                    return _fail(
                        "conflict",
                        f"A profile with GSTIN {new_gstin} already exists.",
                    )

            if "is_default" in checked.clean:
                if checked.clean["is_default"]:
                    self._clear_default(session, user_id, except_id=profile.id)
                elif profile.is_default:
                    return _fail(
                        "validation",
                        "Make another profile the default instead of unsetting this one.",
                    )

            for key, value in full.clean.items():
                setattr(profile, key, value)
            session.flush()
            return {
                "ok": True,
                "profile": self._profile_dict(profile),
                "warnings": full.warnings,
            }

        return self.db_manager.run(_op)

    @_log_db_errors("deleting business profile")
    def delete_profile(
        self,
        user_id: str,
        profile_id: str,
    ) -> Dict[str, Any]:
        """Delete an owned profile and promote the oldest remaining profile."""
        def _op(session: Session) -> Dict[str, Any]:
            profile = self._owned_profile(session, user_id, profile_id)
            if profile is None:
                return _fail("not_found", "Business profile not found.")

            was_default = profile.is_default
            session.delete(profile)
            session.flush()
            if was_default:
                replacement = session.query(BusinessProfileModel).filter(
                    BusinessProfileModel.user_id == user_id
                ).order_by(BusinessProfileModel.created_at).first()
                if replacement is not None:
                    replacement.is_default = True

            return {"ok": True}

        return self.db_manager.run(_op)

    @staticmethod
    def default_for(
        session: Session,
        user_id: str,
    ) -> Optional[BusinessProfileModel]:
        """Return the default profile using an existing database session."""
        return session.query(BusinessProfileModel).filter(
            BusinessProfileModel.user_id == user_id,
            BusinessProfileModel.is_default.is_(True),
        ).order_by(BusinessProfileModel.created_at).first()
