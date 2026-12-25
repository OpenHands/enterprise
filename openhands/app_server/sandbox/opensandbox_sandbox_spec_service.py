import os
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, AsyncGenerator

from fastapi import Request
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.docker_sandbox_spec_service import (
    DockerSandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.opensandbox_spec_store import (
    DEFAULT_SPEC_NAME,
    DEFAULT_WORKING_DIR,
    StoredOpenSandboxSpec,
    list_specs,
    list_templates,
)
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    SandboxSpecInfo,
    SandboxSpecInfoPage,
)
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    SandboxSpecServiceInjector,
    get_agent_server_image,
)
from openhands.app_server.services.injector import InjectorState

if TYPE_CHECKING:
    from openhands.app_server.sandbox.opensandbox_templates import OpenSandboxTemplates

DEFAULT_AGENT_SERVER_PORT = 8000
DEFAULT_VSCODE_PORT = 8001

# The agent server binds loopback unless it boots with a session API key, and a
# deferred init has none yet. Until then it answers only the init call.
AGENT_SERVER_START_COMMAND = (
    'exec /usr/local/bin/openhands-agent-server --host 0.0.0.0 '
    f'--port {DEFAULT_AGENT_SERVER_PORT}'
)


class OpenSandboxRuntime(StrEnum):
    """What the OpenSandbox server runs sandboxes on."""

    # Firecracker microVMs, restored from templates.
    FAST_SANDBOX = 'fast-sandbox'
    # Plain containers, started from an image.
    DOCKER = 'docker'


class OpenSandboxSandboxSpecInfo(SandboxSpecInfo):
    """A sandbox spec for OpenSandbox.

    ``initial_env`` must hold only values that are safe to publish: the public
    ``GET /api/v1/sandbox-specs/search`` endpoint serializes it verbatim.
    """

    working_dir: str = DEFAULT_WORKING_DIR
    image: str | None = None
    template_id: str | None = Field(
        default=None,
        description=(
            'The template new sandboxes restore from. None until the first build '
            'is ready, and on the docker runtime, which starts the image.'
        ),
    )
    agent_server_port: int = Field(
        default=DEFAULT_AGENT_SERVER_PORT,
        description='Port the agent server listens on inside the sandbox',
    )
    vscode_port: int = Field(
        default=DEFAULT_VSCODE_PORT,
        description='Port openvscode-server listens on inside the sandbox',
    )


def get_opensandbox_runtime() -> OpenSandboxRuntime:
    return OpenSandboxRuntime(
        os.getenv('OPENSANDBOX_RUNTIME') or OpenSandboxRuntime.FAST_SANDBOX
    )


def _docker_specs() -> list[OpenSandboxSandboxSpecInfo]:
    image = get_agent_server_image()
    return [OpenSandboxSandboxSpecInfo(id=image, image=image, command=None)]


@dataclass
class OpenSandboxSandboxSpecService(SandboxSpecService):
    """The specs of the ``opensandbox_spec`` table, with their current templates."""

    db_session: AsyncSession
    templates: 'OpenSandboxTemplates'

    async def _to_info(self, spec: StoredOpenSandboxSpec) -> OpenSandboxSandboxSpecInfo:
        template = self.templates.template_in_use(
            spec, await list_templates(self.db_session, spec.name)
        )
        return OpenSandboxSandboxSpecInfo(
            id=spec.name,
            name=spec.name,
            image=spec.image or get_agent_server_image(),
            template_id=template.id if template else None,
            command=None,
            created_at=spec.created_at,
            initial_env=spec.environment,
            working_dir=spec.working_dir,
        )

    async def search_sandbox_specs(
        self, page_id: str | None = None, limit: int = 100
    ) -> SandboxSpecInfoPage:
        specs = await list_specs(self.db_session)
        start = int(page_id) if page_id else 0
        end = start + limit
        return SandboxSpecInfoPage(
            items=[await self._to_info(spec) for spec in specs[start:end]],
            next_page_id=str(end) if end < len(specs) else None,
        )

    async def get_sandbox_spec(self, sandbox_spec_id: str) -> SandboxSpecInfo | None:
        spec = await self.db_session.get(StoredOpenSandboxSpec, sandbox_spec_id)
        return await self._to_info(spec) if spec else None

    async def get_default_sandbox_spec(self) -> SandboxSpecInfo:
        spec = await self.get_sandbox_spec(DEFAULT_SPEC_NAME)
        if spec is None:
            # The worker adds it, and builds its template, when it first runs.
            raise SandboxError(
                'The first sandbox template is not built yet. Try again in a few '
                'minutes.',
                status_code=503,
            )
        return spec


class OpenSandboxSandboxSpecServiceInjector(SandboxSpecServiceInjector):
    """Dependency injector for OpenSandbox sandbox spec services."""

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[SandboxSpecService, None]:
        # Define inline to prevent circular lookup
        from openhands.app_server.config import get_db_session
        from openhands.app_server.sandbox.opensandbox_templates import (
            get_opensandbox_templates,
        )

        templates = get_opensandbox_templates()
        if templates is None:
            yield PresetSandboxSpecService(specs=[*_docker_specs()])
            return
        async with get_db_session(state, request) as db_session:
            yield OpenSandboxSandboxSpecService(
                db_session=db_session, templates=templates
            )

    async def prepare(self) -> None:
        """Pull the image on the ``docker`` runtime, so no start waits for it."""
        if get_opensandbox_runtime() == OpenSandboxRuntime.DOCKER:
            await DockerSandboxSpecServiceInjector(specs=[*_docker_specs()]).prepare()
