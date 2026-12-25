from datetime import datetime
from enum import Enum
from uuid import UUID

from pydantic import BaseModel, Field

from openhands.agent_server.utils import utc_now


class SandboxStatus(Enum):
    STARTING = 'STARTING'
    RUNNING = 'RUNNING'
    PAUSED = 'PAUSED'
    ERROR = 'ERROR'
    MISSING = 'MISSING'
    """Missing - possibly deleted"""


class SandboxStartedBy(Enum):
    """What started a sandbox, recorded on it when it starts.

    Later conversations are grouped only into sandboxes the app server
    started for a conversation. A sandbox started through the sandbox API
    belongs to the client that started it (an automation run, the SDK),
    which may delete it at any time.

    A client that starts a sandbox to share
    (``AgentProfileSandboxStartRequest.allow_shared_sandbox``) gives that up:
    the sandbox is recorded as ``APP_CONVERSATION``, so later launches can
    join it.
    """

    APP_CONVERSATION = 'APP_CONVERSATION'
    """Started by the app server to run a conversation, or to be shared."""
    SANDBOX_API = 'SANDBOX_API'
    """Started by a client through ``POST /api/v1/sandboxes``."""


class ExposedUrl(BaseModel):
    """URL to access some named service within the container."""

    name: str
    url: str
    port: int


# Standard names
AGENT_SERVER = 'AGENT_SERVER'
VSCODE = 'VSCODE'
WORKER_1 = 'WORKER_1'
WORKER_2 = 'WORKER_2'


class SandboxRecord(BaseModel):
    """Persisted identity fields for a sandbox — no live runtime data.

    Contains only what is stored in the app server's own database (id,
    owner and credential organization). Use this when you need to authenticate a session key or verify
    ownership without paying for a runtime API round-trip.

    ``session_api_key_hash`` is None while the sandbox is paused, stopped or
    deleted, and changes on a resume that gives the sandbox a new session key. A
    credential that carries a fingerprint of it therefore stops working with the
    sandbox.

    Use ``SandboxInfo`` when you additionally need live status, exposed URLs,
    or the plain-text session key returned by the runtime.
    """

    id: str
    created_by_user_id: str | None
    credential_org_id: UUID | None = None
    has_callback_key: bool = False
    sandbox_permission_level: str | None = None
    session_api_key_hash: str | None = None


class SandboxTermination(BaseModel):
    reason: str
    exit_code: int
    finished_at: datetime


class SandboxInfo(BaseModel):
    """Information about a sandbox."""

    id: str
    created_by_user_id: str | None
    credential_org_id: UUID | None = None
    started_by: SandboxStartedBy | None = Field(
        default=None,
        description=(
            'What started the sandbox: the app server for a conversation, or a '
            'client through the sandbox API. None for a sandbox that predates '
            'this record.'
        ),
    )
    agent_profile_id: str | None = Field(
        default=None,
        description=(
            'The Agent Profile the sandbox was started with. None when the '
            'start resolved no profile, or for a sandbox that predates this '
            'record.'
        ),
    )
    sandbox_permission_level: str | None = Field(
        default=None,
        description=(
            'The access level of the credentials the sandbox holds, fixed when '
            'it was started. None means full access.'
        ),
    )
    sandbox_spec_id: str
    sandbox_image: str | None = Field(
        default=None,
        description=(
            'Image the sandbox was launched with, when its spec ID does not '
            'name the image. None otherwise.'
        ),
    )
    status: SandboxStatus
    session_api_key: str | None = Field(
        description=(
            'Key to access sandbox, to be added as an `X-Session-API-Key` header '
            'in each request. In cases where the sandbox statues is STARTING or '
            'PAUSED, or the current user does not have full access '
            'the session_api_key will be None.'
        )
    )
    exposed_urls: list[ExposedUrl] | None = Field(
        default_factory=lambda: [],
        description=(
            'URLs exposed by the sandbox (App server, Vscode, etc...)'
            'Sandboxes with a status STARTING / PAUSED / ERROR may '
            'not return urls.'
        ),
    )
    created_at: datetime = Field(default_factory=utc_now)
    last_termination: SandboxTermination | None = Field(
        default=None,
        description='Most recent container termination, retained after an automatic restart.',
    )
    status_detail: str | None = Field(
        default=None,
        description=(
            'Last pod/scheduling reason from the runtime (e.g. insufficient kvm, '
            'ImagePullBackOff), surfaced when a sandbox is stuck or errored.'
        ),
    )
    from_warm_pool: bool | None = Field(
        default=None,
        description=(
            'Whether the sandbox was taken from a warm pool rather than newly '
            'created. Set only in the response to starting a sandbox, and only '
            'when the provider reports it.'
        ),
    )
    egress_group: str | None = Field(
        default=None,
        description=(
            'Named egress group the provider labelled this sandbox with when it '
            'was created (see RemoteSandboxSpecInfo.egress_group). None for an '
            'ungrouped sandbox and for providers that do not report one.'
        ),
    )


class AgentProfileSandboxStartRequest(BaseModel):
    agent_profile_id: str = Field(
        min_length=1,
        description=(
            "Start the sandbox on this Agent Profile's sandbox spec, or on the "
            "organization's default when the profile names none."
        ),
    )
    allow_shared_sandbox: bool = Field(
        default=False,
        description=(
            "Follow the profile's sandbox option as a conversation launch "
            'does. When the profile says "New workspace in an existing '
            'sandbox", the answer may be a sandbox that is already running '
            'and that other conversations use. The caller must then never '
            'pause it, and may delete it only if this call started it and it '
            'never became ready. False always starts a sandbox of its own.'
        ),
    )


class StartedSandboxInfo(SandboxInfo):
    """A sandbox started, or chosen, for an Agent Profile.

    ``agent_profile_id`` is the profile whose sandbox spec rule chose the
    sandbox spec. It is None when Agent Profiles are off, in which case the
    sandbox was started on the usual spec.
    """

    shared: bool = Field(
        default=False,
        description=(
            'Other conversations may use this sandbox, now or later: the '
            'request allowed a shared sandbox and the profile asks for one.'
        ),
    )
    reused: bool = Field(
        default=False,
        description=(
            'A sandbox that was already running was returned, rather than a '
            'new one started. Implies ``shared``.'
        ),
    )


class SandboxPage(BaseModel):
    items: list[SandboxInfo]
    next_page_id: str | None = None


class SecretNameItem(BaseModel):
    """A secret's name and optional description (value NOT included)."""

    name: str = Field(description='The secret name/key')
    description: str | None = Field(
        default=None, description='Optional description of the secret'
    )


class SecretNamesResponse(BaseModel):
    """Response listing available secret names (no raw values)."""

    secrets: list[SecretNameItem] = Field(
        default_factory=list, description='Available secrets'
    )
