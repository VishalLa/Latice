from __future__ import annotations

import re
from typing import Callable, Iterable, Optional

from sqlalchemy.orm import Session

from ..utils.helper import _INDIAN_PREFIX_RE

_VPA_RE = re.compile(r"@[a-z0-9.\-]+", re.I)
_TOKEN_RE = re.compile(r"[^a-z0-9]+")
_IGNORED_TOKENS = {
    "upi", "imps", "neft", "rtgs", "ach", "ecs", "nach", "pos", "atm",
    "debit", "credit", "payment", "transfer", "txn", "transaction", "ref",
    "reference", "bank", "account", "a", "ac", "no", "number",
}


def _raw_tokens(value: str) -> list[str]:
    text = _VPA_RE.sub(" ", str(value or "").lower())
    text = _INDIAN_PREFIX_RE.sub(" ", text)
    return [token for token in _TOKEN_RE.split(text) if token]


def _remove_name_phrases(tokens: list[str], business_names: Iterable[str]) -> list[str]:
    result = list(tokens)
    phrases = sorted(
        {
            tuple(_raw_tokens(name))
            for name in business_names
            if _raw_tokens(name)
        },
        key=len,
        reverse=True,
    )
    for phrase in phrases:
        start = 0
        while start <= len(result) - len(phrase):
            if tuple(result[start : start + len(phrase)]) == phrase:
                del result[start : start + len(phrase)]
            else:
                start += 1
    return result


def narration_signature(
    narration: str,
    business_names: Iterable[str] = (),
) -> str:
    """Build a stable signature without the user's own profile names."""
    tokens = _remove_name_phrases(_raw_tokens(narration), business_names)
    tokens = [
        token for token in tokens
        if len(token) >= 2
        and not any(character.isdigit() for character in token)
        and token not in _IGNORED_TOKENS
    ]
    return " ".join(tokens)[:512]


def _canonical_direction(direction: str) -> Optional[str]:
    value = str(direction or "").strip().lower()
    if value in {"out", "debit", "money out"}:
        return "out"
    if value in {"in", "credit", "money in"}:
        return "in"
    return None


class JournalAccountMemory:
    """Exact, user-scoped narration-to-account memory for reviewed drafts."""

    def __init__(self, session_factory: Callable[[], Session], user_id: str) -> None:
        if not user_id:
            raise ValueError("user_id is required for journal account memory")
        self._session_factory = session_factory
        self.user_id = str(user_id)
        self.business_names = self._load_business_names()

    def _models(self):
        from database import BusinessProfileModel, JournalAccountMemoryModel

        return BusinessProfileModel, JournalAccountMemoryModel

    def _load_business_names(self) -> list[str]:
        BusinessProfileModel, _ = self._models()
        session = self._session_factory()
        try:
            profiles = session.query(BusinessProfileModel).filter(
                BusinessProfileModel.user_id == self.user_id
            ).all()
            return [
                name
                for profile in profiles
                for name in (profile.legal_name, profile.trade_name)
                if name
            ]
        finally:
            session.close()

    def lookup(self, narration: str, direction: str) -> Optional[str]:
        canonical = _canonical_direction(direction)
        signature = narration_signature(narration, self.business_names)
        if not canonical or not signature:
            return None

        _, model_cls = self._models()
        session = self._session_factory()
        try:
            row = session.query(model_cls).filter(
                model_cls.user_id == self.user_id,
                model_cls.direction == canonical,
                model_cls.narration_signature == signature,
            ).first()
            return row.counter_account if row else None
        finally:
            session.close()

    @staticmethod
    def remember_in_session(
        session: Session,
        user_id: str,
        narration: str,
        direction: str,
        counter_account: str,
    ) -> bool:
        """Upsert an approved choice in the caller's posting transaction."""
        canonical = _canonical_direction(direction)
        narration = str(narration or "").strip()
        counter_account = str(counter_account or "").strip()
        if not user_id or not canonical or not narration or not counter_account:
            return False

        from database import BusinessProfileModel, JournalAccountMemoryModel

        profiles = session.query(BusinessProfileModel).filter(
            BusinessProfileModel.user_id == str(user_id)
        ).all()
        business_names = [
            name
            for profile in profiles
            for name in (profile.legal_name, profile.trade_name)
            if name
        ]
        signature = narration_signature(narration, business_names)
        if not signature:
            return False

        row = session.query(JournalAccountMemoryModel).filter(
            JournalAccountMemoryModel.user_id == str(user_id),
            JournalAccountMemoryModel.direction == canonical,
            JournalAccountMemoryModel.narration_signature == signature,
        ).first()
        if row is None:
            session.add(JournalAccountMemoryModel(
                user_id=str(user_id),
                narration=narration,
                narration_signature=signature,
                direction=canonical,
                counter_account=counter_account,
            ))
        else:
            row.narration = narration
            row.counter_account = counter_account
        return True
