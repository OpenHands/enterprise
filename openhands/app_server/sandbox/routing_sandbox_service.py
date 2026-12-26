"""Use several sandbox providers at once.

One provider is active and gets every new sandbox. The others only keep the
sandboxes they already have, so a deployment can move to a new provider while
old conversations keep working. Each sandbox's row names the provider that has
it (``StoredSandbox.backend``).
"""

import contextlib
from dataclasses import dataclass
from typing import AsyncGenerator

import httpx
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.sandbox.instance_limits import instance_sandbox_limit
from openhands.app_server.sandbox.managed_sandbox_service import ManagedSandboxService
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import (
    SandboxInfo,
    SandboxPage,
    SandboxRecord,
    SandboxStartedBy,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_service import (
    SandboxResumeOutcome,
    SandboxService,
    SandboxServiceInjector,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    SandboxSpecInfo,
    SandboxSpecInfoPage,
    spec_egress_group,
)
from openhands.app_server.sandbox.sandbox_spec_service import SandboxSpecService
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.services.injector import Injector, InjectorState
from openhands.app_server.user.specifiy_user_context import ADMIN
from openhands.app_server.user.user_context import UserContext


def active_provider(sandbox_service: SandboxService) -> SandboxService:
    """The provider that new sandboxes start on."""
    if isinstance(sandbox_service, RoutingSandboxService):
        return sandbox_service.active
    return sandbox_service


async def provider_of(
    sandbox_service: SandboxService, sandbox_id: str
) -> SandboxService:
    """The provider that has this sandbox."""
    if isinstance(sandbox_service, RoutingSandboxService):
        return await sandbox_service.provider_of(sandbox_id)
    return sandbox_service


async def spec_service_of(
    sandbox_spec_service: SandboxSpecService, sandbox_id: str
) -> SandboxSpecService:
    """The specs of the provider that has this sandbox."""
    if isinstance(sandbox_spec_service, RoutingSandboxSpecService):
        return await sandbox_spec_service.service_of(sandbox_id)
    return sandbox_spec_service


async def _backend_of(db_session: AsyncSession, sandbox_id: str) -> str | None:
    return await db_session.scalar(
        select(StoredSandbox.backend).where(StoredSandbox.id == sandbox_id)
    )


@dataclass
class RoutingSandboxService(SandboxService):
    """Sends each call to the provider that has the sandbox.

    The providers share one database session, so they are asked one at a time.
    """

    active: SandboxService
    # By ``StoredSandbox.backend``.
    others: dict[str, SandboxService]
    db_session: AsyncSession
    user_context: UserContext
    max_num_sandboxes: int

    def __post_init__(self) -> None:
        # Read for launches, which the active provider serves.
        self.egress_group_support = self.active.egress_group_support  # type: ignore[misc]

    @property
    def _providers(self) -> list[SandboxService]:
        return [self.active, *self.others.values()]

    async def provider_of(self, sandbox_id: str) -> SandboxService:
        backend = await _backend_of(self.db_session, sandbox_id)
        return self.others.get(backend or '', self.active)

    async def search_sandboxes(
        self, page_id: str | None = None, limit: int = 100
    ) -> SandboxPage:
        """Page over the active provider's sandboxes, then each other one's.

        A page id is the provider's position and the page id it returned.
        """
        position, _, provider_page_id = (page_id or '0:').partition(':')
        index = int(position)
        page = await self._providers[index].search_sandboxes(
            page_id=provider_page_id or None, limit=limit
        )
        next_page_id = None
        if page.next_page_id is not None:
            next_page_id = f'{index}:{page.next_page_id}'
        elif index + 1 < len(self._providers):
            next_page_id = f'{index + 1}:'
        return SandboxPage(items=page.items, next_page_id=next_page_id)

    async def get_sandbox(self, sandbox_id: str) -> SandboxInfo | None:
        return await (await self.provider_of(sandbox_id)).get_sandbox(sandbox_id)

    async def batch_get_sandboxes(
        self, sandbox_ids: list[str]
    ) -> list[SandboxInfo | None]:
        rows = await self.db_session.execute(
            select(StoredSandbox.id, StoredSandbox.backend).where(
                StoredSandbox.id.in_(sandbox_ids)
            )
        )
        backends = {sandbox_id: backend for sandbox_id, backend in rows}
        found: dict[str, SandboxInfo | None] = {}
        for provider in self._providers:
            wanted = [
                sandbox_id
                for sandbox_id in sandbox_ids
                if self.others.get(backends.get(sandbox_id, ''), self.active)
                is provider
            ]
            if wanted:
                found.update(
                    zip(wanted, await provider.batch_get_sandboxes(wanted), strict=True)
                )
        return [found[sandbox_id] for sandbox_id in sandbox_ids]

    async def get_verified_egress_group(self, sandbox_id: str) -> str | None:
        provider = await self.provider_of(sandbox_id)
        return await provider.get_verified_egress_group(sandbox_id)

    async def get_sandbox_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxInfo | None:
        for provider in self._providers:
            sandbox = await provider.get_sandbox_by_session_api_key(session_api_key)
            if sandbox is not None:
                return sandbox
        return None

    async def get_sandbox_record_by_session_api_key(
        self, session_api_key: str
    ) -> SandboxRecord | None:
        for provider in self._providers:
            record = await provider.get_sandbox_record_by_session_api_key(
                session_api_key
            )
            if record is not None:
                return record
        return None

    async def get_sandbox_record_by_callback_key(
        self, callback_key: str
    ) -> SandboxRecord | None:
        for provider in self._providers:
            record = await provider.get_sandbox_record_by_callback_key(callback_key)
            if record is not None:
                return record
        return None

    async def get_sandbox_record(self, sandbox_id: str) -> SandboxRecord | None:
        return await (await self.provider_of(sandbox_id)).get_sandbox_record(sandbox_id)

    async def start_sandbox(
        self,
        sandbox_spec_id: str | None = None,
        sandbox_id: str | None = None,
        extra_env: dict[str, str] | None = None,
        started_by: SandboxStartedBy = SandboxStartedBy.SANDBOX_API,
        profile_sandbox: AgentProfileSandboxSpec | None = None,
    ) -> SandboxInfo:
        await self._make_room()
        return await self.active.start_sandbox(
            sandbox_spec_id=sandbox_spec_id,
            sandbox_id=sandbox_id,
            extra_env=extra_env,
            started_by=started_by,
            profile_sandbox=profile_sandbox,
        )

    async def _make_room_to_resume(self, sandbox_id: str) -> None:
        sandbox = await self.get_sandbox(sandbox_id)
        # Nothing is about to start for any other status.
        if sandbox and sandbox.status in (SandboxStatus.PAUSED, SandboxStatus.ERROR):
            await self._make_room(exclude_id=sandbox_id)

    async def _make_room(self, exclude_id: str | None = None) -> None:
        """Apply the caller's running limit across all providers.

        Each provider applies it again to its own sandboxes. That alone would
        allow a user the full limit on every provider. ``ADMIN`` has no
        sandboxes of its own, so its calls get only the provider's check.
        """
        if self.user_context == ADMIN:
            return
        limit = await instance_sandbox_limit(self.max_num_sandboxes, self.db_session)
        await self.pause_old_sandboxes(limit - 1, exclude_id=exclude_id)

    async def resume_sandbox(self, sandbox_id: str) -> bool:
        await self._make_room_to_resume(sandbox_id)
        return await (await self.provider_of(sandbox_id)).resume_sandbox(sandbox_id)

    async def resume_sandbox_with_outcome(
        self, sandbox_id: str
    ) -> SandboxResumeOutcome:
        await self._make_room_to_resume(sandbox_id)
        provider = await self.provider_of(sandbox_id)
        return await provider.resume_sandbox_with_outcome(sandbox_id)

    async def wait_for_sandbox_running(
        self,
        sandbox_id: str,
        timeout: int = 120,
        poll_interval: int = 2,
        httpx_client: httpx.AsyncClient | None = None,
    ) -> SandboxInfo:
        provider = await self.provider_of(sandbox_id)
        return await provider.wait_for_sandbox_running(
            sandbox_id,
            timeout=timeout,
            poll_interval=poll_interval,
            httpx_client=httpx_client,
        )

    async def pause_sandbox(self, sandbox_id: str) -> bool:
        return await (await self.provider_of(sandbox_id)).pause_sandbox(sandbox_id)

    async def delete_sandbox(self, sandbox_id: str) -> bool:
        return await (await self.provider_of(sandbox_id)).delete_sandbox(sandbox_id)

    async def archive_conversation_workspace(
        self,
        sandbox_id: str,
        conversation_id: str | None = None,
        workspace_path: str | None = None,
    ) -> bool:
        provider = await self.provider_of(sandbox_id)
        return await provider.archive_conversation_workspace(
            sandbox_id, conversation_id=conversation_id, workspace_path=workspace_path
        )


@dataclass
class RoutingSandboxServiceInjector(Injector[SandboxService]):
    active: SandboxServiceInjector
    others: dict[str, SandboxServiceInjector]

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[SandboxService, None]:
        # Define inline to prevent circular lookup
        from openhands.app_server.config import get_db_session, get_user_context

        async with contextlib.AsyncExitStack() as stack:
            db_session = await stack.enter_async_context(get_db_session(state, request))
            user_context = await stack.enter_async_context(
                get_user_context(state, request)
            )
            active = await stack.enter_async_context(
                self.active.context(state, request)
            )
            others = {
                backend: await stack.enter_async_context(
                    injector.context(state, request)
                )
                for backend, injector in self.others.items()
            }
            assert isinstance(active, (ManagedSandboxService, RemoteSandboxService))
            yield RoutingSandboxService(
                active=active,
                others=others,
                db_session=db_session,
                user_context=user_context,
                max_num_sandboxes=active.max_num_sandboxes,
            )


@dataclass
class RoutingSandboxSpecService(SandboxSpecService):
    """Offers the active provider's specs.

    The spec of an existing sandbox comes from the provider that has it.
    """

    active: SandboxSpecService
    # By ``StoredSandbox.backend``.
    others: dict[str, SandboxSpecService]
    db_session: AsyncSession

    async def service_of(self, sandbox_id: str) -> SandboxSpecService:
        backend = await _backend_of(self.db_session, sandbox_id)
        return self.others.get(backend or '', self.active)

    async def search_sandbox_specs(
        self, page_id: str | None = None, limit: int = 100
    ) -> SandboxSpecInfoPage:
        return await self.active.search_sandbox_specs(page_id=page_id, limit=limit)

    async def get_sandbox_spec(self, sandbox_spec_id: str) -> SandboxSpecInfo | None:
        return await self.active.get_sandbox_spec(sandbox_spec_id)

    async def get_default_sandbox_spec(self) -> SandboxSpecInfo:
        return await self.active.get_default_sandbox_spec()

    async def has_egress_groups(self) -> bool:
        for service in (self.active, *self.others.values()):
            if await service.has_egress_groups():
                return True
        return False

    async def is_sandbox_spec_accessible(self, sandbox_spec_id: str) -> bool:
        """Also False for a spec whose egress group a new sandbox would lose.

        An Agent Profile may still name another provider's spec. The active
        provider would start its default instead, without the group's limits.
        """
        if not await self.active.is_sandbox_spec_accessible(sandbox_spec_id):
            return False
        if await self.active.get_sandbox_spec(sandbox_spec_id) is not None:
            return True
        for service in self.others.values():
            spec = await service.get_sandbox_spec(sandbox_spec_id)
            if spec is None:
                may_have_group = await service.has_egress_groups()
            else:
                may_have_group = spec_egress_group(spec) is not None
            if may_have_group:
                return False
        return True

    async def resolve_existing_sandbox_spec(
        self, sandbox_spec_id: str, sandbox_id: str
    ) -> SandboxSpecInfo:
        service = await self.service_of(sandbox_id)
        return await service.resolve_existing_sandbox_spec(sandbox_spec_id, sandbox_id)
