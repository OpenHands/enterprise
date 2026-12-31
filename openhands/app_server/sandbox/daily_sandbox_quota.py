"""Counts sandbox starts against the user's daily limit."""

import logging

import anyio

from openhands.app_server.sandbox.sandbox_store import get_credential_org_id
from openhands.app_server.user.user_context import UserContext

_logger = logging.getLogger(__name__)


class DailySandboxQuotaMixin:
    """For the backends that meter starts: the runtime API and OpenSandbox."""

    user_context: UserContext

    async def _reserve_daily_sandbox_quota(self, user_id: str | None) -> bool:
        """Reserve one slot of the user's daily sandbox quota.

        Returns True when a reservation was consumed (and must be released if
        the start fails). Raises HTTP 429 when the user is at their limit.
        No-ops outside SaaS mode, for unattributed (system/warm) sandboxes,
        and in OSS builds where the enterprise quota service is not importable.

        Resuming a paused sandbox is not metered. It reuses an existing
        sandbox, so a caller that resumes a single sandbox repeatedly allocates
        pods outside this quota.
        """
        if not user_id:
            return False
        try:
            from openhands.app_server.shared import server_config
            from server.services.daily_sandbox_quota_service import (
                DailySandboxQuotaService,
            )
            from storage.database import a_session_maker
        except ImportError:
            return False
        if server_config.app_mode.value != 'saas':
            return False
        org_id = await get_credential_org_id(self.user_context)
        async with a_session_maker() as session:
            return await DailySandboxQuotaService(session).reserve(user_id, org_id)

    async def _release_daily_sandbox_quota(self, user_id: str | None) -> None:
        """Best-effort release of a quota reservation after a failed start."""
        if not user_id:
            return
        try:
            from server.services.daily_sandbox_quota_service import (
                DailySandboxQuotaService,
            )
            from storage.database import a_session_maker

            # Shielded: callers may run in a cancelled scope (e.g. a client
            # disconnect cancels the streaming start task), and a cancelled
            # release would silently burn the user's slot.
            with anyio.CancelScope(shield=True):
                async with a_session_maker() as session:
                    await DailySandboxQuotaService(session).release(user_id)
        except Exception:
            _logger.exception('Failed to release daily sandbox quota reservation')
