import os
from datetime import datetime, timezone

TERMS_OF_SERVICE = 'terms_of_service'
FREE_CREDITS_PROMOTION_TERMS = 'free_credits_promotion_terms'
PRIVACY_POLICY = 'privacy_policy'

CLOUD_LEGAL_DOCUMENT_VERSIONS: dict[str, str] = {
    TERMS_OF_SERVICE: '2026-12-10',
    FREE_CREDITS_PROMOTION_TERMS: '2026-12-10',
    PRIVACY_POLICY: '2026-12-10',
}


def to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _get_tos_effective_at() -> datetime | None:
    raw = os.getenv('TOS_EFFECTIVE_AT', '').strip()
    return to_naive_utc(datetime.fromisoformat(raw)) if raw else None


TOS_EFFECTIVE_AT: datetime | None = _get_tos_effective_at()


def current_terms_in_force() -> datetime | None:
    effective_at = TOS_EFFECTIVE_AT
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if effective_at is None or now < effective_at:
        return None
    return effective_at


def has_accepted_current_tos(accepted_tos: datetime | None) -> bool:
    if accepted_tos is None:
        return False
    effective_at = current_terms_in_force()
    return effective_at is None or to_naive_utc(accepted_tos) >= effective_at


def session_predates_current_tos(issued_at: object) -> bool:
    effective_at = current_terms_in_force()
    if effective_at is None:
        return False
    if not isinstance(issued_at, (int, float)):
        return True
    return issued_at < effective_at.replace(tzinfo=timezone.utc).timestamp()
