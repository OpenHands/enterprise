"""Super-admin view of the sandbox providers a deployment has.

One provider gets every new sandbox. The others, from ``ADDITIONAL_RUNTIMES``,
only keep the sandboxes they already have. The count of those tells a super
admin when a provider can be turned off.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from openhands.app_server.config import get_global_config, get_sandbox_service
from openhands.app_server.sandbox.routing_sandbox_service import RoutingSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import ADMIN, USER_CONTEXT_ATTR
from server.auth.authorization import Permission, require_permission
from server.routes.warm_runtimes import spec_providers

sandbox_provider_admin_router = APIRouter(
    prefix='/api/admin/sandbox-providers', tags=['Admin']
)

_PAGE_SIZE = 100
# Each page is a call to the provider, so a count stops after this many.
_MAX_PAGES = 20


class SandboxProvider(BaseModel):
    name: str
    is_active: bool = Field(description='Whether it gets the new sandboxes.')
    has_specs: bool = Field(description='Whether its sandbox specs can be edited.')


class SandboxProviderList(BaseModel):
    providers: list[SandboxProvider]


class SandboxProviderCount(BaseModel):
    sandboxes: int = Field(description='Running and paused sandboxes.')
    running: int
    is_complete: bool = Field(
        description='False when the provider has more than were counted.'
    )


@sandbox_provider_admin_router.get('')
async def list_sandbox_providers(
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> SandboxProviderList:
    config = get_global_config()
    with_specs = spec_providers()
    return SandboxProviderList(
        providers=[
            SandboxProvider(
                name=injector.backend,
                is_active=injector is config.sandbox,
                has_specs=injector.backend in with_specs,
            )
            for injector in config.sandbox_providers
            if injector.backend is not None
        ]
    )


@sandbox_provider_admin_router.get('/{name}/count')
async def count_sandboxes(
    name: str,
    _: str = Depends(require_permission(Permission.MANAGE_WARM_RUNTIMES)),
) -> SandboxProviderCount:
    """How many sandboxes a provider that gets no new ones still has.

    The provider is asked, because a sandbox's row can outlive the sandbox.
    """
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_sandbox_service(state) as service:
        provider = (
            service.others.get(name)
            if isinstance(service, RoutingSandboxService)
            else None
        )
        if provider is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f'{name!r} is not in ADDITIONAL_RUNTIMES'
            )
        sandboxes = running = 0
        page_id = None
        for _page in range(_MAX_PAGES):
            page = await provider.search_sandboxes(page_id=page_id, limit=_PAGE_SIZE)
            for sandbox in page.items:
                sandboxes += sandbox.status != SandboxStatus.MISSING
                running += sandbox.status == SandboxStatus.RUNNING
            page_id = page.next_page_id
            if page_id is None:
                break
    return SandboxProviderCount(
        sandboxes=sandboxes, running=running, is_complete=page_id is None
    )
