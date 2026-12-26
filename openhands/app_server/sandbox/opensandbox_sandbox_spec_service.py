import os
from enum import StrEnum
from typing import AsyncGenerator

from fastapi import Request
from pydantic import Field

from openhands.app_server.sandbox.docker_sandbox_spec_service import (
    DockerSandboxSpecServiceInjector,
)
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    SandboxSpecServiceInjector,
    get_agent_server_image,
)
from openhands.app_server.services.injector import InjectorState

DEFAULT_WORKING_DIR = '/workspace/project'
DEFAULT_AGENT_SERVER_PORT = 8000
DEFAULT_VSCODE_PORT = 8001


class OpenSandboxRuntime(StrEnum):
    """What the OpenSandbox server runs sandboxes on."""

    # Firecracker microVMs, restored from templates.
    FAST_SANDBOX = 'fast-sandbox'
    # Plain containers, started from an image.
    DOCKER = 'docker'


class OpenSandboxSandboxSpecInfo(SandboxSpecInfo):
    """A sandbox spec whose ``id`` is an OpenSandbox template id, or an image.

    OpenSandbox restores each sandbox from a template's golden snapshot, so
    ``id`` is the ``tpl_...`` id that ``scripts/opensandbox/build_template.py``
    prints. The template boots the agent server in deferred-init mode, and
    ``OpenSandboxSandboxService`` sends the per-sandbox config on
    ``POST /api/init``. On the ``docker`` runtime ``id`` is an image instead.

    ``initial_env`` must hold only values that are safe to publish: the public
    ``GET /api/v1/sandbox-specs/search`` endpoint serializes it verbatim.
    """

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


def get_default_sandbox_specs() -> list[OpenSandboxSandboxSpecInfo]:
    """The template named by OPENSANDBOX_TEMPLATE_ID, or the agent server image.

    ``command`` is None because the template, or ``OpenSandboxSandboxService``,
    has the start command.
    """
    if get_opensandbox_runtime() == OpenSandboxRuntime.DOCKER:
        spec_id: str | None = get_agent_server_image()
    else:
        spec_id = os.getenv('OPENSANDBOX_TEMPLATE_ID')
    if not spec_id:
        return []
    return [
        OpenSandboxSandboxSpecInfo(
            id=spec_id,
            command=None,
            working_dir=DEFAULT_WORKING_DIR,
        )
    ]


class OpenSandboxSandboxSpecServiceInjector(SandboxSpecServiceInjector):
    """Dependency injector for OpenSandbox sandbox spec services."""

    specs: list[OpenSandboxSandboxSpecInfo] = Field(
        default_factory=get_default_sandbox_specs,
        description='Preset list of OpenSandbox templates offered as sandbox specs',
    )

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[SandboxSpecService, None]:
        specs: list[SandboxSpecInfo] = list(self.specs)
        yield PresetSandboxSpecService(specs=specs)

    async def prepare(self) -> None:
        """Pull the image on the ``docker`` runtime, so no start waits for it."""
        if get_opensandbox_runtime() == OpenSandboxRuntime.DOCKER:
            await DockerSandboxSpecServiceInjector(specs=list(self.specs)).prepare()
