from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)

from openhands.agent_server.models import (
    ImageContent,
    OpenHandsModel,
    SendMessageRequest,
    TextContent,
)
from openhands.agent_server.utils import OpenHandsUUID, utc_now
from openhands.app_server.app_conversation.additional_repositories import (
    AdditionalRepository,
    AdditionalRepositoryRequest,
    ConversationRepository,
    conversation_repositories,
    validate_additional_repositories,
)
from openhands.app_server.event_callback.event_callback_models import (
    EventCallbackProcessor,
)
from openhands.app_server.integrations.service_types import ProviderType, SuggestedTask
from openhands.app_server.sandbox.sandbox_models import SandboxStatus

# Import from new location and re-export for backward compatibility
from openhands.app_server.settings.settings_models import SandboxGroupingStrategy
from openhands.app_server.utils.env_var_validation import validate_env_var_name
from openhands.sdk.agent.acp_models import ACPModelInfo
from openhands.sdk.conversation import ConversationExecutionStatus
from openhands.sdk.conversation.types import (
    TAG_KEY_PATTERN,
    TAG_VALUE_MAX_LENGTH,
    ConversationObservabilityMetadata,
    ConversationObservabilitySpanName,
    ConversationObservabilityTags,
)
from openhands.sdk.llm import MetricsSnapshot
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.plugin import PluginSource
from openhands.sdk.profiles import LaunchedAgentProfile
from openhands.sdk.secret import StaticSecret
from openhands.sdk.tool import ClientToolSpec

__all__ = ['SandboxGroupingStrategy']

# Canonical conversation-tag key under which the active ACP provider key
# ('claude-code', 'codex', 'gemini-cli') is stored. Synced with agent-canvas.
# Constrained to ^[a-z0-9]+$ by the SDK validator — no underscores allowed.
# The typed ``AppConversationInfo.acp_server`` field is a projection of this tag.
ACP_SERVER_TAG_KEY = 'acpserver'

# Conversation-tag key pinning the resolved (grouped) workspace path at creation
# so the delete-time archive captures the right directory without re-deriving it
# from settings that may have changed. Must satisfy the SDK ^[a-z0-9]+$ tag-key
# rule — no underscores.
ARCHIVE_WORKSPACE_PATH_TAG_KEY = 'archiveworkspacepath'

CLIENT_TOOL_RESERVED_NAMES = frozenset(
    {
        'terminal',
        'file_editor',
        'task_tracker',
        'browser_tool_set',
    }
)


# Conversation-tag keys recording which Agent Profile launched the conversation
# (provenance). Ride the tags dict + a @computed_field exactly like
# ``acp_server`` so the projection is zero-migration. The SDK ^[a-z0-9]+$
# tag-key rule forbids underscores, hence the squashed keys.
AGENT_PROFILE_ID_TAG_KEY = 'agentprofileid'
AGENT_PROFILE_REVISION_TAG_KEY = 'agentprofilerevision'

# Tag keys the app server manages itself. Callers can read them but must not set
# or delete them through the public API.
RESERVED_TAG_KEYS = frozenset(
    {
        ACP_SERVER_TAG_KEY,
        ARCHIVE_WORKSPACE_PATH_TAG_KEY,
        AGENT_PROFILE_ID_TAG_KEY,
        AGENT_PROFILE_REVISION_TAG_KEY,
    }
)


def _validate_caller_tags(tags: dict[str, str | None]) -> dict[str, str | None]:
    """Apply the SDK tag rules plus the reserved-key guard to caller-supplied tags.

    Runs as an AfterValidator so malformed values surface as validation errors.
    """
    for key, value in tags.items():
        if not TAG_KEY_PATTERN.fullmatch(key):
            raise ValueError(
                f"Tag key '{key}' is invalid: keys must be lowercase alphanumeric"
            )
        if key in RESERVED_TAG_KEYS:
            raise ValueError(
                f"Tag key '{key}' is managed by the server and cannot be changed"
            )
        if value is not None and len(value) > TAG_VALUE_MAX_LENGTH:
            raise ValueError(
                f"Tag value for '{key}' exceeds {TAG_VALUE_MAX_LENGTH} characters"
            )
    return tags


# Caller-supplied tags at conversation start.
ConversationTagsInput = Annotated[dict[str, str], AfterValidator(_validate_caller_tags)]

# Caller-supplied tag changes on update (merge patch): a None value deletes the key.
ConversationTagsPatch = Annotated[
    dict[str, str | None], AfterValidator(_validate_caller_tags)
]


class ConversationTrigger(Enum):
    RESOLVER = 'resolver'
    GUI = 'gui'
    SUGGESTED_TASK = 'suggested_task'
    REMOTE_API_KEY = 'openhands_api'
    SLACK = 'slack'
    MICROAGENT_MANAGEMENT = 'microagent_management'
    JIRA = 'jira'
    JIRA_DC = 'jira_dc'
    LINEAR = 'linear'
    BITBUCKET = 'bitbucket'
    AUTOMATION = 'automation'


class AgentType(Enum):
    """Agent type for conversation."""

    DEFAULT = 'default'
    PLAN = 'plan'


class SandboxWorkspace(Enum):
    """Where a conversation started from another one keeps its files."""

    NEW = 'new'
    SAME = 'same'


class PluginSpec(PluginSource):
    """Specification for loading a plugin into a conversation.

    Extends SDK's PluginSource with user-provided plugin configuration parameters.
    Inherits source, ref, and repo_path fields along with their validation.
    """

    parameters: dict[str, Any] | None = Field(
        default=None,
        description='User-provided values for plugin input parameters',
    )

    @property
    def display_name(self) -> str:
        """Extract a friendly display name from the plugin source.

        Examples:
            - 'github:owner/repo' -> 'repo'
            - 'https://github.com/owner/repo.git' -> 'repo.git'
            - '/local/path' -> 'path'
        """
        return self.source.split('/')[-1] if '/' in self.source else self.source

    def format_params_as_text(self, indent: str = '') -> str | None:
        """Format parameters as a readable text block for display.

        Args:
            indent: Optional prefix to add before each parameter line.

        Returns:
            Formatted parameters string, or None if no parameters.
        """
        if not self.parameters:
            return None
        return '\n'.join(
            f'{indent}- {key}: {value}' for key, value in self.parameters.items()
        )


class ConversationPullRequest(BaseModel):
    """A pull request opened from a conversation, with the repository it is in."""

    number: int
    repository: str | None = None
    git_provider: ProviderType | None = None


class ConversationTitleGeneration(OpenHandsModel):
    status: Literal['pending', 'generated', 'fallback']
    title: str
    deadline_at: datetime


class AppConversationInfo(BaseModel):
    """Conversation info which does not contain status."""

    id: OpenHandsUUID = Field(default_factory=uuid4)

    created_by_user_id: str | None
    sandbox_id: str

    selected_repository: str | None = None
    selected_branch: str | None = None
    git_provider: ProviderType | None = None
    git_provider_id: int | None = None
    title: str | None = None
    title_generation: ConversationTitleGeneration | None = None
    trigger: ConversationTrigger | None = None
    pr_number: list[int] = Field(default_factory=list)
    # The repository of each entry in ``pr_number`` when it was recorded.
    pull_requests: list[ConversationPullRequest] = Field(default_factory=list)
    additional_repositories: list[AdditionalRepository] = Field(default_factory=list)
    llm_model: str | None = None
    agent_kind: str = 'openhands'

    metrics: MetricsSnapshot | None = None

    parent_conversation_id: OpenHandsUUID | None = None
    sub_conversation_ids: list[OpenHandsUUID] = Field(default_factory=list)

    public: bool | None = None

    # Tags for conversation metadata (e.g., automation context, skills used)
    tags: dict[str, str] = Field(default_factory=dict)

    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def acp_server(self) -> str | None:
        """Active ACP provider key ('claude-code', 'codex', 'gemini-cli'), else None.

        A typed projection of the ``acpserver`` tag (same as agent-canvas) so
        the conversation UI can resolve a provider brand label without a dedicated
        column. Riding the tag keeps a single source of truth that
        round-trips through the DB ``tags`` column for free. Gated on
        ``agent_kind`` so a stray tag never reports a provider for an OpenHands
        conversation.
        """
        if self.agent_kind != 'acp':
            return None
        return self.tags.get(ACP_SERVER_TAG_KEY)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def repositories(self) -> list[ConversationRepository]:
        """Every repository of the conversation in order, the primary first.

        Read this instead of combining ``selected_repository`` with
        ``additional_repositories``.
        """
        return conversation_repositories(
            self.selected_repository,
            self.selected_branch,
            self.git_provider,
            self.additional_repositories,
            self.tags.get(ARCHIVE_WORKSPACE_PATH_TAG_KEY),
            self.git_provider_id,
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def launched_agent_profile(self) -> LaunchedAgentProfile | None:
        """Provenance of the Agent Profile that launched this conversation, else None.

        A typed projection of the ``agentprofileid`` / ``agentprofilerevision``
        tags (same pattern as ``acp_server``), so it round-trips through the DB
        ``tags`` column for free. Canvas reads exactly
        ``launched_agent_profile { agent_profile_id, revision }``.
        """
        pid = self.tags.get(AGENT_PROFILE_ID_TAG_KEY)
        if not pid:
            return None
        rev_raw = self.tags.get(AGENT_PROFILE_REVISION_TAG_KEY)
        try:
            revision = int(rev_raw) if rev_raw is not None else 0
        except (TypeError, ValueError):
            revision = 0
        try:
            return LaunchedAgentProfile(agent_profile_id=UUID(pid), revision=revision)
        except ValueError:
            # Malformed id tag — surface no provenance rather than 500 the list.
            return None


class AppConversationSortOrder(Enum):
    CREATED_AT = 'CREATED_AT'
    CREATED_AT_DESC = 'CREATED_AT_DESC'
    UPDATED_AT = 'UPDATED_AT'
    UPDATED_AT_DESC = 'UPDATED_AT_DESC'
    TITLE = 'TITLE'
    TITLE_DESC = 'TITLE_DESC'


class AppConversationInfoPage(BaseModel):
    items: list[AppConversationInfo]
    next_page_id: str | None = None


class AppConversation(AppConversationInfo):  # type: ignore
    sandbox_status: SandboxStatus = Field(
        default=SandboxStatus.MISSING,
        description='Current sandbox status. Will be MISSING if the sandbox does not exist.',
    )
    execution_status: ConversationExecutionStatus | None = Field(
        default=None,
        description='Current agent status. Will be None if the sandbox_status is not RUNNING',
    )
    conversation_url: str | None = Field(
        default=None, description='The URL where the conversation may be accessed'
    )
    conversation_ui_url: str | None = Field(
        default=None,
        description='Browser URL that opens the conversation in Agent Canvas',
    )
    session_api_key: str | None = Field(
        default=None, description='The Session Api Key for REST operations.'
    )
    acp_available_models: list[ACPModelInfo] = Field(
        default_factory=list,
        description=(
            'Models the ACP session reported it offers under its credentials. '
            'Empty for OpenHands agents, while the sandbox is not RUNNING, and '
            'until the session has started.'
        ),
    )
    acp_supports_runtime_model_switch: bool = Field(
        default=False,
        description='Whether the ACP session accepts a model switch mid-conversation.',
    )

    # JSON fields for complex data types
    pr_number: list[int] = Field(default_factory=list)
    metrics: MetricsSnapshot | None = Field(default=None)


class AppConversationPage(BaseModel):
    items: list[AppConversation]
    next_page_id: str | None = None


class GitLabBrokerRequest(BaseModel):
    """Opt in to brokered GitLab access for one exact private project (OHE-4328).

    The sandbox then never holds a GitLab credential: its git reaches only
    ``project`` through the GitLab relay, read-only unless ``access`` is
    ``read_write``.
    """

    project: str = Field(
        min_length=3,
        max_length=1024,
        description='The project path with namespace, exactly as GitLab names it.',
    )
    access: Literal['read', 'read_write'] = 'read'


class GitHubBrokerRequest(BaseModel):
    """Broker GitHub.com access to one private repository.

    For an automation (through the brokered automation route), or, in the
    default-off interactive beta, for a new interactive conversation of a
    member who linked the deployment's GitHub App.
    """

    model_config = {'extra': 'forbid'}

    repository: str = Field(min_length=3, max_length=140)
    access: Literal['read', 'read_write'] = 'read'


class BrokeredAutomationStart(BaseModel):
    """Saved GitLab scope supplied by the authenticated Automation service."""

    model_config = {'extra': 'forbid'}

    run_id: UUID
    project_id: int = Field(gt=0)
    host: str = Field(min_length=1, max_length=253)
    provider: Literal['gitlab', 'github'] = 'gitlab'
    app_id: int | None = Field(default=None, gt=0, strict=True)
    installation_id: int | None = Field(default=None, gt=0, strict=True)
    github_repository: str | None = Field(default=None, min_length=3, max_length=140)
    github_access: Literal['read', 'read_write'] | None = None

    @model_validator(mode='after')
    def validate_provider_binding(self) -> 'BrokeredAutomationStart':
        github_scope = (
            self.app_id,
            self.installation_id,
            self.github_repository,
            self.github_access,
        )
        if self.provider == 'github':
            if self.host != 'github.com' or any(
                value is None for value in github_scope
            ):
                raise ValueError(
                    'GitHub brokering requires github.com and a complete App repository scope'
                )
        elif any(value is not None for value in github_scope):
            raise ValueError(
                'GitLab brokering does not take a GitHub App repository scope'
            )
        return self

    @property
    def plugin_path(self) -> str:
        return f'/workspace/.automation/automation-{self.run_id}-finish-required'


class AppConversationStartRequest(OpenHandsModel):
    """Start conversation request object.

    Although a user can go directly to the sandbox and start conversations, they
    would need to manually supply required startup parameters such as LLM key. Starting
    from the app server copies these from the user info.
    """

    sandbox_id: str | None = Field(default=None)
    sandbox_spec_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            'Sandbox spec for this conversation only. Omit to use the default. '
            'Cannot be combined with sandbox_id or parent_conversation_id.'
        ),
    )
    conversation_id: UUID | None = Field(default=None)
    initial_message: SendMessageRequest | None = None
    system_message_suffix: str | None = None
    system_prompt: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Inline system prompt that replaces OpenHands' built-in static system "
            'prompt verbatim for this conversation. Per-conversation dynamic '
            'context (loaded skills, repository context, system_message_suffix, '
            'secrets, current datetime) is still appended, so this composes with '
            'system_message_suffix. When agent_type=plan it replaces the built-in '
            'planning prompt (planning tools and workflow instruction still apply). '
            'Ignored, with a server-side warning, when the launched agent is an '
            'ACP agent, which owns its own system prompt.'
        ),
    )
    disabled_skills: list[str] | None = Field(
        default=None,
        description=(
            'Skill names to exclude from this conversation (e.g. bundled '
            '"Instance" skills that are not needed, to save context tokens). '
            'Unioned with the deny-lists from user settings and the launched '
            'agent profile: a skill disabled at any level stays off. Matched by '
            'exact skill name; unknown names are harmless no-ops.'
        ),
    )
    processors: list[EventCallbackProcessor] | None = Field(default=None)
    max_budget_per_run: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description=(
            'Hard cost ceiling in USD for this conversation, forwarded to the '
            "agent-server's start request. The agent-server checks the "
            "conversation's accumulated LLM cost after each agent step, so a step "
            'can overshoot it; when it is reached the run stops with a '
            '`MaxBudgetReached` error. Accumulated cost does not reset between '
            'runs. Omit or null for no cap. Only supported for OpenHands agents: '
            'an ACP agent launch with a cap is refused, and so is a launch in a '
            'sandbox whose agent-server predates the field (openhands-sdk <1.59.0).'
        ),
    )
    llm_model: str | None = None
    # One-off launch override: run THIS conversation on a saved LLM profile (by
    # name) without activating it, like the in-conversation switch_profile.
    llm_profile: str | None = None
    # One-off launch override: run THIS conversation from a specific Agent
    # Profile (by id) without changing the member's active pointer. When unset,
    # the member's active_agent_profile_id is used.
    agent_profile_id: str | None = None

    # Git parameters
    selected_repository: str | None = None
    selected_branch: str | None = None
    git_provider: ProviderType | None = None
    git_provider_id: int | None = Field(
        default=None,
        description=(
            'The connected git provider (an auth_providers id) to use for the '
            'repository, when the user has connected several providers of the '
            'same type (e.g. two GitLab hosts). Only honored with OAuth v2 login '
            'enabled; ignored otherwise.'
        ),
    )
    additional_repositories: list[AdditionalRepositoryRequest] | None = Field(
        default=None,
        description=(
            'Repositories cloned beside the primary (selected) repository, or '
            'without one, each in its own folder. A repository that fails to '
            'clone is reported on the conversation and does not stop the start '
            'unless require_all is set.'
        ),
    )
    require_all: bool = Field(
        default=False,
        description=(
            'Fail the start when any additional repository cannot be cloned, '
            'instead of starting without it.'
        ),
    )
    brokered_automation: BrokeredAutomationStart | None = None
    github_broker: GitHubBrokerRequest | None = Field(
        default=None,
        description=(
            'Brokered GitHub.com access: the conversation starts in a new '
            'sandbox that reaches only this private repository, through the '
            'relay, and holds no GitHub credential. Automations use the '
            'brokered automation route. An interactive start needs the '
            'interactive beta for its organization, the GitHub account linked '
            'through the GitHub App, and no source conversation, sandbox or '
            'additional repositories; it is refused otherwise.'
        ),
    )

    gitlab_broker: GitLabBrokerRequest | None = Field(
        default=None,
        description=(
            'Brokered GitLab access (beta, interactive only): the conversation '
            'starts in a new sandbox that reaches only this GitLab project, '
            'through the relay, and holds no GitLab credential. Refused unless '
            'the deployment supports it.'
        ),
    )
    suggested_task: SuggestedTask | None = None
    title: str | None = None
    generate_title_on_submit: bool = False
    trigger: ConversationTrigger | None = None
    pr_number: list[int] = Field(default_factory=list)
    parent_conversation_id: OpenHandsUUID | None = None
    source_conversation_id: OpenHandsUUID | None = Field(
        default=None,
        description=(
            'Start a new top-level conversation in the sandbox of this existing '
            'conversation, with its repositories and none of its chat history. '
            'Requires sandbox_workspace. Cannot be combined with sandbox_spec_id '
            'or parent_conversation_id.'
        ),
    )
    sandbox_workspace: SandboxWorkspace | None = Field(
        default=None,
        description=(
            'Where a conversation started with source_conversation_id keeps its '
            "files. 'new' gives it a folder of its own, so its repositories are "
            "checked out separately. 'same' starts it in the folder of the "
            'source conversation and leaves that checkout, its branch and its '
            'uncommitted changes as they are.'
        ),
    )
    agent_type: AgentType = Field(default=AgentType.DEFAULT)

    public: bool | None = None
    observability_metadata: ConversationObservabilityMetadata | None = Field(
        default=None,
        description=(
            'Trace-level metadata to attach to observability backends. Values must '
            'be scalars or homogeneous scalar lists supported by OpenTelemetry.'
        ),
    )
    observability_tags: ConversationObservabilityTags | None = Field(
        default=None,
        description='Tags to attach to the conversation root observability span.',
    )
    observability_span_name: ConversationObservabilitySpanName | None = Field(
        default=None,
        description=(
            'Optional named child span to emit under the conversation root. Use '
            'stable, low-cardinality names because observability backends may use '
            'span names for grouping or signal routing.'
        ),
    )

    # Plugin parameters - for loading remote plugins into the conversation
    plugins: list[PluginSpec] | None = Field(
        default=None,
        description=(
            'List of plugins to load for this conversation. Plugins are loaded '
            'and their skills/MCP config are merged into the agent.'
        ),
    )

    client_tools: list[ClientToolSpec] | None = Field(
        default=None,
        description=(
            'Client-defined tools to register with the runtime agent-server. '
            'These tools are handled by the browser/client over the event stream '
            'instead of by a server-side executor.'
        ),
    )

    @field_validator('client_tools')
    @classmethod
    def _validate_client_tools(
        cls, client_tools: list[ClientToolSpec] | None
    ) -> list[ClientToolSpec] | None:
        if not client_tools:
            return client_tools

        seen_names: set[str] = set()
        for tool in client_tools:
            if tool.name in seen_names:
                raise ValueError(
                    f"Duplicate client tool name '{tool.name}' in one request. "
                    'Client tool names must be unique.'
                )
            seen_names.add(tool.name)

        reserved_names = sorted(seen_names & CLIENT_TOOL_RESERVED_NAMES)
        if reserved_names:
            names = ', '.join(f"'{name}'" for name in reserved_names)
            raise ValueError(
                f'Client tool name collides with a built-in tool: {names}. '
                'Choose a unique client tool name.'
            )

        return client_tools

    @model_validator(mode='after')
    def _validate_additional_repositories(self) -> 'AppConversationStartRequest':
        validate_additional_repositories(
            self.additional_repositories or [],
            self.selected_repository,
            self.git_provider,
        )
        return self

    @model_validator(mode='after')
    def _validate_sandbox_spec_selection(self) -> 'AppConversationStartRequest':
        if self.sandbox_spec_id is None:
            return self
        if self.sandbox_id is not None:
            raise ValueError('sandbox_id and sandbox_spec_id cannot be combined')
        if self.parent_conversation_id is not None:
            raise ValueError(
                'sandbox_spec_id and parent_conversation_id cannot be combined; '
                'child conversations use the sandbox of their parent'
            )
        return self

    @model_validator(mode='after')
    def _validate_source_conversation(self) -> 'AppConversationStartRequest':
        if (self.source_conversation_id is None) != (self.sandbox_workspace is None):
            raise ValueError(
                'source_conversation_id and sandbox_workspace must be set together'
            )
        if self.source_conversation_id is None:
            return self
        if self.sandbox_spec_id is not None:
            raise ValueError(
                'sandbox_spec_id and source_conversation_id cannot be combined; '
                'the conversation uses the sandbox of its source'
            )
        if self.parent_conversation_id is not None:
            raise ValueError(
                'parent_conversation_id and source_conversation_id cannot be combined'
            )
        return self

    # Secrets passed directly via API at conversation start time
    secrets: dict[str, SecretStr] | None = Field(
        default=None,
        description=(
            'Secrets to pass to the conversation. These are merged with any '
            'existing secrets (from database or git providers), with API-provided '
            'secrets taking precedence (overriding any existing secret with the same name). '
            'Keys are secret names (e.g., "MY_API_KEY"), values are the secret values. '
            'Warning: Providing a secret that already exists will silently override it.'
        ),
    )

    tags: ConversationTagsInput | None = Field(
        default=None,
        description=(
            'Key-value tags to store on the conversation. Keys must be lowercase '
            'alphanumeric and values at most 256 characters. Tags are stored on the '
            'app server and can be queried with the tags__contains search filter. '
            'Server-managed tag keys are rejected.'
        ),
    )


class AppConversationUpdateRequest(BaseModel):
    """Request model for updating conversation metadata.

    All fields are optional - only provided fields will be updated.
    """

    title: str | None = None
    public: bool | None = None
    selected_repository: str | None = None
    selected_branch: str | None = None
    git_provider: ProviderType | None = None
    git_provider_id: int | None = None
    tags: ConversationTagsPatch | None = Field(
        default=None,
        description=(
            'Tag changes applied as a merge patch: each key is set to its value and '
            'a null value deletes the key. Keys not mentioned are left untouched. '
            'Keys must be lowercase alphanumeric and values at most 256 characters; '
            'server-managed tag keys are rejected.'
        ),
    )


class AppConversationStartTaskStatus(Enum):
    WORKING = 'WORKING'
    WAITING_FOR_SANDBOX = 'WAITING_FOR_SANDBOX'
    PREPARING_REPOSITORY = 'PREPARING_REPOSITORY'
    RUNNING_SETUP_SCRIPT = 'RUNNING_SETUP_SCRIPT'
    SETTING_UP_GIT_HOOKS = 'SETTING_UP_GIT_HOOKS'
    SETTING_UP_SKILLS = 'SETTING_UP_SKILLS'
    STARTING_CONVERSATION = 'STARTING_CONVERSATION'
    READY = 'READY'
    ERROR = 'ERROR'


class AppConversationStartTaskSortOrder(Enum):
    CREATED_AT = 'CREATED_AT'
    CREATED_AT_DESC = 'CREATED_AT_DESC'
    UPDATED_AT = 'UPDATED_AT'
    UPDATED_AT_DESC = 'UPDATED_AT_DESC'


class AppConversationStartTask(OpenHandsModel):
    """Object describing the start process for an app conversation.

    Because starting an app conversation can be slow (And can involve starting a sandbox),
    we kick off a background task for it. Once the conversation is started, the app_conversation_id
    is populated.
    """

    # In-process callers can handle typed failures; only redacted detail is stored.
    _startup_error: Exception | None = PrivateAttr(default=None)

    id: OpenHandsUUID = Field(default_factory=uuid4)
    created_by_user_id: str | None
    status: AppConversationStartTaskStatus = AppConversationStartTaskStatus.WORKING
    detail: str | None = None
    app_conversation_id: OpenHandsUUID | None = Field(
        default=None, description='The id of the app_conversation, if READY'
    )
    sandbox_id: str | None = Field(
        default=None, description='The id of the sandbox, if READY'
    )
    sandbox_from_warm_pool: bool | None = Field(
        default=None,
        description=(
            'Whether the sandbox this task started was taken from a warm pool '
            'rather than newly created. None when the task reused a sandbox or '
            'the provider does not report it.'
        ),
    )
    sandbox_reuse_fallback: bool | None = Field(
        default=None,
        description=(
            'Set when the launch asked for a new workspace in an existing '
            'sandbox. True when no running sandbox was compatible and a new '
            'one was started; False when it joined one. None when the launch '
            'did not ask to share a sandbox.'
        ),
    )
    agent_server_url: str | None = Field(
        default=None, description='The agent server url, if READY'
    )
    title_generation: ConversationTitleGeneration | None = None
    git_provider_id: int | None = Field(
        default=None,
        description=(
            'The git provider the task started with. Cleared when that provider '
            'is deleted, so it can differ from request.git_provider_id.'
        ),
    )
    request: AppConversationStartRequest
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    # Per-conversation, in-memory only (never serialized/persisted): the
    # short-lived Azure DevOps exchange JWT minted for this conversation. Shared
    # between the credential-helper delivery (written to a file in the sandbox)
    # and the masked-secret registration so both use the exact same value. Unset
    # when the user has no Entra Azure DevOps token.
    _azure_devops_access_token: str | None = PrivateAttr(default=None)
    # Same, for the other git providers: one exchange JWT per provider the user
    # has a token for (keyed by ProviderType value), so the sandbox's git
    # credential helper can fetch the current token for any of that provider's
    # repositories, not only the selected one. Empty when nothing was minted.
    _git_credential_access_tokens: dict[str, str] = PrivateAttr(default_factory=dict)
    # The ``<protocol>://<host>`` contexts whose credential helper the setup
    # flow installed in the sandbox. A clone under one of them leaves the token
    # out of its remote URL, so none lands in ``.git/config`` under the
    # workspace (OHE-3812); every other clone keeps the authenticated URL.
    # Empty until the helpers are set up.
    _git_credential_prefixes: set[str] = PrivateAttr(default_factory=set)
    # Brokered GitLab (OHE-4328), in-memory only: the relay URL of the
    # project, the plain GitLab URL the clone keeps as its remote, and the
    # opaque lease written to the sandbox's memory. All None for a direct start.
    _gitlab_relay_url: str | None = PrivateAttr(default=None)
    _gitlab_relay_clone_url: str | None = PrivateAttr(default=None)
    _gitlab_relay_lease: str | None = PrivateAttr(default=None)
    # Clone results of the request's additional repositories, saved on the
    # conversation once it starts.
    _additional_repositories: list[AdditionalRepository] = PrivateAttr(
        default_factory=list
    )
    # Why the repository's setup script did not complete, given to the agent.
    _setup_script_warning: str | None = PrivateAttr(default=None)


class AppConversationStartTaskPage(OpenHandsModel):
    items: list[AppConversationStartTask]
    next_page_id: str | None = None


class SkillResponse(BaseModel):
    """Response model for skills endpoint."""

    name: str
    type: Literal['repo', 'knowledge', 'agentskills']
    content: str
    triggers: list[str] = []


class HookDefinitionResponse(BaseModel):
    """Response model for a single hook definition."""

    type: str  # 'command' or 'prompt'
    command: str
    timeout: int = 60
    async_: bool = Field(default=False, serialization_alias='async')


class HookMatcherResponse(BaseModel):
    """Response model for a hook matcher."""

    matcher: str  # Pattern: '*', exact match, or regex
    hooks: list[HookDefinitionResponse] = []


class HookEventResponse(BaseModel):
    """Response model for hooks of a specific event type."""

    event_type: str  # e.g., 'stop', 'pre_tool_use', 'post_tool_use'
    matchers: list[HookMatcherResponse] = []


class GetHooksResponse(BaseModel):
    """Response model for hooks endpoint."""

    hooks: list[HookEventResponse] = []


class AppSendMessageRequest(BaseModel):
    """Request to send a follow-up message to a conversation.

    This is used to send messages to an existing conversation via REST API,
    as an alternative to WebSocket communication.
    """

    role: Literal['user'] = Field(
        default='user',
        description='The role of the message sender. Currently only "user" is supported.',
    )
    content: list[TextContent | ImageContent] = Field(
        ...,
        min_length=1,
        description='The message content as a list of text and/or image content blocks.',
    )
    run: bool = Field(
        default=True,
        description='Whether to automatically run the agent after sending the message.',
    )


class AddConversationSecretsRequest(BaseModel):
    """Request to add saved or one-off secrets to a running conversation."""

    secret_names: list[str] = Field(
        default_factory=list,
        description='Names of existing personal or organization secrets to attach.',
    )
    secrets: dict[str, SecretStr | StaticSecret] = Field(
        default_factory=dict,
        description=(
            'One-off secret values to attach only to this conversation. These are '
            'forwarded to the runtime and are not persisted to user settings.'
        ),
    )

    @field_validator('secret_names')
    @classmethod
    def validate_secret_names(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        for value in values:
            validate_env_var_name(value, field_name='secret name')
            if value in seen:
                raise ValueError(f"Duplicate secret name '{value}'")
            seen.add(value)
        return values

    @field_validator('secrets')
    @classmethod
    def validate_custom_secret_names(
        cls, values: dict[str, SecretStr | StaticSecret]
    ) -> dict[str, SecretStr | StaticSecret]:
        for value in values:
            validate_env_var_name(value, field_name='secret name')
        return values

    @model_validator(mode='after')
    def validate_non_empty_and_unique(self) -> 'AddConversationSecretsRequest':
        duplicate = set(self.secret_names) & set(self.secrets)
        if duplicate:
            names = ', '.join(sorted(duplicate))
            raise ValueError(f'Secret specified both by reference and value: {names}')
        if not self.secret_names and not self.secrets:
            raise ValueError('At least one secret name or secret value is required')
        return self


class AddConversationMcpServersRequest(BaseModel):
    """Request to add saved or one-off MCP servers to a running conversation."""

    mcp_server_names: list[str] = Field(
        default_factory=list,
        description='Names of existing personal or organization MCP servers to attach.',
    )
    mcp_servers: dict[str, MCPServer] = Field(
        default_factory=dict,
        description=(
            'One-off MCP server definitions to attach only to this conversation. '
            'These are forwarded to the runtime and are not persisted to settings.'
        ),
    )

    @field_validator('mcp_server_names')
    @classmethod
    def validate_mcp_server_names(cls, values: list[str]) -> list[str]:
        seen: set[str] = set()
        for value in values:
            if not value:
                raise ValueError('MCP server name must not be empty')
            if value in seen:
                raise ValueError(f"Duplicate MCP server name '{value}'")
            seen.add(value)
        return values

    @model_validator(mode='after')
    def validate_non_empty_and_unique(self) -> 'AddConversationMcpServersRequest':
        duplicate = set(self.mcp_server_names) & set(self.mcp_servers)
        if duplicate:
            names = ', '.join(sorted(duplicate))
            raise ValueError(
                f'MCP server specified both by reference and value: {names}'
            )
        if not self.mcp_server_names and not self.mcp_servers:
            raise ValueError(
                'At least one MCP server name or server definition is required'
            )
        return self


class SwitchProfileRequest(BaseModel):
    """Request to switch a running conversation's LLM to a saved profile."""

    profile_name: str = Field(
        ...,
        description='Name of a profile previously saved via /api/v1/settings/profiles.',
        min_length=1,
    )


class SwitchAcpModelRequest(BaseModel):
    """Request to switch a running ACP conversation's model in place."""

    model: str = Field(
        ...,
        description='Model identifier to switch to (must be supported by the provider).',
        min_length=1,
    )


class SwitchAcpEffortRequest(BaseModel):
    """Request to switch an ACP conversation's reasoning effort."""

    effort: str = Field(
        ...,
        description="Effort to switch to (one of the conversation's available efforts).",
        min_length=1,
    )


class AppSendMessageResponse(BaseModel):
    """Response from sending a message to a conversation."""

    success: bool = Field(
        description='Whether the message was successfully sent to the agent.',
    )
    sandbox_status: SandboxStatus = Field(
        description='The current status of the sandbox after the operation.',
    )
    message: str | None = Field(
        default=None,
        description='Optional message with additional details (e.g., if sandbox was resumed).',
    )
