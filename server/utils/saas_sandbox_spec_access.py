"""Database-backed sandbox spec access: private specs are granted to orgs."""

from dataclasses import dataclass
from typing import AsyncGenerator, Iterable

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import State

from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.sandbox.sandbox_store import get_credential_org_id
from openhands.app_server.sandbox.scoped_sandbox_spec_service import (
    SandboxSpecAccess,
    SandboxSpecAccessInjector,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.user.user_context import UserContext
from storage import sandbox_spec_access_store


async def legacy_sandbox_spec_policy_key(spec_id: str) -> str:
    """Resolve a legacy concrete choice to the generated spec's policy key."""
    if spec_id != get_agent_server_image():
        return spec_id

    from openhands.app_server.config import get_global_config

    injector = get_global_config().sandbox_spec
    if injector is None:
        return spec_id
    async with injector.context(State()) as catalog:
        spec = await catalog.get_sandbox_spec(spec_id)
    if spec is None or spec.id != spec_id:
        return spec_id
    return spec.policy_key


@dataclass
class SaasSandboxSpecAccess(SandboxSpecAccess):
    """Access for the org the request launches sandboxes in.

    That is the org ``get_credential_org_id`` records on the sandbox, so
    interactive, API-key and integration launches are all scoped the same way.
    """

    db_session: AsyncSession
    user_context: UserContext

    async def filter_accessible(self, spec_ids: Iterable[str]) -> set[str]:
        """The specs the org is granted, narrowed by its saved allowlist.

        Search, explicit and Agent Profile specs, API starts and the reuse of
        grouped sandboxes all go through this one check (OHE-4441).
        """
        return await self._filter_policy({spec_id: spec_id for spec_id in spec_ids})

    async def filter_specs(self, specs: Iterable[SandboxSpecInfo]) -> set[str]:
        return await self._filter_policy({spec.id: spec.policy_key for spec in specs})

    async def _filter_policy(self, policy_keys: dict[str, str]) -> set[str]:
        if self.user_context == ADMIN:
            return set(policy_keys)
        org_id = await get_credential_org_id(self.user_context)
        return await sandbox_spec_access_store.filter_allowed(
            self.db_session, policy_keys, org_id, policy_keys=policy_keys
        )

    async def get_default_spec_id(self) -> str | None:
        """The org's saved default. ``ScopedSandboxSpecService`` checks it with
        ``filter_accessible`` before use, so a default that lost its grant or
        left the allowlist is skipped, never launched."""
        if self.user_context == ADMIN:
            return None
        org_id = await get_credential_org_id(self.user_context)
        if org_id is None:
            return None
        return await sandbox_spec_access_store.get_org_default_spec_name(
            self.db_session, org_id
        )


class SaasSandboxSpecAccessInjector(SandboxSpecAccessInjector):
    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[SandboxSpecAccess, None]:
        from openhands.app_server.config import get_db_session, get_user_context

        async with (
            get_user_context(state, request) as user_context,
            get_db_session(state, request) as db_session,
        ):
            yield SaasSandboxSpecAccess(
                db_session=db_session, user_context=user_context
            )
