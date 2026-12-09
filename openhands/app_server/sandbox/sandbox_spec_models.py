from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from openhands.agent_server.utils import utc_now
from openhands.app_server.settings.settings_models import SandboxGroupingStrategy

# Pod security context defaults used when the sandbox spec does not specify
# run_as_user / run_as_group / fs_group (e.g. plain SandboxSpecInfo from a
# static preset, or a warm runtime config that omits these fields). These
# match the UID/GID the agent-server image is built for.
DEFAULT_RUN_AS_USER = 10001
DEFAULT_RUN_AS_GROUP = 10001
DEFAULT_FS_GROUP = 10001


class SandboxSpecInfo(BaseModel):
    """A template for creating a Sandbox (e.g: A Docker Image vs Container)."""

    id: str
    name: str | None = Field(
        default=None, description='Human readable name of the sandbox spec'
    )
    command: list[str] | None
    created_at: datetime = Field(default_factory=utc_now)
    initial_env: dict[str, str] = Field(
        default_factory=dict, description='Initial Environment Variables'
    )
    working_dir: str = '/home/openhands/workspace'


class RemoteSandboxSpecInfo(SandboxSpecInfo):
    """A sandbox spec sourced from a remote runtime-api warm runtime config.

    Adds the pod security context fields (run_as_user / run_as_group / fs_group)
    that runtime-api may include in the warm runtime config. These are passed
    through to runtime-api when starting a sandbox so the pod runs as the same
    UID/GID that the image was built for, rather than relying on a hardcoded
    default that may not be correct for every image.
    """

    image: str | None = None
    warm_runtime_config_name: str | None = None
    run_as_user: int = DEFAULT_RUN_AS_USER
    run_as_group: int = DEFAULT_RUN_AS_GROUP
    fs_group: int = DEFAULT_FS_GROUP


class SandboxSpecInfoPage(BaseModel):
    items: list[SandboxSpecInfo]
    next_page_id: str | None = None


class AgentProfileSandboxSpec(BaseModel):
    """The sandbox spec of the Agent Profile a conversation launch resolved.

    Passing one tells ``start_sandbox`` the profile is already chosen:
    ``spec_id=None`` means that profile names no sandbox spec, so the start
    must not look up another profile's. Passing none lets the start look up
    the user's effective profile itself.

    ``grouping_strategy`` is that profile's own. The conversation start reads
    it before a sandbox is started; ``start_sandbox`` does not use it.

    ``profile_id`` is the profile itself, None when the launch resolved none.
    ``start_sandbox`` records it on the sandbox, and a later launch that shares
    sandboxes joins only one started with the same profile.
    """

    model_config = ConfigDict(frozen=True)

    spec_id: str | None
    grouping_strategy: SandboxGroupingStrategy | None = None
    profile_id: str | None = None
