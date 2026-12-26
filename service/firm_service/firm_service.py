from __future__ import annotations

import secrets
import uuid
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import (
    User,
    UserStatus,
    ApprovalModel, 
    AuditLogModel, 
    BillModel, 
    BusinessProfileModel, 
    ClientAccessModel, 
    DatabaseManager,
    FirmClientModel, 
    FirmMemberModel, 
    FirmModel, 
    GSTR1RecordModel, 
    ItcPeriodModel, 
    TDSEntryModel,
)

from ledger import (
    GSTR1Builder, clean_profile, 
    APPROVAL_KINDS, GENESIS, ROLES, assess_client, can, can_assign, can_manage_member, chain_hash,
    effective_status, four_eyes_error, next_status, snapshot_hash, statutory_due_dates, verify_chain,
)

from ..utils.helper import _fail, _to_date, _now, _jsonable, _log_db_errors

_MAX_FIRMS_PER_USER = 20
_FORBIDDEN = _fail("forbidden", "You do not have access to this client.")


class FirmService:
    """Manage accounting firms and their client workspaces.

    Every public operation accepts the acting user's ID and checks membership
    and permissions before reading or changing firm-scoped data. Database work
    runs through the injected ``DatabaseManager``. Methods return dictionaries
    with ``ok`` and, for validation or authorization failures, error details.
    """

    def __init__(self, db_manager: DatabaseManager) -> None:
        """Create the service with the application's shared database manager."""
        self.db_manager = db_manager

    def _run(self, op):
        """Run a transaction and retry audit-sequence uniqueness conflicts.

        Audit entries use a per-firm sequence number. If concurrent writers
        select the same next number, the database rejects one transaction and
        this helper retries it with a fresh session.
        """
        for attempt in range(5):
            try:
                return self.db_manager.run(op)
            except IntegrityError as exc:
                if "audit_log" in str(exc) and attempt < 4:
                    continue
                raise
            
    @staticmethod
    def _membership(
        session: Session, 
        firm_id: str, 
        user_id: str
    ) -> Optional[FirmMemberModel]:
        """Find the user's membership row for a firm, if one exists."""
        return session.query(FirmMemberModel).filter(
            FirmMemberModel.firm_id == firm_id, 
            FirmMemberModel.user_id == user_id
        ).one_or_none()
        
    
    @staticmethod    
    def _audit(
        session: Session, 
        firm_id: str, 
        actor: str, 
        action: str, 
        *, 
        entity_type: str = "",
        entity_id: str = "", 
        client: Optional[str] = None, 
        details: Optional[dict] = None
    ) -> None:
        """Append and flush the next entry in a firm's tamper-evident audit chain."""
        last = (
            session.query(AuditLogModel).
            filter(AuditLogModel.firm_id == firm_id).
            order_by(AuditLogModel.seq.desc())
            .first()
        )
        row = {
            "seq": (last.seq + 1) if last else 1, 
            "actor_user_id": actor, 
            "client_user_id": client, 
            "action": action,
            "entity_type": entity_type or "", 
            "entity_id": entity_id or "", 
            "details": _jsonable(details or {}),
            "created_at": _now(),
        }
        prev = last.hash if last else GENESIS
        session.add(
            AuditLogModel(
                firm_id=firm_id, 
                prev_hash=prev, 
                hash=chain_hash(prev, row), 
                **row
            )
        )
        session.flush()
        
    @staticmethod
    def _audit_dict(m: AuditLogModel) -> Dict[str, Any]:
        """Convert an audit model into the canonical hash-verification shape."""
        return {
            "seq": m.seq, 
            "actor_user_id": m.actor_user_id, 
            "client_user_id": m.client_user_id, 
            "action": m.action,
            "entity_type": m.entity_type, 
            "entity_id": m.entity_id, 
            "details": m.details,
            "created_at": m.created_at, 
            "prev_hash": m.prev_hash, 
            "hash": m.hash
        }
        
    @staticmethod
    def _scope(
        session: Session, 
        actor: str, 
        client_id: str, 
        permission: str
    ) -> tuple:
        """Check client membership, role permission, archive state, and assignment."""
        fc = (
            session.query(FirmClientModel).
            filter(FirmClientModel.client_user_id == client_id)
            .one_or_none()
        )
        if fc is None:
            return None, _FORBIDDEN
        
        member = FirmService._membership(session, fc.firm_id, actor)
        if member is None or not can(member.role, permission):
            return None, _FORBIDDEN
        
        if fc.status == "archived" and permission != "view":
            return None, _fail("forbidden", "This client is archived; it can only be viewed.")
        
        if member.role not in ("owner", "admin"):
            allowed = {
                r[0] for r in (
                    session.query(ClientAccessModel.member_user_id)
                    .filter(ClientAccessModel.client_user_id == client_id)
                    .all()
                )
            }
            if allowed and actor not in allowed:
                return None, _FORBIDDEN
            
        firm = session.get(FirmModel, fc.firm_id)
        return {
            "firm_id": fc.firm_id, 
            "role": member.role, 
            "client_name": fc.display_name,
            "archived": fc.status == "archived", 
            "require_four_eyes": bool(firm.require_four_eyes)
        }, None
        

    @staticmethod
    def _snapshot(
        session: Session, 
        tenant: str, 
        kind: str, 
        period_label: str
    ) -> Optional[Dict[str, Any]]:
        """Build the current source-data snapshot used by filing approvals."""
        if kind == "gstr1":
            rows = session.query(GSTR1RecordModel).filter(
                GSTR1RecordModel.user_id == tenant, 
                GSTR1RecordModel.period_label == period_label
            ).order_by(GSTR1RecordModel.id).all()
            if not rows:
                return None
            
            grouped: Dict[str, list] = defaultdict(list)
            for r in rows:
                grouped[r.table_type].append(r.raw or {})
                
            tables = {
                "b2b": grouped.get("b2b", []), 
                "b2c_large": grouped.get("b2c_large", []), 
                "b2c_small": grouped.get("b2c_small", []),
                "cdn_registered": grouped.get("cdnr", []), 
                "cdn_unregistered": grouped.get("cdnur", []),
                "nil_rated": (grouped.get("nil_rated") or [{}])[0],
            }
            return {
                "kind": "gstr1", 
                "totals": GSTR1Builder.compute_totals(tables),
                "reconciliation": (grouped.get("recon") or [{}])[0],
                "exceptions": len(grouped.get("exception", [])), 
                "warnings": len(grouped.get("warning", [])),
                "documents": sum(len(tables[k]) for k in ("b2b", "b2c_large", "cdn_registered", "cdn_unregistered")),
            }
            
        if kind == "gstr3b":
            row = session.query(ItcPeriodModel).filter(
                ItcPeriodModel.user_id == tenant, 
                ItcPeriodModel.period_label == period_label
            ).one_or_none()
            if row is None:
                return None
            return {
                "kind": "gstr3b", 
                "committed_hash": row.snapshot_hash, 
                "summary": row.summary
            }
        return None
    
    
    @staticmethod
    def _approval_dict(row: ApprovalModel, eff: str) -> Dict[str, Any]:
        """Serialize an approval together with its effective status."""
        return {
            "id": row.id, 
            "client_id": row.client_user_id, 
            "kind": row.kind, 
            "period_label": row.period_label,
            "status": eff, 
            "stored_status": row.status, 
            "version": row.version, 
            "prepared_by": row.prepared_by,
            "prepared_at": row.prepared_at.isoformat() if row.prepared_at else None, 
            "reviewed_by": row.reviewed_by,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None, 
            "note": row.note,
            "snapshot_hash": row.snapshot_hash, 
            "snapshot": row.snapshot,
        }
        
    
    @_log_db_errors("creating firm")
    def create_firm(
        self, 
        user_id: str, 
        name: str, 
        require_four_eyes: bool = True
    ) -> Dict[str, Any]:
        """Create a firm and make the caller its owner.

        ``require_four_eyes`` controls whether the preparer must differ from
        the reviewer when a filing is approved. A client workspace cannot own
        a firm, and each user may own at most ``_MAX_FIRMS_PER_USER`` firms.
        """
        name = (name or "").strip()
        if not name or len(name) > 255:
            return _fail("validation", "name is required (at most 255 characters).")
        if not isinstance(require_four_eyes, bool):
            return _fail("validation", "require_four_eyes must be true or false.")

        def _op(session: Session) -> Dict[str, Any]:
            if session.query(FirmClientModel).filter(FirmClientModel.client_user_id == user_id).first():
                return _fail("forbidden", "A client workspace cannot own a firm.")
            
            owned = session.query(FirmModel).filter(FirmModel.owner_user_id == user_id).count()
            if owned >= _MAX_FIRMS_PER_USER:
                return _fail("validation", f"At most {_MAX_FIRMS_PER_USER} firms per user.")
            
            firm = FirmModel(
                name=name, 
                owner_user_id=user_id, 
                require_four_eyes=require_four_eyes
            )
            session.add(firm)
            session.flush()
            session.add(FirmMemberModel(
                    firm_id=firm.id, 
                    user_id=user_id, 
                    role="owner"
                ))
            self._audit(
                session=session, 
                firm_id=firm.id, 
                actor=user_id, 
                action="firm.create", 
                entity_type="firm", 
                entity_id=firm.id, 
                details={"name": name}
            )
            return {
                "ok": True, 
                "firm": {
                    "id": firm.id, 
                    "name": firm.name, 
                    "role": "owner", 
                    "require_four_eyes": firm.require_four_eyes
                }
            }

        return self._run(_op)


    def list_firms(self, user_id: str) -> Dict[str, Any]:
        """List firms the user belongs to, including role and active-client count."""
        def _op(session: Session) -> Dict[str, Any]:
            rows = (
                session.query(FirmMemberModel, FirmModel)
                .join(FirmModel, FirmModel.id == FirmMemberModel.firm_id)
                .filter(FirmMemberModel.user_id == user_id)
                .order_by(FirmModel.name)
                .all()
            )

            firms = []
            for member, firm in rows:
                active_clients = session.query(FirmClientModel).filter(
                    FirmClientModel.firm_id == firm.id,
                    FirmClientModel.status == "active",
                ).count()
                firms.append({
                    "id": firm.id,
                    "name": firm.name,
                    "role": member.role,
                    "require_four_eyes": firm.require_four_eyes,
                    "clients": active_clients,
                })

            return {"ok": True, "firms": firms}

        return self.db_manager.run(_op)


    @_log_db_errors("updating firm")
    def update_firm(
        self,
        user_id: str,
        firm_id: str,
        name: Optional[str] = None,
        require_four_eyes: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Update firm settings; only a role with ``manage_firm`` may do so."""
        if name is not None and (not str(name).strip() or len(str(name)) > 255):
            return _fail("validation", "name must be 1–255 characters.")
        if require_four_eyes is not None and not isinstance(require_four_eyes, bool):
            return _fail("validation", "require_four_eyes must be true or false.")

        def _op(session: Session) -> Dict[str, Any]:
            member = self._membership(session, firm_id, user_id)
            if member is None:
                return _FORBIDDEN
            if not can(member.role, "manage_firm"):
                return _fail("forbidden", "Only the owner can change firm settings.")

            firm = session.get(FirmModel, firm_id)
            changes = {}
            if name is not None:
                firm.name = str(name).strip()
                changes["name"] = firm.name
            if require_four_eyes is not None:
                firm.require_four_eyes = require_four_eyes
                changes["require_four_eyes"] = require_four_eyes

            self._audit(
                session=session,
                firm_id=firm_id,
                actor=user_id,
                action="firm.aupdate",
                entity_type="firm",
                entity_id=firm_id,
                details=changes,
            )
            return {
                "ok": True,
                "firm": {
                    "id": firm.id,
                    "name": firm.name,
                    "require_four_eyes": firm.require_four_eyes,
                },
            }

        return self._run(_op)


    def list_members(self, user_id: str, firm_id: str) -> Dict[str, Any]:
        """List firm members after confirming the caller belongs to the firm."""
        def _op(session: Session) -> Dict[str, Any]:
            if self._membership(session, firm_id, user_id) is None:
                return _FORBIDDEN

            rows = (
                session.query(FirmMemberModel, User)
                .join(User, User.id == FirmMemberModel.user_id)
                .filter(FirmMemberModel.firm_id == firm_id)
                .order_by(FirmMemberModel.created_at)
                .all()
            )
            members = [{
                "user_id": member.user_id,
                "role": member.role,
                "name": user.first_name,
                "email": user.email,
            } for member, user in rows ]
            return {"ok": True, "members": members}

        return self.db_manager.run(_op)


    @_log_db_errors("adding firm member")
    def add_member(
        self,
        user_id: str,
        firm_id: str,
        role: str,
        member_user_id: Optional[str] = None,
        member_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add an existing active user by ID or email using an assignable role."""
        assignable_roles = [candidate for candidate in ROLES if candidate != "owner"]
        if role == "owner":
            return _fail("forbidden", "The owner role cannot be assigned to another member.")
        if role not in assignable_roles:
            return _fail(
                "validation",
                f"role must be one of: {', '.join(assignable_roles)}.",
            )
        if not member_user_id and not member_email:
            return _fail("validation", "member_user_id or member_email is required.")

        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            if not can(actor.role, "manage_members"):
                return _fail("forbidden", "You cannot manage members.")
            if not can_assign(actor.role, role):
                return _fail("forbidden", f"Your role cannot assign the '{role}' role.")

            query = session.query(User)
            if member_user_id:
                member = query.filter(User.id == member_user_id).one_or_none()
            else:
                member = query.filter(
                    func.lower(User.email) == str(member_email).strip().lower()
                ).one_or_none()

            if member is None:
                return _fail("not_found", "No such user. They need to register first.")
            is_client_workspace = session.query(FirmClientModel).filter(
                FirmClientModel.client_user_id == member.id
            ).first()
            if is_client_workspace or member.status == UserStatus.INACTIVE:
                return _fail("validation", "That account cannot be a firm member.")
            if self._membership(session, firm_id, member.id) is not None:
                return _fail("conflict", "That user is already a member.")

            session.add(FirmMemberModel(
                firm_id=firm_id,
                user_id=member.id,
                role=role,
            ))
            self._audit(
                session=session,
                firm_id=firm_id,
                actor=user_id,
                action="member.add",
                entity_type="user",
                entity_id=member.id,
                details={"role": role},
            )
            return {
                "ok": True,
                "member": {
                    "user_id": member.id,
                    "role": role,
                    "name": member.first_name,
                },
            }

        return self._run(_op)


    @_log_db_errors("changing firm member role")
    def change_role(
        self,
        user_id: str,
        firm_id: str,
        member_user_id: str,
        role: str,
    ) -> Dict[str, Any]:
        """Change a member's role when the actor may manage that member and role."""
        if role not in ROLES:
            return _fail("validation", f"role must be one of: {', '.join(ROLES)}.")

        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            target = self._membership(session, firm_id, member_user_id)
            if target is None:
                return _fail("not_found", "Member not found.")
            if (
                not can(actor.role, "manage_members")
                or not can_manage_member(actor.role, target.role)
                or not can_assign(actor.role, role)
            ):
                return _fail("forbidden", "You cannot make that change.")

            previous_role = target.role
            target.role = role
            self._audit(
                session,
                firm_id,
                user_id,
                "member.role",
                entity_type="user",
                entity_id=member_user_id,
                details={"from": previous_role, "to": role},
            )
            return {"ok": True, "member": {"user_id": member_user_id, "role": role}}

        return self._run(_op)


    @_log_db_errors("removing firm member")
    def remove_member(
        self,
        user_id: str,
        firm_id: str,
        member_user_id: str,
    ) -> Dict[str, Any]:
        """Remove a member and their client assignments; the owner is protected."""
        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            target = self._membership(session, firm_id, member_user_id)
            if target is None:
                return _fail("not_found", "Member not found.")
            if member_user_id != user_id and (
                not can(actor.role, "manage_members")
                or not can_manage_member(actor.role, target.role)
            ):
                return _fail("forbidden", "You cannot remove that member.")
            if target.role == "owner":
                return _fail("forbidden", "The owner cannot be removed.")

            session.query(ClientAccessModel).filter(
                ClientAccessModel.firm_id == firm_id,
                ClientAccessModel.member_user_id == member_user_id,
            ).delete(synchronize_session=False)
            session.delete(target)
            self._audit(
                session,
                firm_id,
                user_id,
                "member.remove",
                entity_type="user",
                entity_id=member_user_id,
            )
            return {"ok": True}

        return self._run(_op)


    @_log_db_errors("creating firm client")
    def create_client(
        self,
        user_id: str,
        firm_id: str,
        display_name: str,
        profile: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Create an inactive user workspace and attach it to the firm.

        When a profile is supplied, it is validated and stored as the client's
        default business profile. The workspace is not a login account; firm
        members access it through the client assignment system.
        """
        display_name = (display_name or "").strip()
        if not display_name or len(display_name) > 255:
            return _fail("validation", "display_name is required (at most 255 characters).")

        checked = None
        if profile:
            checked = clean_profile(
                {"legal_name": display_name, **profile},
                partial=False,
            )
            if not checked.ok:
                return _fail("validation", *checked.errors)

        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            if not can(actor.role, "manage_clients"):
                return _fail("forbidden", "You cannot create clients.")

            workspace = User(
                password_hash="!" + secrets.token_urlsafe(32),
                first_name=display_name[:36],
                phone_no="C" + uuid.uuid4().hex[:14],
                status=UserStatus.INACTIVE,
            )
            session.add(workspace)
            session.flush()

            client = FirmClientModel(
                firm_id=firm_id,
                client_user_id=workspace.id,
                display_name=display_name,
                created_by=user_id,
            )
            session.add(client)
            if checked is not None:
                profile_values = {**checked.clean, "is_default": True}
                session.add(BusinessProfileModel(
                    user_id=workspace.id,
                    **profile_values,
                ))

            self._audit(
                session,
                firm_id,
                user_id,
                "client.create",
                entity_type="client",
                entity_id=workspace.id,
                client=workspace.id,
                details={"display_name": display_name},
            )
            return {
                "ok": True,
                "client": {
                    "client_id": workspace.id,
                    "display_name": display_name,
                    "status": "active",
                },
                "warnings": checked.warnings if checked else [],
            }

        return self._run(_op)


    @staticmethod
    def _visible_clients(
        session: Session,
        firm_id: str,
        actor: FirmMemberModel,
    ) -> List[FirmClientModel]:
        """Return clients visible to a member under their assignment rules."""
        clients = session.query(FirmClientModel).filter(
            FirmClientModel.firm_id == firm_id
        ).order_by(FirmClientModel.display_name).all()
        if actor.role in ("owner", "admin"):
            return clients

        restricted: Dict[str, set] = defaultdict(set)
        assignments = session.query(
            ClientAccessModel.client_user_id,
            ClientAccessModel.member_user_id,
        ).filter(ClientAccessModel.firm_id == firm_id).all()
        for client_id, member_id in assignments:
            restricted[client_id].add(member_id)

        return [
            client for client in clients
            if not restricted.get(client.client_user_id)
            or actor.user_id in restricted[client.client_user_id]
        ]


    def list_clients(
        self,
        user_id: str,
        firm_id: str,
        include_archived: bool = False,
    ) -> Dict[str, Any]:
        """List clients visible to a firm member, optionally including archived clients."""
        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN

            assigned: Dict[str, List[str]] = defaultdict(list)
            rows = session.query(
                ClientAccessModel.client_user_id,
                ClientAccessModel.member_user_id,
            ).filter(ClientAccessModel.firm_id == firm_id).all()
            for client_id, member_id in rows:
                assigned[client_id].append(member_id)

            clients = [
                {
                    "client_id": client.client_user_id,
                    "display_name": client.display_name,
                    "status": client.status,
                    "assigned_to": assigned.get(client.client_user_id, []),
                }
                for client in self._visible_clients(session, firm_id, actor)
                if include_archived or client.status == "active"
            ]
            return {"ok": True, "clients": clients}

        return self.db_manager.run(_op)


    @_log_db_errors("updating firm client")
    def update_client(
        self,
        user_id: str,
        firm_id: str,
        client_id: str,
        display_name: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Change a client's display name or active/archived status."""
        if status is not None and status not in ("active", "archived"):
            return _fail("validation", "status must be 'active' or 'archived'.")
        if display_name is not None and (
            not str(display_name).strip() or len(str(display_name)) > 255
        ):
            return _fail("validation", "display_name must be 1–255 characters.")

        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            if not can(actor.role, "manage_clients"):
                return _fail("forbidden", "You cannot change clients.")

            client = session.query(FirmClientModel).filter(
                FirmClientModel.firm_id == firm_id,
                FirmClientModel.client_user_id == client_id,
            ).one_or_none()
            if client is None:
                return _fail("not_found", "Client not found.")

            changes = {}
            if display_name is not None:
                client.display_name = str(display_name).strip()
                changes["display_name"] = client.display_name
            if status is not None:
                client.status = status
                changes["status"] = status

            self._audit(
                session,
                firm_id,
                user_id,
                "client.update",
                entity_type="client",
                entity_id=client_id,
                client=client_id,
                details=changes,
            )
            return {
                "ok": True,
                "client": {
                    "client_id": client_id,
                    "display_name": client.display_name,
                    "status": client.status,
                },
            }

        return self._run(_op)


    @_log_db_errors("assigning firm client")
    def assign_client(
        self,
        user_id: str,
        firm_id: str,
        client_id: str,
        member_user_id: str,
    ) -> Dict[str, Any]:
        """Grant a firm member access to a client workspace."""
        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            if not can(actor.role, "manage_clients"):
                return _fail("forbidden", "You cannot assign clients.")

            client = session.query(FirmClientModel).filter(
                FirmClientModel.firm_id == firm_id,
                FirmClientModel.client_user_id == client_id,
            ).first()
            if client is None:
                return _fail("not_found", "Client not found.")
            if self._membership(session, firm_id, member_user_id) is None:
                return _fail("not_found", "That user is not a member of this firm.")

            access = session.query(ClientAccessModel).filter(
                ClientAccessModel.client_user_id == client_id,
                ClientAccessModel.member_user_id == member_user_id,
            ).first()
            if access:
                return {"ok": True, "already": True}

            session.add(ClientAccessModel(
                firm_id=firm_id,
                client_user_id=client_id,
                member_user_id=member_user_id,
            ))
            self._audit(
                session,
                firm_id,
                user_id,
                "client.assign",
                entity_type="client",
                entity_id=client_id,
                client=client_id,
                details={"member": member_user_id},
            )
            return {"ok": True}

        return self._run(_op)


    @_log_db_errors("unassigning firm client")
    def unassign_client(
        self,
        user_id: str,
        firm_id: str,
        client_id: str,
        member_user_id: str,
    ) -> Dict[str, Any]:
        """Revoke a member's client assignment."""
        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN
            if not can(actor.role, "manage_clients"):
                return _fail("forbidden", "You cannot assign clients.")

            removed = session.query(ClientAccessModel).filter(
                ClientAccessModel.firm_id == firm_id,
                ClientAccessModel.client_user_id == client_id,
                ClientAccessModel.member_user_id == member_user_id,
            ).delete(synchronize_session=False)
            if not removed:
                return _fail("not_found", "That assignment does not exist.")

            self._audit(
                session,
                firm_id,
                user_id,
                "client.unassign",
                entity_type="client",
                entity_id=client_id,
                client=client_id,
                details={"member": member_user_id},
            )
            return {"ok": True}

        return self._run(_op)


    def resolve_scope(
        self,
        actor_user_id: str,
        client_id: Optional[str],
        permission: str = "view",
    ) -> Dict[str, Any]:
        """Resolve an actor/client pair to a tenant after checking permission.

        A missing client ID or the actor's own ID resolves to the actor's
        personal workspace. Firm clients return the tenant ID, firm ID, role,
        client name, archive state, and four-eyes setting.
        """
        if not client_id or client_id == actor_user_id:
            return {
                "ok": True,
                "tenant_user_id": actor_user_id,
                "firm_id": None,
                "role": "self",
            }
        allowed_permissions = (
            "view", "prepare", "approve", "manage_clients", "manage_members", "manage_firm",
        )
        if permission not in allowed_permissions:
            return _fail("validation", "Unknown permission.")

        def _op(session: Session) -> Dict[str, Any]:
            info, error = self._scope(session, actor_user_id, client_id, permission)
            if error:
                return error
            return {"ok": True, "tenant_user_id": client_id, **info}

        return self.db_manager.run(_op)


    @_log_db_errors("recording firm scope audit")
    def record_scope_audit(
        self,
        actor_user_id: str,
        client_id: str,
        action: str,
        details: Optional[dict] = None,
    ) -> Dict[str, Any]:
        """Append an audit entry for an authorized client-scoped operation."""
        def _op(session: Session) -> Dict[str, Any]:
            client = session.query(FirmClientModel).filter(
                FirmClientModel.client_user_id == client_id
            ).one_or_none()
            if client is None or self._membership(session, client.firm_id, actor_user_id) is None:
                return _FORBIDDEN

            self._audit(
                session,
                client.firm_id,
                actor_user_id,
                str(action)[:64],
                entity_type="client",
                entity_id=client_id,
                client=client_id,
                details=details,
            )
            return {"ok": True}

        return self._run(_op)


    @_log_db_errors("submitting accounting period for review")
    def submit_for_review(
        self,
        actor_user_id: str,
        client_id: str,
        kind: str,
        period_label: str,
        note: str = "",
    ) -> Dict[str, Any]:
        """Submit the current GSTR-1 or committed GSTR-3B snapshot for review.

        The snapshot and its hash are saved on the approval record. Subsequent
        source-data changes make the approval stale and require resubmission.
        """
        if kind not in APPROVAL_KINDS:
            return _fail("validation", f"kind must be one of: {', '.join(APPROVAL_KINDS)}.")
        if not (period_label or "").strip():
            return _fail("validation", "period_label is required.")

        def _op(session: Session) -> Dict[str, Any]:
            info, error = self._scope(session, actor_user_id, client_id, "prepare")
            if error:
                return error

            snapshot = self._snapshot(session, client_id, kind, period_label)
            if snapshot is None:
                if kind == "gstr1":
                    return _fail(
                        "validation",
                        "Nothing to submit: generate GSTR-1 for this period first.",
                    )
                return _fail(
                    "validation",
                    "Nothing to submit: commit the GSTR-3B period first.",
                )

            digest = snapshot_hash(snapshot)
            approval = session.query(ApprovalModel).filter(
                ApprovalModel.client_user_id == client_id,
                ApprovalModel.kind == kind,
                ApprovalModel.period_label == period_label,
            ).one_or_none()
            if approval is None:
                approval = ApprovalModel(
                    firm_id=info["firm_id"],
                    client_user_id=client_id,
                    kind=kind,
                    period_label=period_label,
                    status="draft",
                    version=0,
                )
                session.add(approval)

            status = effective_status(approval.status, approval.snapshot_hash, digest)
            if status == "approved":
                return _fail(
                    "conflict",
                    "This period is already approved. Reopen it before submitting changes.",
                )
            base_status = "draft" if status == "stale" else approval.status
            if next_status(base_status, "submit") is None:
                return _fail("conflict", f"A '{approval.status}' return cannot be submitted.")

            approval.status = "submitted"
            approval.version += 1
            approval.prepared_by = actor_user_id
            approval.prepared_at = _now()
            approval.reviewed_by = None
            approval.reviewed_at = None
            approval.note = (note or "")[:500] or None
            approval.snapshot = _jsonable(snapshot)
            approval.snapshot_hash = digest
            session.flush()

            self._audit(
                session,
                info["firm_id"],
                actor_user_id,
                f"approval.submit.{kind}",
                entity_type="approval",
                entity_id=approval.id,
                client=client_id,
                details={
                    "period": period_label,
                    "version": approval.version,
                    "hash": digest[:16],
                },
            )
            return {
                "ok": True,
                "approval": self._approval_dict(approval, "submitted"),
            }

        return self._run(_op)


    @_log_db_errors("reviewing accounting period")
    def review(
        self,
        actor_user_id: str,
        client_id: str,
        kind: str,
        period_label: str,
        decision: str,
        note: str = "",
    ) -> Dict[str, Any]:
        """Approve or reject a submitted filing after permission and freshness checks."""
        if decision not in ("approve", "reject"):
            return _fail("validation", "decision must be 'approve' or 'reject'.")
        if decision == "reject" and not (note or "").strip():
            return _fail("validation", "A rejection needs a note explaining why.")

        def _op(session: Session) -> Dict[str, Any]:
            info, error = self._scope(session, actor_user_id, client_id, "approve")
            if error:
                return error

            approval = session.query(ApprovalModel).filter(
                ApprovalModel.client_user_id == client_id,
                ApprovalModel.kind == kind,
                ApprovalModel.period_label == period_label,
            ).one_or_none()
            if approval is None or approval.status != "submitted":
                return _fail("conflict", "There is nothing awaiting review for that period.")

            snapshot = self._snapshot(session, client_id, kind, period_label)
            if snapshot is None or effective_status(
                approval.status,
                approval.snapshot_hash,
                snapshot_hash(snapshot),
            ) == "stale":
                return _fail(
                    "conflict",
                    "The data changed after it was submitted. The preparer must submit it again.",
                )

            problem = four_eyes_error(
                info["require_four_eyes"],
                approval.prepared_by,
                actor_user_id,
            )
            if problem:
                return _fail("forbidden", problem)
            if (
                decision == "approve"
                and kind == "gstr1"
                and (snapshot.get("reconciliation") or {}).get("balanced") is False
            ):
                return _fail(
                    "validation",
                    "GSTR-1 does not reconcile to the invoices; it cannot be approved.",
                )

            approval.status = next_status("submitted", decision)
            approval.reviewed_by = actor_user_id
            approval.reviewed_at = _now()
            approval.note = (note or "")[:500] or approval.note
            session.flush()

            self._audit(
                session,
                info["firm_id"],
                actor_user_id,
                f"approval.{decision}.{kind}",
                entity_type="approval",
                entity_id=approval.id,
                client=client_id,
                details={
                    "period": period_label,
                    "version": approval.version,
                    "note": (note or "")[:200],
                },
            )
            return {
                "ok": True,
                "approval": self._approval_dict(approval, approval.status),
            }

        return self._run(_op)


    @_log_db_errors("reopening accounting period")
    def reopen(
        self,
        actor_user_id: str,
        client_id: str,
        kind: str,
        period_label: str,
        note: str = "",
    ) -> Dict[str, Any]:
        """Return an approved, rejected, or submitted filing to draft with a reason."""
        if not (note or "").strip():
            return _fail("validation", "Reopening a period needs a note explaining why.")

        def _op(session: Session) -> Dict[str, Any]:
            info, error = self._scope(session, actor_user_id, client_id, "approve")
            if error:
                return error

            approval = session.query(ApprovalModel).filter(
                ApprovalModel.client_user_id == client_id,
                ApprovalModel.kind == kind,
                ApprovalModel.period_label == period_label,
            ).one_or_none()
            if approval is None or next_status(approval.status, "reopen") is None:
                return _fail("conflict", "There is nothing to reopen for that period.")

            approval.status = "draft"
            approval.reviewed_by = None
            approval.reviewed_at = None
            approval.note = note[:500]
            session.flush()
            self._audit(
                session,
                info["firm_id"],
                actor_user_id,
                f"approval.reopen.{kind}",
                entity_type="approval",
                entity_id=approval.id,
                client=client_id,
                details={"period": period_label, "note": note[:200]},
            )
            return {"ok": True, "approval": self._approval_dict(approval, "draft")}

        return self._run(_op)


    def get_approval(
        self,
        actor_user_id: str,
        client_id: str,
        kind: str,
        period_label: str,
    ) -> Dict[str, Any]:
        """Get one filing's effective approval state, including stale detection."""
        def _op(session: Session) -> Dict[str, Any]:
            _, error = self._scope(session, actor_user_id, client_id, "view")
            if error:
                return error

            approval = session.query(ApprovalModel).filter(
                ApprovalModel.client_user_id == client_id,
                ApprovalModel.kind == kind,
                ApprovalModel.period_label == period_label,
            ).one_or_none()
            if approval is None:
                return {
                    "ok": True,
                    "approval": {
                        "client_id": client_id,
                        "kind": kind,
                        "period_label": period_label,
                        "status": "draft",
                        "stored_status": None,
                    },
                }

            snapshot = self._snapshot(session, client_id, kind, period_label)
            current_hash = snapshot_hash(snapshot) if snapshot else None
            status = effective_status(approval.status, approval.snapshot_hash, current_hash)
            return {
                "ok": True,
                "approval": self._approval_dict(approval, status),
            }

        return self.db_manager.run(_op)


    def list_approvals(
        self,
        actor_user_id: str,
        client_id: str,
    ) -> Dict[str, Any]:
        """List a client's approvals with status recalculated against current data."""
        def _op(session: Session) -> Dict[str, Any]:
            _, error = self._scope(session, actor_user_id, client_id, "view")
            if error:
                return error

            approvals = session.query(ApprovalModel).filter(
                ApprovalModel.client_user_id == client_id
            ).order_by(
                ApprovalModel.period_label,
                ApprovalModel.kind,
            ).all()
            result = []
            for approval in approvals:
                snapshot = self._snapshot(
                    session,
                    client_id,
                    approval.kind,
                    approval.period_label,
                )
                current_hash = snapshot_hash(snapshot) if snapshot else None
                status = effective_status(
                    approval.status,
                    approval.snapshot_hash,
                    current_hash,
                )
                result.append(self._approval_dict(approval, status))

            return {"ok": True, "approvals": result}

        return self.db_manager.run(_op)


    def check_period_open(
        self,
        client_id: str,
        kind: str,
        period_label: str,
    ) -> Dict[str, Any]:
        """Return whether an approved period is locked against further changes."""
        def _op(session: Session) -> Dict[str, Any]:
            approval = session.query(ApprovalModel).filter(
                ApprovalModel.client_user_id == client_id,
                ApprovalModel.kind == kind,
                ApprovalModel.period_label == period_label,
            ).one_or_none()
            if approval is None:
                return {"ok": True, "locked": False, "status": "draft"}

            snapshot = self._snapshot(session, client_id, kind, period_label)
            current_hash = snapshot_hash(snapshot) if snapshot else None
            status = effective_status(approval.status, approval.snapshot_hash, current_hash)
            return {"ok": True, "locked": status == "approved", "status": status}

        return self.db_manager.run(_op)


    def list_audit(
        self,
        user_id: str,
        firm_id: str,
        client_id: Optional[str] = None,
        action: Optional[str] = None,
        limit: int = 200,
        before_seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Return a paged, newest-first audit history for firm administrators."""
        def _op(session: Session) -> Dict[str, Any]:
            member = self._membership(session, firm_id, user_id)
            if member is None:
                return _FORBIDDEN
            if not can(member.role, "manage_clients"):
                return _fail("forbidden", "Only owners and admins can read the audit log.")

            query = session.query(AuditLogModel).filter(
                AuditLogModel.firm_id == firm_id
            )
            if client_id:
                query = query.filter(AuditLogModel.client_user_id == client_id)
            if action:
                query = query.filter(AuditLogModel.action.like(f"{action}%"))
            if before_seq:
                query = query.filter(AuditLogModel.seq < int(before_seq))

            rows = query.order_by(AuditLogModel.seq.desc()).limit(
                max(1, min(int(limit), 1000))
            ).all()
            entries = []
            for row in rows:
                entry = self._audit_dict(row)
                entry["created_at"] = row.created_at.isoformat()
                entries.append(entry)
            return {"ok": True, "entries": entries}

        return self.db_manager.run(_op)


    def verify_audit(
        self,
        user_id: str,
        firm_id: str,
    ) -> Dict[str, Any]:
        """Verify the firm's audit hash chain and report its current head."""
        def _op(session: Session) -> Dict[str, Any]:
            member = self._membership(session, firm_id, user_id)
            if member is None:
                return _FORBIDDEN
            if not can(member.role, "manage_clients"):
                return _fail("forbidden", "Only owners and admins can verify the audit log.")

            rows = [
                self._audit_dict(row)
                for row in session.query(AuditLogModel).filter(
                    AuditLogModel.firm_id == firm_id
                ).order_by(AuditLogModel.seq).all()
            ]
            verification = verify_chain(rows)
            return {
                "ok": True,
                "verification": verification,
                "head_seq": rows[-1]["seq"] if rows else 0,
                "head_hash": rows[-1]["hash"] if rows else GENESIS,
            }

        return self.db_manager.run(_op)


    def portfolio_dashboard(
        self,
        user_id: str,
        firm_id: str,
        period_label: str,
        period_start: Any,
        period_end: Any,
        as_on: Any = None,
    ) -> Dict[str, Any]:
        """Summarize filing readiness, tax exposure, and deadlines by client.

        The requested date range scopes bill counts. Filing status, approvals,
        ITC exposure, pending TDS deposits, and statutory due dates are combined
        into each client's readiness assessment.
        """
        try:
            start = _to_date(period_start)
            end = _to_date(period_end)
            today = _to_date(as_on) or date.today()
            if start is None or end is None:
                raise ValueError("missing period date")
        except (TypeError, ValueError):
            return _fail(
                "validation",
                "period_start, period_end and as_on must be ISO dates (YYYY-MM-DD).",
            )
        if end < start or not (period_label or "").strip():
            return _fail("validation", "A period label and a valid date range are required.")

        def _op(session: Session) -> Dict[str, Any]:
            actor = self._membership(session, firm_id, user_id)
            if actor is None:
                return _FORBIDDEN

            clients = [
                client for client in self._visible_clients(session, firm_id, actor)
                if client.status == "active"
            ]
            client_ids = [client.client_user_id for client in clients]
            if not client_ids:
                return {
                    "ok": True,
                    "period_label": period_label,
                    "clients": [],
                    "totals": {"clients": 0, "ready": 0, "exposure": 0.0},
                }

            bill_counts: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
            bill_rows = session.query(
                BillModel.user_id,
                BillModel.status,
                func.count(),
            ).filter(
                BillModel.user_id.in_(client_ids),
                BillModel.bill_date >= start,
                BillModel.bill_date <= end,
            ).group_by(
                BillModel.user_id,
                BillModel.status,
            ).all()
            for tenant_id, status, count in bill_rows:
                bill_counts[tenant_id][status] = count

            generated_gstr1 = {
                row[0] for row in session.query(GSTR1RecordModel.user_id).filter(
                    GSTR1RecordModel.user_id.in_(client_ids),
                    GSTR1RecordModel.period_label == period_label,
                ).distinct().all()
            }

            gstr1_reconciliation: Dict[str, dict] = {}
            gstr1_exposures: Dict[str, List[float]] = defaultdict(list)
            tax_rows = session.query(
                GSTR1RecordModel.user_id,
                GSTR1RecordModel.table_type,
                GSTR1RecordModel.raw,
                GSTR1RecordModel.taxable_value,
            ).filter(
                GSTR1RecordModel.user_id.in_(client_ids),
                GSTR1RecordModel.period_label == period_label,
                GSTR1RecordModel.table_type.in_(("recon", "exception")),
            ).all()
            for tenant_id, table_type, raw, taxable_value in tax_rows:
                if table_type == "recon":
                    gstr1_reconciliation[tenant_id] = raw or {}
                else:
                    gstr1_exposures[tenant_id].append(abs(float(taxable_value or 0)))

            committed_periods = {
                period.user_id: period
                for period in session.query(ItcPeriodModel).filter(
                    ItcPeriodModel.user_id.in_(client_ids),
                    ItcPeriodModel.period_label == period_label,
                ).all()
            }

            pending_tds = {
                tenant_id: (count, float(total or 0))
                for tenant_id, count, total in session.query(
                    TDSEntryModel.user_id,
                    func.count(),
                    func.sum(TDSEntryModel.tds_amount),
                ).filter(
                    TDSEntryModel.user_id.in_(client_ids),
                    TDSEntryModel.deposit_date.is_(None),
                    TDSEntryModel.date <= end,
                ).group_by(TDSEntryModel.user_id).all()
            }

            profiles = {
                profile.user_id: profile
                for profile in session.query(BusinessProfileModel).filter(
                    BusinessProfileModel.user_id.in_(client_ids),
                    BusinessProfileModel.is_default.is_(True),
                ).all()
            }
            approvals = {
                (approval.client_user_id, approval.kind): approval
                for approval in session.query(ApprovalModel).filter(
                    ApprovalModel.client_user_id.in_(client_ids),
                    ApprovalModel.period_label == period_label,
                ).all()
            }

            results = []
            ready_count = 0
            total_exposure = 0.0
            for client in clients:
                tenant_id = client.client_user_id
                profile = profiles.get(tenant_id)
                gstr1_exposure = sum(gstr1_exposures.get(tenant_id, []))
                committed = committed_periods.get(tenant_id)
                summary = (committed.summary or {}) if committed else {}
                summary = summary.get("summary") or {}
                tds_count, tds_amount = pending_tds.get(tenant_id, (0, 0.0))

                metrics: Dict[str, Any] = {
                    "bills_failed": bill_counts[tenant_id].get("failed", 0),
                    "bills_pending": bill_counts[tenant_id].get("pending", 0),
                    "gstr1_generated": tenant_id in generated_gstr1,
                    "gstr1_balanced": gstr1_reconciliation.get(tenant_id, {}).get("balanced"),
                    "gstr1_exceptions": len(gstr1_exposures.get(tenant_id, [])),
                    "gstr1_exposure": gstr1_exposure,
                    "gstr3b_committed": committed is not None,
                    "itc_at_risk": float(summary.get("itc_at_risk_not_in_2b") or 0),
                    "tds_pending_count": tds_count,
                    "tds_pending_amount": tds_amount,
                    "due": statutory_due_dates(
                        end,
                        profile.filing_frequency if profile else "monthly",
                        profile.state_code if profile else None,
                    ),
                }
                for kind in ("gstr1", "gstr3b"):
                    approval = approvals.get((tenant_id, kind))
                    if approval is None:
                        metrics[f"approval_{kind}"] = None
                        continue

                    snapshot = self._snapshot(session, tenant_id, kind, period_label)
                    current_hash = snapshot_hash(snapshot) if snapshot else None
                    metrics[f"approval_{kind}"] = effective_status(
                        approval.status,
                        approval.snapshot_hash,
                        current_hash,
                    )

                assessment = assess_client(metrics, today)
                ready_count += assessment["ready"]
                total_exposure += assessment["exposure"]
                results.append({
                    "client_id": tenant_id,
                    "display_name": client.display_name,
                    "gstin": profile.gstin if profile else None,
                    "filing_frequency": profile.filing_frequency if profile else None,
                    "ready": assessment["ready"],
                    "exposure": assessment["exposure"],
                    "blockers": assessment["blockers"],
                    "warnings": assessment["warnings"],
                    "due": assessment["due"],
                    "days_to_due": assessment["days_to_due"],
                    "approvals": {
                        "gstr1": metrics["approval_gstr1"],
                        "gstr3b": metrics["approval_gstr3b"],
                    },
                    "bills": dict(bill_counts[tenant_id]),
                })

            results.sort(key=lambda row: (
                -row["exposure"],
                row["ready"],
                row["display_name"].lower(),
            ))
            return {
                "ok": True,
                "period_label": period_label,
                "as_on": today.isoformat(),
                "clients": results,
                "totals": {
                    "clients": len(results),
                    "ready": ready_count,
                    "exposure": round(total_exposure, 2),
                },
                "note": "Due dates are the standard ones; notified extensions are not tracked.",
            }

        return self.db_manager.run(_op)
    
