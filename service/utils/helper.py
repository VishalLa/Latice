from __future__ import annotations

from functools import wraps
import logging
from typing import List, Dict, Any, Optional
from datetime import date, datetime

from sqlalchemy.exc import SQLAlchemyError


logger = logging.getLogger(__name__)


def _log_db_errors(action: str):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except SQLAlchemyError:
                logger.exception("Database error while %s", action)
                raise

        return wrapper
    return decorator


def _safe_float(v: Any) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _coerce_date(value: Any) -> Optional[date]:
    if value is None or isinstance(value, date):
        return value
    
    if isinstance(value, datetime):
        return value.date()
    
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None

    return None


def _coerce_row_dates(
    data: Dict[str, Any], 
    date_fields: List[str]
) -> Dict[str, Any]:
    out = dict(data)
    for f in date_fields:
        if f in out:
            out[f] = _coerce_date(out[f])
    return out


def fy_label_for_date(d: date) -> str:
    year = d.year if d.month >= 4 else d.year - 1
    return f"{year}-{str(year+1)[-2:]}"


def _fail(code: str, *errors: str) -> Dict[str, Any]:
    return {
        "ok": False, 
        "code": code, 
        "errors": list(errors), 
        "error": "; ".join(errors)
    }

def _to_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
    
def _now() -> datetime:
    return datetime.utcnow().replace(microsecond=0)

def _jsonable(value: Any) -> Any:
    import json
    return json.loads(json.dumps(value, default=str))
