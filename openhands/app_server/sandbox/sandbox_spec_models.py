from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from openhands.agent_server.utils import utc_now
from openhands.app_server.settings.settings_models import SandboxGroupingStrategy

# A private policy key, never accepted as a catalog spec ID.
DEPLOYMENT_AGENT_SERVER_POLICY_KEY = '@openhands-deployment-agent-server'

# Pod security context defaults used when the sandbox spec does not specify
# run_as_user / run_as_group / fs_group (e.g. plain SandboxSpecInfo from a
# static preset, or a warm runtime config that omits these fields). These
# match the UID/GID the agent-server image is built for.
DEFAULT_RUN_AS_USER = 10001
DEFAULT_RUN_AS_GROUP = 10001
DEFAULT_FS_GROUP = 10001

# Named egress groups (PRD-224). A deployment admin defines the catalog on
# runtime-api (SANDBOX_EGRESS_GROUPS); a Sandbox Spec (warm runtime config) may
# name one group. runtime-api, not the app server, resolves the group from the
# selected spec and labels the sandbox's pod template with EGRESS_GROUP_LABEL
# before its first pod exists. The operator's NetworkPolicies select on it.
# A name is used verbatim as a Kubernetes label value.
EGRESS_GROUP_LABEL = 'sandbox.openhands.dev/egress-group'
EGRESS_GROUP_NAME_PATTERN = r'^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$'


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
    follows_deployment_agent_server: bool = Field(default=False, exclude=True)

    @property
    def policy_key(self) -> str:
        # Runtime dispatch still needs the concrete image reference in `id`.
        if self.follows_deployment_agent_server:
            return DEPLOYMENT_AGENT_SERVER_POLICY_KEY
        return self.id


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
    egress_group: str | None = Field(
        default=None,
        description=(
            'Named egress group runtime-api labels sandboxes of this spec with. '
            'Only RemoteSandboxService can honor it; a grouped sandbox is always '
            'started on a fresh pod.'
        ),
    )


def spec_egress_group(spec: SandboxSpecInfo | None) -> str | None:
    """The egress group a spec names, or None. Only remote specs carry one."""
    group = getattr(spec, 'egress_group', None)
    return group if isinstance(group, str) and group else None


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

    ``permission_level`` is the access level of the credentials the sandbox
    holds. ``start_sandbox`` records it on the sandbox for good; None is full
    access.
    """

    model_config = ConfigDict(frozen=True)

    spec_id: str | None
    grouping_strategy: SandboxGroupingStrategy | None = None
    profile_id: str | None = None
    permission_level: str | None = None
