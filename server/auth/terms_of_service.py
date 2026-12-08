import os
from datetime import datetime, timezone


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _get_tos_effective_at() -> datetime | None:
    raw = os.getenv('TOS_EFFECTIVE_AT', '').strip()
    return _to_naive_utc(datetime.fromisoformat(raw)) if raw else None


TOS_EFFECTIVE_AT: datetime | None = _get_tos_effective_at()


def _current_terms_in_force() -> datetime | None:
    effective_at = TOS_EFFECTIVE_AT
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if effective_at is None or now < effective_at:
        return None
    return effective_at


def has_accepted_current_tos(accepted_tos: datetime | None) -> bool:
    if accepted_tos is None:
        return False
    effective_at = _current_terms_in_force()
    return effective_at is None or _to_naive_utc(accepted_tos) >= effective_at


def session_predates_current_tos(issued_at: object) -> bool:
    effective_at = _current_terms_in_force()
    if effective_at is None:
        return False
    if not isinstance(issued_at, (int, float)):
        return True
    return issued_at < effective_at.replace(tzinfo=timezone.utc).timestamp()
