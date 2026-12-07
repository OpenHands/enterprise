"""Who may use proxy secret delivery while it is a Super Admin beta.

An organization may save, change or be granted a proxy-delivered secret only
when all three hold:

1. Operator transport: the deployment runs the secret proxy
   (``SECRET_PROXY_ENABLED`` with ``SECRET_PROXY_CONTROL_TOKEN``, see
   ``config.get_settings``). It is set by whoever operates the deployment and
   is independent of every other integration setting.
2. Instance switch: the ``ENABLE_SECRET_PROXY`` database flag a Super Admin
   turns on from Super Admin > Instance, like ``ENABLE_FACTORIES``. It has no
   env-var input; with no row it is off.
3. Explicit organization allowlist: an INCLUDE rule on that same flag naming
   the organization and nothing else, managed through the existing
   ``/api/admin/feature-flags/ENABLE_SECRET_PROXY/rules`` endpoints. Unlike an
   ordinary flag, the switch on its own admits no organization. An EXCLUDE
   rule that names the organization wins.

Stored proxy-delivered secrets keep their delivery whatever this answers:
their values stay out of every sandbox, and an organization that is not
eligible only stops getting placeholders, and its live grants are revoked
(see ``service.revoke_ineligible_grants``).
"""

from __future__ import annotations

import logging
from uuid import UUID

from server.secret_proxy.config import get_settings

# The module, not its ``feature_flag_service`` object: the service is looked up
# on each call, so whichever one was current when this module was first
# imported is not kept.
from server.services import feature_flag_service as flags

logger = logging.getLogger(__name__)

SECRET_PROXY_FLAG = 'ENABLE_SECRET_PROXY'


def transport_configured() -> bool:
    """Whether the operator configured the secret proxy on this deployment."""
    return get_settings() is not None


async def instance_switch_on() -> bool:
    """The Super Admin Instance boolean, without the org allowlist. Fails closed."""
    try:
        return await flags.feature_flag_service.is_switched_on(SECRET_PROXY_FLAG)
    except Exception:
        logger.exception('secret_proxy:instance_switch_lookup_failed')
        return False


async def org_eligible(org_id: UUID | str | None, *, fresh: bool = False) -> bool:
    """Whether ``org_id`` may use proxy delivery now. Fails closed.

    ``fresh`` reads the flag uncached; grant paths use it so a disable takes
    effect at once in every server process.
    """
    if org_id is None or not transport_configured():
        return False
    try:
        return await flags.feature_flag_service.is_org_allowlisted(
            SECRET_PROXY_FLAG, str(org_id), fresh=fresh
        )
    except Exception:
        logger.exception(
            'secret_proxy:eligibility_lookup_failed', extra={'org_id': str(org_id)}
        )
        return False


async def eligible_org_ids() -> set[UUID]:
    """Every eligible organization, read uncached. Raises on a database error."""
    if not transport_configured():
        return set()
    eligible: set[UUID] = set()
    for org in await flags.feature_flag_service.allowlisted_org_ids(SECRET_PROXY_FLAG):
        try:
            eligible.add(UUID(org))
        except ValueError:
            # A rule whose org_id is not a UUID names no organization.
            continue
    return eligible
