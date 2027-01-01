from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional, Protocol

from sqlalchemy.orm import Session


class MemoryBackend(Protocol):
    def load(self) -> Dict[str, dict]: ...
    def save(
        self, data: Dict[str, dict], *, delete_keys: Optional[set[str]] = None
    ) -> None: ...


class JSONFileBackend:
    def __init__(self, path: str) -> None:
        self.path = Path(path)

    def load(self) -> Dict[str, dict]:
        if not self.path.exists():
            return {}
        with open(self.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Memory file must contain a JSON object: {self.path}")
        return data

    def save(
        self, data: Dict[str, dict], *, delete_keys: Optional[set[str]] = None
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    

class InMemoryBackend:

    def __init__(self) -> None:
        self._data: Dict[str, dict] = {}

    def load(self) -> Dict[str, dict]:
        return dict(self._data)

    def save(
        self, data: Dict[str, dict], *, delete_keys: Optional[set[str]] = None
    ) -> None:
        self._data = dict(data)


class SQLAlchemyBackend:

    def __init__(
        self, 
        session_factory: Callable[[], Session],
        user_id: str,
        model_cls=None,
        *,
        business_profile_id: Optional[str] = None,
    ) -> None:
        if not user_id:
            raise ValueError("user_id is required for SQLAlchemy pattern storage")
        self._session_factory = session_factory
        self._user_id = user_id
        self._business_profile_id = business_profile_id
        self._model_cls = model_cls

    def _get_model_cls(self):
        if self._model_cls is not None:
            return self._model_cls
        from database import MatchPatternModel
        self._model_cls = MatchPatternModel
        return self._model_cls

    def load(self) -> Dict[str, dict]:
        model_cls = self._get_model_cls()
        session = self._session_factory()
        try:
            rows = session.query(model_cls).filter(
                model_cls.user_id == self._user_id,
                model_cls.business_profile_id == self._business_profile_id,
            ).all()
            return {row.pattern_key: row.to_dict() for row in rows}
        finally:
            session.close()

    def save(
        self, data: Dict[str, dict], *, delete_keys: Optional[set[str]] = None
    ) -> None:
        model_cls = self._get_model_cls()
        session = self._session_factory()

        try:
            existing = {
                row.pattern_key: row
                for row in session.query(model_cls).filter(
                    model_cls.user_id == self._user_id,
                    model_cls.business_profile_id == self._business_profile_id,
                ).all()
            }

            for key in (delete_keys or set()) - data.keys():
                row = existing.pop(key, None)
                if row is not None:
                    session.delete(row)

            for key, d in data.items():
                last_matched_at = d.get("last_matched_at")
                if isinstance(last_matched_at, str):
                    last_matched_at = datetime.fromisoformat(last_matched_at)
                row = existing.get(key)
                if row is not None:
                    row.ledger_signature = d.get("ledger_signature", "")
                    row.bank_signature   = d.get("bank_signature", "")
                    row.match_phase      = d.get("match_phase", "fuzzy")
                    row.adjustment_type  = d.get("adjustment_type")
                    row.times_seen       = int(d.get("times_seen", 1))
                    row.confirmed_count  = int(d.get("confirmed_count", 0))
                    row.rejected_count   = int(d.get("rejected_count", 0))
                    row.last_matched_at  = last_matched_at
                    row.upi_ids          = list(d.get("upi_ids", []))
                    row.transaction_ids  = list(d.get("transaction_ids", []))
                else:
                    session.add(model_cls(
                        user_id=self._user_id,
                        business_profile_id=self._business_profile_id,
                        pattern_key=key,
                        ledger_signature=d.get("ledger_signature", ""),
                        bank_signature=d.get("bank_signature", ""),
                        match_phase=d.get("match_phase", "fuzzy"),
                        adjustment_type=d.get("adjustment_type"),
                        times_seen=int(d.get("times_seen", 1)),
                        confirmed_count=int(d.get("confirmed_count", 0)),
                        rejected_count=int(d.get("rejected_count", 0)),
                        last_matched_at=last_matched_at,
                        upi_ids=list(d.get("upi_ids", [])),
                        transaction_ids=list(d.get("transaction_ids", [])),
                    ))


            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
