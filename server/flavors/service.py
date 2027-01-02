"""Who may use which flavor.

Flavors are off unless a Super Admin turns a flavor's flag on AND invites the
user or the organization with an INCLUDE rule on that flag (the existing
``/api/admin/feature-flags/<key>/rules`` endpoints). They exist only on the
cloud deployment. Every lookup that fails answers "not available".
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException, status

from server.constants import DEPLOYMENT_MODE
from server.flavors.registry import FLAVORS, Flavor

# The module, not its ``feature_flag_service`` object: the service is looked up
# on each call, so whichever one was current at import time is not kept.
from server.services import feature_flag_service as flags

logger = logging.getLogger(__name__)


async def enabled_flavors(
    user_id: str | None, org_id: str | None, email: str | None
) -> list[Flavor]:
    """The flavors this caller may open, in registry order."""
    return [
        flavor
        for flavor in FLAVORS.values()
        if await _is_available(flavor, user_id, org_id, email)
    ]


async def require_conversation_flavor(flavor_id: str, user_context: Any) -> None:
    """Refuse a conversation start that names a flavor its user may not use."""
    flavor = await require_flavor_available(flavor_id, user_context)
    if not flavor.direct_start:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='A conversation in this flavor cannot be started this way.',
        )


async def require_flavor_available(flavor_id: str, user_context: Any) -> Flavor:
    """The flavor, when it owns conversations and this user may use it."""
    flavor = FLAVORS.get(flavor_id)
    if flavor is None or not flavor.owns_conversations:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown flavor '{flavor_id}'.",
        )

    get_effective_org_id = getattr(user_context, 'get_effective_org_id', None)
    org_id = await get_effective_org_id() if get_effective_org_id else None
    if not await _is_available(
        flavor,
        await user_context.get_user_id(),
        str(org_id) if org_id else None,
        await user_context.get_user_email(),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This flavor is not available for this account.',
        )
    return flavor


async def _is_available(
    flavor: Flavor, user_id: str | None, org_id: str | None, email: str | None
) -> bool:
    if DEPLOYMENT_MODE != 'cloud':
        return False
    try:
        return await flags.feature_flag_service.is_invited(
            flavor.flag_key, user_id=user_id, org_id=org_id, email=email
        )
    except Exception:
        logger.exception('flavors:flag_lookup_failed', extra={'flavor': flavor.id})
        return False
