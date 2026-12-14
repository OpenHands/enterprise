"""Turn on turn capture only in sandboxes of users who accepted the current terms."""

import logging
import os
from uuid import UUID

from sqlalchemy import select

_logger = logging.getLogger(__name__)


async def turn_capture_env(user_id: str | None) -> dict[str, str]:
    broker_url = os.getenv('TURN_CAPTURE_BROKER_URL', '').strip()
    if not broker_url or not user_id:
        return {}
    try:
        accepted = await _accepted_current_terms(UUID(user_id))
    except Exception:
        _logger.exception('turn_capture_terms_lookup_failed')
        return {}
    if not accepted:
        return {}
    return {'TURN_CAPTURE_ENABLED': '1', 'TURN_CAPTURE_BROKER_URL': broker_url}


async def _accepted_current_terms(user_id: UUID) -> bool:
    from server.auth.terms_of_service import (
        current_terms_in_force,
        has_accepted_current_tos,
    )
    from storage.database import a_session_maker
    from storage.user import User

    if current_terms_in_force() is None:
        return False
    async with a_session_maker() as session:
        accepted_tos = await session.scalar(
            select(User.accepted_tos).where(User.id == user_id)
        )
    return has_accepted_current_tos(accepted_tos)
