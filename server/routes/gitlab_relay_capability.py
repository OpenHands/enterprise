"""Whether the caller may choose brokered GitLab now (OHE-4328).

Agent Canvas asks ``GET /api/v1/gitlab-relay/availability`` before it offers
the brokered GitLab opt-in. The answer is for the caller's current credential
organization, resolved from the authenticated user context the same way a
conversation start resolves it; the route takes no input. It never returns a
token, and it only says whether to offer the choice: every brokered start,
owner resume and relay request is still decided server-side.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from openhands.app_server.config import depends_user_context
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_store import get_credential_org_id
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.utils.dependencies import get_dependencies
from server.gitlab_relay.config import is_broker_enforced_for_org
from server.gitlab_relay.launch import (
    GitLabBrokerError,
    normalize_gitlab_host,
    require_brokered_launch_available,
)
from server.gitlab_relay.org_gate import gitlab_relay_allowed_for_org

_logger = logging.getLogger(__name__)

gitlab_relay_capability_router = APIRouter(
    prefix='/api/v1/gitlab-relay',
    tags=['Git'],
    dependencies=get_dependencies(),
)
user_context_dependency = depends_user_context()


class GitLabRelayAvailability(BaseModel):
    """``available``: offer the brokered GitLab opt-in, with
    ``git_provider_id`` the connected GitLab provider a start would use.
    ``broker_required``: the organization allows GitLab only through brokered
    access."""

    available: bool
    broker_required: bool
    git_provider_id: int | None = None


async def _linked_gitlab(user_context: UserContext) -> tuple[bool, int | None]:
    """The connected GitLab provider that a start without an explicit provider
    resolves to, as a brokered launch checks it: connected, reached over
    HTTPS. ``(False, None)`` otherwise."""
    try:
        handler = await user_context.get_provider_handler(None)
        if ProviderType.GITLAB not in handler.provider_tokens:
            return False, None
        normalize_gitlab_host(*handler.get_git_host(ProviderType.GITLAB))
        return True, handler.auth_provider_ids.get(ProviderType.GITLAB)
    except GitLabBrokerError:
        return False, None
    except Exception:
        _logger.warning('gitlab_relay:availability_provider_failed', exc_info=True)
        return False, None


@gitlab_relay_capability_router.get(
    '/availability', response_model=GitLabRelayAvailability
)
async def get_gitlab_relay_availability(
    user_context: UserContext = user_context_dependency,
) -> GitLabRelayAvailability:
    from server.services.secret_lookup_service import is_active_org_member

    user_id = await user_context.get_user_id()
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    org_id = await get_credential_org_id(user_context)
    if org_id is None:
        return GitLabRelayAvailability(
            available=False, broker_required=is_broker_enforced_for_org(None)
        )
    if not await is_active_org_member(str(user_id), org_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    unavailable = GitLabRelayAvailability(
        available=False, broker_required=is_broker_enforced_for_org(org_id)
    )
    if not await gitlab_relay_allowed_for_org(org_id):
        return unavailable
    try:
        await require_brokered_launch_available()
    except GitLabBrokerError:
        return unavailable
    linked, git_provider_id = await _linked_gitlab(user_context)
    if not linked:
        return unavailable
    return GitLabRelayAvailability(
        available=True,
        broker_required=unavailable.broker_required,
        git_provider_id=git_provider_id,
    )
