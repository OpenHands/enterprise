import logging
import re
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_spec_models import (
    DEPLOYMENT_AGENT_SERVER_POLICY_KEY,
)
from openhands.app_server.sandbox.sandbox_spec_service import get_agent_server_image
from openhands.app_server.settings.settings_models import (
    MarketplaceRegistration,
    _load_persisted_agent_settings,
    _load_persisted_conversation_settings,
    validate_and_convert_marketplaces,
)
from openhands.app_server.utils.llm import (
    MASKED_API_KEY,
    reject_openhands_api_key_as_llm_key,
    resolve_llm_base_url,
)
from openhands.sdk.settings import (
    AgentSettingsConfig,
    ConversationSettings,
    OpenHandsAgentSettings,
)
from server.constants import LITE_LLM_API_URL, canonicalize_bundled_proxy_llm
from storage.org import Org
from storage.org_member import OrgMember
from storage.role import Role

logger = logging.getLogger(__name__)

MEMBER_PRIVATE_AGENT_KEYS: frozenset[str] = frozenset({'mcp_config'})


class OrgCreationError(Exception):
    """Base exception for organization creation errors."""

    pass


class OrgNameExistsError(OrgCreationError):
    """Raised when an organization name already exists."""

    def __init__(self, name: str):
        self.name = name
        super().__init__(f'Organization with name "{name}" already exists')


class InvalidSandboxSpecError(Exception):
    """Raised when a sandbox spec cannot be used by the organization."""

    def __init__(self, name: str):
        self.name = name
        super().__init__(f'Sandbox spec "{name}" is not available to this organization')


class LiteLLMIntegrationError(OrgCreationError):
    """Raised when LiteLLM integration fails."""

    pass


class OrgDatabaseError(OrgCreationError):
    """Raised when database operations fail."""

    pass


class OrgDeletionError(Exception):
    """Base exception for organization deletion errors."""

    pass


class OrgAuthorizationError(OrgDeletionError):
    """Raised when user is not authorized to delete organization."""

    def __init__(self, message: str = 'Not authorized to delete organization'):
        super().__init__(message)


class OrphanedUserError(OrgDeletionError):
    """Raised when deleting an org would leave OTHER users (not the requester)
    without any organization.

    A user is "orphaned" when their only ``org_member`` row is for the org being
    deleted. The deletion path tolerates *the requester themselves* being orphaned
    (the personal-org self-service case — the requester is consenting to their
    own deletion by calling ``DELETE``), but refuses to silently destroy the
    accounts of other members. In that case it raises this error so the org
    owner can transfer or remove those members first.
    """

    def __init__(self, user_ids: list[str]):
        self.user_ids = user_ids
        super().__init__(
            f'Cannot delete organization: {len(user_ids)} other user(s) '
            'would have no remaining organization'
        )


class OrgNotFoundError(Exception):
    """Raised when organization is not found or user doesn't have access."""

    def __init__(self, org_id: str):
        self.org_id = org_id
        super().__init__(f'Organization with id "{org_id}" not found')


class OrgCreditsResult(BaseModel):
    """Organization credit balance and its availability."""

    credits: float | None = None
    available: bool = False


class OrgConcurrentModificationError(Exception):
    """Raised when a concurrent modification conflict is detected.

    This occurs when optimistic locking detects that the resource was modified
    by another request between when the client read it and when they attempted
    to update it. The client should re-fetch the latest data and retry.

    Note: The compared timestamp is generated and stored server-side; the client
    only echoes back the value it last read, so client/server clock skew does not
    affect conflict detection.
    """

    def __init__(
        self,
        org_id: str,
        expected_version: datetime,
        actual_version: datetime,
    ):
        self.org_id = org_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f'Organization "{org_id}" was modified by another request. '
            f'Expected version: {expected_version.isoformat()}, '
            f'actual version: {actual_version.isoformat()}. '
            'Please refresh and retry.'
        )


class OrgMemberNotFoundError(Exception):
    """Raised when a member is not found in an organization."""

    def __init__(self, org_id: str, user_id: str):
        self.org_id = org_id
        self.user_id = user_id
        super().__init__(f'Member "{user_id}" not found in organization "{org_id}"')


class RoleNotFoundError(Exception):
    """Raised when a role is not found."""

    def __init__(self, role_id: int):
        self.role_id = role_id
        super().__init__(f'Role with id "{role_id}" not found')


class InvalidRoleError(Exception):
    """Raised when an invalid role name is specified."""

    def __init__(self, role_name: str):
        self.role_name = role_name
        super().__init__(f'Invalid role: "{role_name}"')


class InsufficientPermissionError(Exception):
    """Raised when user lacks permission to perform an operation."""

    def __init__(self, message: str = 'Insufficient permission'):
        super().__init__(message)


class CannotModifySelfError(Exception):
    """Raised when user attempts to modify their own membership."""

    def __init__(self, action: str = 'modify'):
        self.action = action
        super().__init__(f'Cannot {action} your own membership')


class LastOwnerError(Exception):
    """Raised when attempting to remove or demote the last owner."""

    def __init__(self, action: str = 'remove'):
        self.action = action
        super().__init__(f'Cannot {action} the last owner of an organization')


class MemberUpdateError(Exception):
    """Raised when member update operation fails."""

    def __init__(self, message: str = 'Failed to update member'):
        super().__init__(message)


class OrgCreate(BaseModel):
    """Request model for creating a new organization."""

    # Required fields
    name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    contact_name: str
    # Usually the creator's own account email. Accounts are not held to
    # ``EmailStr``, which rejects the internal and reserved domains that
    # self-hosted installs use (``admin@corp.local``, ``admin@localhost``).
    contact_email: Annotated[
        str,
        StringConstraints(strip_whitespace=True, pattern=r'^[^@\s]+@[^@\s]+$'),
    ]

    # Optional initial owner: the caller or an existing user. When omitted,
    # the organization is created without members.
    owner_user_id: UUID | None = None


class OrgResponse(BaseModel):
    """Response model for organization."""

    id: str
    name: str
    contact_name: str
    # Nullable in the database (personal workspaces can have none). Always
    # present in the payload; ``OrgCreate`` still requires one on create.
    contact_email: str | None
    conversation_expiration: int | None = None
    remote_runtime_resource_factor: int | None = None
    billing_margin: float | None = None
    enable_proactive_conversation_starters: bool = True
    enable_conversation_usage_detail: bool = False
    enable_shared_conversation_discovery: bool = True
    enable_all_hands_mode: bool = False
    default_sandbox_spec_name: str | None = None
    sandbox_base_container_image: str | None = None
    sandbox_runtime_container_image: str | None = None
    org_version: int = 0
    agent_settings: AgentSettingsConfig = Field(default_factory=OpenHandsAgentSettings)
    conversation_settings: ConversationSettings = Field(
        default_factory=ConversationSettings
    )
    search_api_key: str | None = None
    sandbox_api_key: str | None = None
    max_budget_per_task: float | None = None
    v1_enabled: bool | None = None
    credits: float | None = None
    credits_available: bool = False
    is_personal: bool = False
    is_visible: bool = True

    @classmethod
    def from_org(
        cls,
        org: Org,
        credits: OrgCreditsResult | float | None = None,
        user_id: str | None = None,
        is_visible: bool = True,
    ) -> 'OrgResponse':
        """Create an OrgResponse from an Org entity."""
        if isinstance(credits, OrgCreditsResult):
            credit_balance = credits.credits
            credits_available = credits.available
        else:
            credit_balance = credits
            credits_available = credits is not None

        return cls(
            id=str(org.id),
            name=org.name,
            contact_name=org.contact_name,  # type: ignore[arg-type]
            contact_email=org.contact_email,
            conversation_expiration=org.conversation_expiration,
            remote_runtime_resource_factor=org.remote_runtime_resource_factor,
            billing_margin=org.billing_margin,
            enable_proactive_conversation_starters=org.enable_proactive_conversation_starters
            if org.enable_proactive_conversation_starters is not None
            else True,
            enable_conversation_usage_detail=org.enable_conversation_usage_detail
            is True,
            enable_shared_conversation_discovery=org.enable_shared_conversation_discovery
            is not False,
            enable_all_hands_mode=org.enable_all_hands_mode is True,
            default_sandbox_spec_name=(
                get_agent_server_image()
                if org.default_sandbox_spec_name == DEPLOYMENT_AGENT_SERVER_POLICY_KEY
                else org.default_sandbox_spec_name
            ),
            sandbox_base_container_image=org.sandbox_base_container_image,
            sandbox_runtime_container_image=org.sandbox_runtime_container_image,
            org_version=org.org_version if org.org_version is not None else 0,
            agent_settings=_load_persisted_agent_settings(org.agent_settings),
            conversation_settings=_load_persisted_conversation_settings(
                org.conversation_settings
            ),
            search_api_key=None,
            sandbox_api_key=None,
            max_budget_per_task=org.max_budget_per_task,
            v1_enabled=org.v1_enabled,
            credits=credit_balance,
            credits_available=credits_available,
            is_personal=str(org.id) == user_id if user_id else False,
            is_visible=is_visible,
        )


class OrgPage(BaseModel):
    """Paginated response model for organization list."""

    items: list[OrgResponse]
    next_page_id: str | None = None
    current_org_id: str | None = None
    # Install-wide, not per user: whether unclaimed Git events currently
    # route to the default org.
    default_org_fallback_active: bool = False


class OrgUpdate(BaseModel):
    """Request model for updating an organization.

    ``agent_settings_diff`` and ``conversation_settings_diff`` are sparse diffs
    that are deep-merged into the org row and then validated as full settings
    before persistence.
    """

    name: Annotated[
        str | None,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
    ] = None
    contact_name: str | None = None
    contact_email: EmailStr | None = None
    conversation_expiration: int | None = None
    remote_runtime_resource_factor: int | None = Field(default=None, gt=0)
    billing_margin: float | None = Field(default=None, ge=0, le=1)
    enable_proactive_conversation_starters: bool | None = None
    enable_conversation_usage_detail: StrictBool | None = None
    enable_shared_conversation_discovery: StrictBool | None = None
    enable_all_hands_mode: StrictBool | None = None
    # An empty string clears the default.
    default_sandbox_spec_name: str | None = None
    sandbox_base_container_image: str | None = None
    sandbox_runtime_container_image: str | None = None
    sandbox_api_key: str | None = None
    max_budget_per_task: float | None = Field(default=None, gt=0)
    v1_enabled: bool | None = None
    search_api_key: str | None = None
    llm_api_key: str | None = None
    agent_settings_diff: dict[str, Any] | None = None
    conversation_settings_diff: dict[str, Any] | None = None
    # Organization Defaults > Verification > "Require confirmation". Org-only:
    # never fanned out to member rows (see ``get_member_updates``).
    require_verification_confirmation: StrictBool | None = None

    @model_validator(mode='after')
    def _normalize_settings_diffs(self) -> 'OrgUpdate':
        """Normalize sparse settings diffs before merge/persistence."""
        reject_openhands_api_key_as_llm_key(self.llm_api_key)
        self._normalize_agent_settings_diff()
        self._cleanup_empty_diff('agent_settings_diff', nested_key='llm')
        self._cleanup_empty_diff('conversation_settings_diff')
        return self

    def _normalize_agent_settings_diff(self) -> None:
        """Normalize nested LLM settings inside ``agent_settings_diff``."""
        if self.agent_settings_diff is not None:
            for key in MEMBER_PRIVATE_AGENT_KEYS:
                self.agent_settings_diff.pop(key, None)
        llm_diff = self._get_agent_llm_diff()
        if llm_diff is None:
            return

        self._lift_and_mask_llm_api_key(llm_diff)

    def _get_agent_llm_diff(self) -> dict[str, Any] | None:
        """Return the nested ``llm`` diff when present and dictionary-shaped."""
        if self.agent_settings_diff is None:
            return None
        llm_diff = self.agent_settings_diff.get('llm')
        return llm_diff if isinstance(llm_diff, dict) else None

    def _lift_and_mask_llm_api_key(self, llm_diff: dict[str, Any]) -> None:
        """Lift nested api keys to ``llm_api_key`` and mask the JSON diff."""
        if 'api_key' not in llm_diff:
            return

        nested_key = llm_diff.pop('api_key')
        reject_openhands_api_key_as_llm_key(nested_key)
        if (
            self.llm_api_key is None
            and nested_key is not None
            and nested_key != MASKED_API_KEY
        ):
            self.llm_api_key = nested_key
        if nested_key is not None:
            llm_diff['api_key'] = MASKED_API_KEY

    def resolve_llm_defaults(self, current_settings: dict[str, Any]) -> 'OrgUpdate':
        """Resolve provider defaults against the saved settings before merging."""
        llm_diff = self._get_agent_llm_diff()
        if (
            not llm_diff
            or ('base_url' not in llm_diff and not llm_diff.get('model'))
            or llm_diff.get('base_url') is not None
        ):
            return self

        saved_llm = current_settings.get('llm')
        if not isinstance(saved_llm, dict):
            saved_llm = {}
        model = llm_diff.get('model', saved_llm.get('model'))
        if not model:
            return self
        if llm_diff.get(
            'provider_connection_id', saved_llm.get('provider_connection_id')
        ):
            return self

        # A sparse model edit must preserve a configured gateway. A saved
        # provider default can be recalculated for the new model.
        saved_base_url = saved_llm.get('base_url')
        if (
            'base_url' not in llm_diff
            and isinstance(saved_base_url, str)
            and saved_base_url
        ):
            old_default = resolve_llm_base_url(
                model=saved_llm.get('model'),
                base_url=None,
                managed_proxy_url=LITE_LLM_API_URL,
            )
            if saved_base_url.rstrip('/') != (old_default or '').rstrip('/'):
                return self

        resolved_base_url = resolve_llm_base_url(
            model=model,
            base_url=None,
            managed_proxy_url=LITE_LLM_API_URL,
        )
        # Clear a previously inferred endpoint even when the new model has no
        # known default. Leaving the URL out would retain it during the merge.
        if resolved_base_url is None and ('base_url' in llm_diff or not saved_base_url):
            return self
        return self.model_copy(
            update={
                'agent_settings_diff': {
                    **(self.agent_settings_diff or {}),
                    'llm': {**llm_diff, 'base_url': resolved_base_url},
                },
            }
        )

    def _cleanup_empty_diff(
        self,
        field_name: str,
        nested_key: str | None = None,
    ) -> None:
        """Drop empty nested diffs and collapse empty diff payloads to ``None``."""
        settings_diff = getattr(self, field_name)
        if not isinstance(settings_diff, dict):
            if not settings_diff:
                setattr(self, field_name, None)
            return

        if nested_key is not None and not settings_diff.get(nested_key):
            settings_diff.pop(nested_key, None)
        if not settings_diff:
            setattr(self, field_name, None)

    def updated_fields(self) -> set[str]:
        """Return the public field names explicitly present on the update."""
        return {
            field
            for field in type(self).model_fields
            if getattr(self, field) is not None
        }

    def has_updates(self) -> bool:
        """Check if any public update field is set (not None)."""
        return bool(self.updated_fields())

    def touches_org_defaults(self) -> bool:
        """Whether this update touches shared organization defaults."""
        return bool(
            self.updated_fields()
            & {
                'agent_settings_diff',
                'conversation_settings_diff',
                'search_api_key',
                'llm_api_key',
            }
        )

    def touches_llm_defaults(self) -> bool:
        """Whether this update changes the shared LLM configuration."""
        if self.llm_api_key is not None:
            return True
        return bool(
            isinstance(self.agent_settings_diff, dict)
            and 'llm' in self.agent_settings_diff
        )

    def restricted_fields(self) -> set[str]:
        """Return fields that require elevated org settings permissions."""
        return self.updated_fields() & {
            'enable_conversation_usage_detail',
            'enable_shared_conversation_discovery',
            'enable_all_hands_mode',
            'require_verification_confirmation',
            'default_sandbox_spec_name',
            'agent_settings_diff',
            'conversation_settings_diff',
            'search_api_key',
            'sandbox_api_key',
            'llm_api_key',
        }

    def model_update_dict(self) -> dict[str, Any]:
        """Return JSON-serializable scalar fields for persistence."""
        update = self.model_dump(
            mode='json',
            exclude_none=True,
            exclude={'agent_settings_diff', 'conversation_settings_diff'},
        )
        if update.get('default_sandbox_spec_name') == '':
            update['default_sandbox_spec_name'] = None
        return update

    def apply_to_org(self, org: Org) -> None:
        """Apply non-settings fields directly to the organization model."""
        for key, value in self.model_update_dict().items():
            if hasattr(org, key):
                setattr(org, key, value)

    def get_member_updates(self) -> 'OrgMemberSettingsUpdate | None':
        """Get shared updates that need to be propagated to org members.

        An empty ``llm_api_key`` means the org-wide custom key is being cleared
        (e.g. owner switching to a managed/OpenHands provider). It must not
        land in member rows — ``OrgMember.llm_api_key``'s setter has no
        ``if raw else None`` guard because the column is ``nullable=False``,
        so an empty string would become an encrypted empty blob rather than a
        cleared value. Coerce ``""`` to ``None`` so member rows are untouched.
        """
        member_settings = OrgMemberSettingsUpdate(
            agent_settings_diff=self.agent_settings_diff,
            conversation_settings_diff=self.conversation_settings_diff,
            llm_api_key=SecretStr(self.llm_api_key) if self.llm_api_key else None,
        )
        return member_settings if member_settings.has_updates() else None


class OrgDefaultsSettingsResponse(BaseModel):
    """Response model for organization default settings."""

    agent_settings: AgentSettingsConfig = Field(default_factory=OpenHandsAgentSettings)
    conversation_settings: ConversationSettings = Field(
        default_factory=ConversationSettings
    )
    llm_api_key_set: bool = False
    search_api_key: str | None = None  # Masked in response
    require_verification_confirmation: bool = False

    @staticmethod
    def _mask_key(secret: SecretStr | None) -> str | None:
        """Mask an API key, showing only last 4 characters."""
        if secret is None:
            return None
        raw = secret.get_secret_value()
        if not raw:
            return None
        if len(raw) <= 4:
            return '****'
        return '****' + raw[-4:]

    @classmethod
    def from_org(cls, org: Org) -> 'OrgDefaultsSettingsResponse':
        """Create response from Org entity.

        The SDK now keeps ``openhands/`` as the public/stored provider prefix
        and translates to ``litellm_proxy/`` only at the transport boundary, so
        organization responses should not reverse-map model names. Secret
        values are still stripped before returning the response.
        """
        agent_settings = _load_persisted_agent_settings(org.agent_settings)
        cls._prepare_llm_for_response(agent_settings)
        return cls(
            agent_settings=agent_settings,
            conversation_settings=_load_persisted_conversation_settings(
                org.conversation_settings
            ),
            llm_api_key_set=org.llm_api_key is not None,
            search_api_key=cls._mask_key(org.search_api_key),
            require_verification_confirmation=org.require_verification_confirmation
            is True,
        )

    @staticmethod
    def _prepare_llm_for_response(agent_settings: AgentSettingsConfig) -> None:
        """Strip response-only LLM fields and show bundled-proxy routes by their
        public ``openhands/`` name."""
        if not isinstance(agent_settings, OpenHandsAgentSettings):
            return  # ACP settings have no ``llm``
        llm = agent_settings.llm
        if llm.model:
            llm.model = canonicalize_bundled_proxy_llm(
                {'model': llm.model, 'base_url': llm.base_url}
            )['model']
        if (
            llm.model
            and llm.model.startswith('openhands/')
            and llm.base_url
            and llm.base_url.rstrip('/') == LITE_LLM_API_URL.rstrip('/')
        ):
            llm.base_url = None
        llm.api_key = None


class OrgMemberSettingsUpdate(BaseModel):
    """Shared settings updates that may be propagated to organization members.

    ``llm_api_key`` is typed as ``SecretStr`` so the raw value never ends up
    in logs or ``model_dump(mode='json')`` output by accident — the
    column-backed ``OrgMember.llm_api_key`` setter accepts ``SecretStr``
    directly and unwraps via ``get_secret_value()``.

    ``has_custom_llm_api_key`` propagates through
    ``update_all_members_settings_async`` so an org-defaults save can
    reset every member's "I have a personal BYOR key" flag in one pass —
    managed-mode switches rely on this to stop load-time fallthrough from
    returning stale custom markers.
    """

    agent_settings_diff: dict[str, Any] | None = None
    conversation_settings_diff: dict[str, Any] | None = None
    llm_api_key: SecretStr | None = None
    has_custom_llm_api_key: bool | None = None

    def has_updates(self) -> bool:
        """Check if any field is set (not None)."""
        return any(
            getattr(self, field) is not None for field in type(self).model_fields
        )


class OrgMemberResponse(BaseModel):
    """Response model for a single organization member."""

    user_id: str
    email: str | None
    role_id: int
    role: str
    role_rank: int
    status: str | None


class OrgMemberPage(BaseModel):
    """Paginated response for organization members."""

    items: list[OrgMemberResponse]
    current_page: int = 1
    per_page: int = 10


class ServiceAccountCreate(BaseModel):
    """Request model for creating a service account."""

    name: str = Field(min_length=1, max_length=255)


class ServiceAccountUpdate(BaseModel):
    """Request model for renaming a service account."""

    name: str = Field(min_length=1, max_length=255)


class ServiceAccountResponse(BaseModel):
    """A service account of an organization."""

    id: str
    org_id: str
    name: str
    is_disabled: bool
    role: str
    # The per-user budget override, as in ``OrgBudgetUserOverrideUpdate``:
    # ``monthly_limit`` is the cap, or ``None`` when there is no override or the
    # override is unlimited; ``budget_limit_disabled`` is the override's
    # ``is_disabled`` ("unlimited").
    monthly_limit: float | None = None
    budget_limit_disabled: bool = False


class ServiceAccountSecretUpsert(BaseModel):
    """Request model for setting one personal secret of a service account.

    The value is write-only: no route returns it.
    """

    value: SecretStr
    description: str | None = None


class GitHubAppServiceAccountGitConnection(BaseModel):
    provider: Literal['github']
    app_id: int = Field(gt=0)
    installation_id: int = Field(gt=0)
    private_key: SecretStr = Field(min_length=1, max_length=16384)
    # A GitHub Enterprise Cloud data residency tenant (``TENANT.ghe.com``).
    # Omitted, empty or ``github.com`` means github.com.
    host: str | None = Field(default=None, max_length=2048)


class BitbucketDataCenterServiceAccountGitConnection(BaseModel):
    provider: Literal['bitbucket_data_center']
    host: str = Field(min_length=1, max_length=2048)
    token: SecretStr = Field(min_length=1, max_length=4096)


ServiceAccountGitConnectionUpsert = Annotated[
    GitHubAppServiceAccountGitConnection
    | BitbucketDataCenterServiceAccountGitConnection,
    Field(discriminator='provider'),
]


class ServiceAccountGitConnectionResponse(BaseModel):
    provider: ProviderType
    host: str | None = None
    github_app_id: int | None = None
    github_installation_id: int | None = None


class ServiceAccountPage(BaseModel):
    """Paginated response for the service accounts of an organization."""

    items: list[ServiceAccountResponse]
    next_page_id: str | None = None


class OrgMemberUpdate(BaseModel):
    """Request model for updating an organization member."""

    role: str | None = None  # Role name: 'owner', 'admin', or 'member'


class MeResponse(BaseModel):
    """Response model for the current user's membership in an organization.

    ``agent_settings_diff`` and ``conversation_settings_diff`` carry the
    member-level overrides on top of the organization defaults.
    """

    org_id: str
    user_id: str
    email: str
    role: str
    # The caller's server-defined permissions, so clients can gate UI without
    # re-deriving org-scoped or instance-level role mappings.
    permissions: list[str] = Field(default_factory=list)
    llm_api_key: str
    llm_api_key_for_byor: str | None = None
    agent_settings_diff: dict[str, Any] = Field(default_factory=dict)
    conversation_settings_diff: dict[str, Any] = Field(default_factory=dict)
    status: str | None = None

    @staticmethod
    def _mask_key(secret: str | SecretStr | None) -> str:
        """Mask an API key, showing only last 4 characters."""
        if secret is None:
            return ''
        raw = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
        if not raw:
            return ''
        if len(raw) <= 4:
            return '****'
        return '****' + raw[-4:]

    @classmethod
    def from_org_member(
        cls,
        member: OrgMember,
        role: Role,
        email: str,
        super_role: Role | None = None,
    ) -> 'MeResponse':
        """Create a MeResponse from an OrgMember, Role, and user email."""
        # Imported lazily: a module-level import would cycle
        # (org_models -> authorization -> storage.org_member_store -> org_models).
        from server.auth.authorization import (
            get_role_permissions,
            get_super_role_permissions,
        )

        permission_values = {
            permission.value for permission in get_role_permissions(role.name)
        }
        if super_role is not None:
            permission_values.update(
                permission.value
                for permission in get_super_role_permissions(super_role.name)
            )

        # Only access member.llm_api_key when has_custom_llm_api_key is True
        # to avoid decryption errors when the key is not set
        llm_api_key = (
            cls._mask_key(member.llm_api_key) if member.has_custom_llm_api_key else ''
        )
        return cls(
            org_id=str(member.org_id),
            user_id=str(member.user_id),
            email=email,
            role=role.name,
            permissions=sorted(permission_values),
            llm_api_key=llm_api_key,
            llm_api_key_for_byor=cls._mask_key(member.llm_api_key_for_byor) or None,
            agent_settings_diff=dict(member.agent_settings_diff or {}),
            conversation_settings_diff=dict(member.conversation_settings_diff or {}),
            status=member.status,
        )


class OrgAppSettingsResponse(BaseModel):
    """Response model for organization app settings."""

    enable_proactive_conversation_starters: bool = True
    max_budget_per_task: float | None = None
    registered_marketplaces: list[MarketplaceRegistration] = Field(default_factory=list)
    # Include updated_at in response for optimistic locking
    updated_at: datetime | None = None

    @classmethod
    def from_org(cls, org: Org) -> 'OrgAppSettingsResponse':
        """Create an OrgAppSettingsResponse from an Org entity.

        Args:
            org: The organization entity

        Returns:
            OrgAppSettingsResponse with app settings
        """
        # Get registered_marketplaces from dedicated column
        marketplaces = validate_and_convert_marketplaces(
            org.registered_marketplaces,
            source_name=f"org '{org.name}'",
        )

        return cls(
            enable_proactive_conversation_starters=org.enable_proactive_conversation_starters
            if org.enable_proactive_conversation_starters is not None
            else True,
            max_budget_per_task=org.max_budget_per_task,
            registered_marketplaces=marketplaces,
            updated_at=org.updated_at,
        )


class OrgAppSettingsUpdate(BaseModel):
    """Request model for updating organization app settings.

    ``agent_settings_diff`` is a sparse diff applied to the org-wide
    ``agent_settings`` defaults, so admins/owners can set the harness every
    member starts from. It is admin/owner-only on the route (see
    ``update_org_app_settings``) because those defaults apply to every member.
    """

    enable_proactive_conversation_starters: bool | None = None
    max_budget_per_task: float | None = None
    registered_marketplaces: list[MarketplaceRegistration] | None = None
    agent_settings_diff: dict[str, Any] | None = None
    # Optimistic locking: client echoes back the server-generated updated_at it
    # last read. If it no longer matches the DB, someone else modified the record
    # and a 409 conflict is raised. (Server-generated, so clock skew is irrelevant.)
    last_known_updated_at: datetime | None = None

    @field_validator('max_budget_per_task')
    @classmethod
    def validate_max_budget_per_task(cls, v: float | None) -> float | None:
        if v is not None and v <= 0:
            raise ValueError('max_budget_per_task must be greater than 0')
        return v

    @model_validator(mode='after')
    def _strip_member_private_agent_keys(self) -> 'OrgAppSettingsUpdate':
        """Keep member-private keys out of the org-wide defaults.

        Mirrors ``OrgUpdate._normalize_agent_settings_diff``: an org default
        must never carry one member's ``mcp_config``, or every joiner would
        inherit it from the org row.
        """
        if self.agent_settings_diff is not None:
            for key in MEMBER_PRIVATE_AGENT_KEYS:
                self.agent_settings_diff.pop(key, None)
        return self


VALID_GIT_PROVIDERS = {
    'github',
    'gitlab',
    'bitbucket',
    'bitbucket_data_center',
    'azure_devops',
}


class GitOrgClaimRequest(BaseModel):
    """Request model for claiming a Git organization."""

    provider: str
    git_organization: str

    @field_validator('provider')
    @classmethod
    def validate_provider(cls, v: str) -> str:
        v = v.lower().strip()
        if v not in VALID_GIT_PROVIDERS:
            raise ValueError(
                f'Invalid provider: "{v}". Must be one of: {", ".join(sorted(VALID_GIT_PROVIDERS))}'
            )
        return v

    @field_validator('git_organization')
    @classmethod
    def validate_git_organization(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            raise ValueError('git_organization must not be empty')
        return v


class GitOrgClaimResponse(BaseModel):
    """Response model for a Git organization claim."""

    id: str
    org_id: str
    provider: str
    git_organization: str
    claimed_by: str
    claimed_at: str


class GitOrgAlreadyClaimedError(Exception):
    """Raised when a Git organization is already claimed by another OpenHands org."""

    def __init__(self, provider: str, git_organization: str):
        self.provider = provider
        self.git_organization = git_organization
        super().__init__(
            f'Git organization "{git_organization}" on {provider} is already claimed by another organization'
        )


# How a spend figure was obtained: read from LiteLLM now, served from an earlier
# cached read, or not obtained at all. Shared by every response that reports spend.
SpendStatus = Literal['live', 'stale', 'unavailable']


class OrgMemberFinancialResponse(BaseModel):
    """Financial data for a single organization member."""

    user_id: str
    email: str | None
    # ``human`` or ``service``. A service account has no email.
    account_type: str = 'human'
    lifetime_spend: float | None  # Total amount spent (None = never observed)
    current_budget: float | None  # Remaining budget (None = spend never observed)
    max_budget: float | None  # Total allocated budget (None = unlimited)


class OrgMemberFinancialPage(BaseModel):
    """Paginated response for organization member financial data."""

    items: list[OrgMemberFinancialResponse]
    current_page: int = 1
    per_page: int = 10
    next_page_id: str | None = None
    # Describes the spend read behind this page. A row can still carry a null
    # lifetime_spend under 'live' when the read simply had no entry for that member.
    spend_status: SpendStatus


class OrgBudgetThresholdResponse(BaseModel):
    id: int
    percentage: int
    email_enabled: bool
    slack_enabled: bool


class OrgBudgetThresholdUpdate(BaseModel):
    percentage: int = Field(gt=0, le=100)
    email_enabled: bool = True
    slack_enabled: bool = False


SLACK_CHANNEL_MAX_LENGTH = 80
# Slack channel names are lowercase, so an uppercase value is a channel ID
# (C… public, G… private), which is what Slack's "Copy link" gives.
SLACK_CHANNEL_NAME_PATTERN = re.compile(r'^#?([a-z0-9][a-z0-9_-]*)$')
SLACK_CHANNEL_ID_PATTERN = re.compile(r'^#?([CG][A-Z0-9]{6,})$')

MAX_BUDGET_THRESHOLDS = 10000
LIMIT_REACHED_INSTRUCTIONS_MAX_LENGTH = 1000


class OrgBudgetUserResponse(BaseModel):
    user_id: str
    user_email: str | None = None
    user_name: str | None = None
    account_type: str = 'human'
    current_spend: float | None = None
    monthly_limit: float | None = None
    effective_monthly_limit: float | None = None
    is_disabled: bool = False
    is_override: bool = False


class OrgBudgetUserMutationResponse(OrgBudgetUserResponse):
    reconciliation_state: (
        Literal['inactive', 'pending', 'healthy', 'degraded', 'failed'] | None
    ) = None
    reconciliation_error: str | None = None
    applied_at: datetime | None = None


class OrgMyBudgetResponse(BaseModel):
    """The authenticated member's own budget for the current cycle."""

    enabled: bool
    monthly_limit: float | None = None
    is_disabled: bool = False
    is_override: bool = False
    limit_updated_at: datetime | None = None
    current_spend: float | None = None
    cycle_start_at: datetime | None = None
    cycle_end_at: datetime | None = None
    spend_status: Literal['live', 'stale', 'unavailable'] | None = None
    spend_observed_at: datetime | None = None
    org_monthly_limit: float | None = None
    org_current_spend: float | None = None
    limit_reached_instructions: str | None = None


class OrgBudgetSettingsResponse(BaseModel):
    email_alerts_available: bool
    slack_integration_configured: bool
    slack_workspace_connected: bool
    enabled: bool
    monthly_limit: float | None = None
    litellm_last_sync_at: datetime | None = None
    litellm_last_sync_status: str | None = None
    litellm_last_sync_error: str | None = None
    reconciliation_state: Literal[
        'inactive', 'pending', 'healthy', 'degraded', 'failed'
    ]
    reconciliation_error: str | None = None
    desired_team_max_budget: float | None = None
    applied_team_max_budget: float | None = None
    budget_policy_matches: bool | None = None
    applied_at: datetime | None = None
    applied_policy_observed_at: datetime | None = None

    reset_day: int
    slack_channel: str | None = None
    slack_team_id: str | None = None
    limit_reached_instructions: str | None = None
    default_user_monthly_limit: float | None = None
    cycle_start_at: datetime
    cycle_end_at: datetime
    spend_status: SpendStatus
    spend_observed_at: datetime | None = None
    current_spend: float | None = None
    current_spend_percentage: float | None = None
    unmapped_spend: float | None = None
    unmapped_member_count: int | None = None
    thresholds: list[OrgBudgetThresholdResponse] = Field(default_factory=list)
    users: list[OrgBudgetUserResponse] = Field(default_factory=list)
    users_total: int = 0
    users_page: int = 1
    users_per_page: int = 50


class OrgBudgetSettingsUpdate(BaseModel):
    enabled: bool | None = None
    monthly_limit: float | None = Field(default=None, gt=0)
    reset_day: int | None = None
    default_user_monthly_limit: float | None = Field(default=None, gt=0)
    slack_channel: str | None = None
    slack_team_id: str | None = None
    limit_reached_instructions: str | None = Field(
        default=None, max_length=LIMIT_REACHED_INSTRUCTIONS_MAX_LENGTH
    )
    thresholds: list[OrgBudgetThresholdUpdate] | None = None

    @field_validator('limit_reached_instructions')
    @classmethod
    def _normalize_limit_reached_instructions(cls, value: str | None) -> str | None:
        """Blank text clears the instructions."""
        if value is None:
            return value
        return value.strip() or None

    @field_validator('reset_day')
    @classmethod
    def _validate_reset_day(cls, value: int | None) -> int | None:
        if value is None:
            return value
        if value not in (1, 15):
            raise ValueError('reset_day must be 1 or 15')
        return value

    @field_validator('slack_channel')
    @classmethod
    def _validate_slack_channel(cls, value: str | None) -> str | None:
        """Accept a channel name (``#name`` or ``name``) or a channel ID.

        Names are stored as ``#name`` and IDs without ``#``; both are values
        ``chat.postMessage`` accepts as ``channel``.
        """
        if value is None:
            return value
        value = value.strip()
        if id_match := SLACK_CHANNEL_ID_PATTERN.fullmatch(value):
            return id_match.group(1)
        name_match = SLACK_CHANNEL_NAME_PATTERN.fullmatch(value)
        if not name_match:
            raise ValueError(
                'slack_channel must be a channel name (lowercase letters, numbers, '
                'hyphens, or underscores) or a channel ID such as C0123ABCD'
            )
        name = name_match.group(1)
        if len(name) > SLACK_CHANNEL_MAX_LENGTH:
            raise ValueError(
                f'slack_channel must be {SLACK_CHANNEL_MAX_LENGTH} characters or fewer'
            )
        return f'#{name}'

    @model_validator(mode='after')
    def _validate_thresholds(self) -> 'OrgBudgetSettingsUpdate':
        if not self.thresholds:
            return self
        if len(self.thresholds) > MAX_BUDGET_THRESHOLDS:
            raise ValueError(
                f'thresholds cannot exceed {MAX_BUDGET_THRESHOLDS} entries'
            )
        seen = set()
        for threshold in self.thresholds:
            if threshold.percentage in seen:
                raise ValueError('threshold percentages must be unique')
            seen.add(threshold.percentage)
        return self


class OrgBudgetUserOverrideUpdate(BaseModel):
    monthly_limit: float | None = Field(default=None, gt=0)
    is_disabled: bool = False

    @model_validator(mode='after')
    def _validate_override(self) -> 'OrgBudgetUserOverrideUpdate':
        if self.is_disabled and self.monthly_limit is not None:
            raise ValueError('monthly_limit must be unset when override is disabled')
        if not self.is_disabled and self.monthly_limit is None:
            raise ValueError('monthly_limit is required when override is enabled')
        return self


class OrgConversationResponse(BaseModel):
    """Response model for a single conversation in an organization."""

    id: str  # conversation_id
    title: str | None = None
    llm_model: str | None = None
    agent_kind: str = 'openhands'
    user_id: str  # UUID of user who created the conversation
    user_email: str | None = None  # Email of user who created the conversation
    created_at: datetime | None = None
    updated_at: datetime | None = None
    sandbox_id: str | None = None
    sandbox_status: str | None = None  # STARTING, RUNNING, PAUSED, ERROR, MISSING
    runtime_url: str | None = None  # URL to access the conversation runtime
    execution_status: str | None = (
        None  # Agent execution status (requires agent server call)
    )
    selected_repository: str | None = None
    selected_branch: str | None = None
    git_provider: str | None = None
    trigger: str | None = None
    pr_number: list[int] = Field(default_factory=list)
    pr_merged: bool | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    # Cost and token metrics
    accumulated_cost: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class OrgConversationPage(BaseModel):
    """Paginated response for organization conversations."""

    items: list[OrgConversationResponse]
    total_items: int = 0  # Total count for pagination controls
    page: int = 1  # Current page number
    per_page: int = 100  # Items per page
    total_pages: int = 0  # Total number of pages
    pagination_accurate: bool = (
        True  # False when sandbox_status filter lacks sandbox data
    )


class OrgConversationStats(BaseModel):
    """Aggregated statistics for organization conversations."""

    # Conversation counts
    active_conversations: int = (
        0  # Count of conversations with execution_status='running'
    )
    running_runtimes: int = 0  # Count of distinct sandboxes currently running

    # Completion metrics
    completed_24h: int = 0  # Conversations that finished (terminal status) in last 24h
    completed_7d: int = 0  # Conversations that finished in last 7 days
    completed_30d: int = 0  # Conversations that finished in last 30 days

    # Cost and usage aggregation
    total_cost: float = 0.0  # Sum of accumulated_cost
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0  # Combined token count


class DailyUsageData(BaseModel):
    """Daily usage data for a single day."""

    date: str  # ISO date string (YYYY-MM-DD)
    tokens: int = 0
    conversations: int = 0  # Conversations started


class TeamUsageData(BaseModel):
    """Usage data for a single user/team."""

    user_id: str
    user_email: str | None = None
    user_name: str | None = None
    # ``human`` or ``service``. A service account has no email.
    account_type: str = 'human'
    conversation_count: int = 0
    total_tokens: int = 0
    percentage: float = 0.0


class OrgUserUsageRow(BaseModel):
    """Usage summary for a single user."""

    user_id: str
    user_email: str | None = None
    user_name: str | None = None
    # ``human`` or ``service``. A service account has no email.
    account_type: str = 'human'
    conversation_count: int = 0
    first_conversation_at: datetime | None = None
    last_conversation_at: datetime | None = None
    first_login_at: datetime | None = None
    last_login_at: datetime | None = None
    spend_mtd: float = 0.0
    spend_ytd: float = 0.0
    spend_lifetime: float = 0.0
    budget_monthly_limit: float | None = None
    budget_is_disabled: bool = False
    prs_merged: int | None = None


class OrgUserUsageStats(BaseModel):
    """Detailed usage stats by user for the admin dashboard."""

    items: list[OrgUserUsageRow] = Field(default_factory=list)
    has_more: bool = False


class ModelUsageData(BaseModel):
    """Usage data for a single model."""

    model_name: str
    conversation_count: int = 0
    total_tokens: int = 0
    total_cost: float = 0.0


class AgentUsageData(BaseModel):
    """Usage data for a single agent."""

    agent_name: str
    conversation_count: int = 0
    total_cost: float = 0.0


class OrgUsageStats(BaseModel):
    """Detailed usage statistics for organization dashboard."""

    # Top-level metrics
    active_users: int = 0  # Users with activity in last 7 days
    agent_runs: int = 0  # Conversations started in last 7 days
    usage_conversation_count: int = 0  # Conversations with usage in last 7 days
    total_tokens: int = 0  # Total tokens in last 7 days
    estimated_spend: float = 0.0  # Estimated cost in last 7 days

    # Daily breakdown (last 7 days)
    daily_usage: list[DailyUsageData] = Field(default_factory=list)

    # Team breakdown (by user)
    team_usage: list[TeamUsageData] = Field(default_factory=list)

    # Model breakdown
    model_usage: list[ModelUsageData] = Field(default_factory=list)

    # Agent breakdown
    agent_usage: list[AgentUsageData] = Field(default_factory=list)


class DailySpendData(BaseModel):
    """Spend for a single day."""

    date: str  # ISO date string (YYYY-MM-DD)
    cost: float = 0.0


class MyRecentUsageItem(BaseModel):
    """A recent conversation and what it has cost so far."""

    conversation_id: str
    title: str | None = None
    updated_at: datetime | None = None
    accumulated_cost: float = 0.0


class OrgMyUsageStats(BaseModel):
    """The authenticated member's own usage for a time window."""

    total_spend: float = 0.0
    previous_period_spend: float = 0.0
    daily_spend: list[DailySpendData] = Field(default_factory=list)
    model_usage: list[ModelUsageData] = Field(default_factory=list)
    recent_usage: list[MyRecentUsageItem] = Field(default_factory=list)


class ConversationUsageCounters(BaseModel):
    """Cumulative usage. ``None`` means not observed; ``0`` means observed zero.

    ``reasoning_tokens`` may already be part of ``completion_tokens``.
    """

    model_config = ConfigDict(extra='forbid')

    cost: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None


class ConversationUsageBucket(BaseModel):
    """One disjoint usage bucket of the latest retained stats snapshot."""

    model_config = ConfigDict(extra='forbid')

    usage_id: str | None = None  # None when the stored id is not an identifier
    kind: Literal['main_agent', 'condenser', 'task', 'other']
    task_id: str | None = None
    model: str | None = None
    usage: ConversationUsageCounters


class ConversationTaskCall(BaseModel):
    """One call of the task tool: a sub-agent start or resume."""

    model_config = ConfigDict(extra='forbid')

    task_id: str | None = None
    agent_type: str | None = None
    resumed: bool | None = None  # None when only the result was retained
    status: Literal['running', 'completed', 'error', 'unknown']
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: float | None = None


ConversationUsageGap = Literal[
    'no_stats_snapshot',
    'scan_limit_reached',
    'unknown_counters',
    'totals_ahead_of_snapshot',
    'task_usage_pending',
    'task_usage_missing',
    'task_result_missing',
    'task_calls_outside_history',
    'inconsistent_task_timestamps',
]


class OrgConversationUsageResponse(BaseModel):
    """Allowlisted usage detail of an org conversation; no titles, tags,
    prompts, task descriptions, tool inputs/outputs, URLs or credentials."""

    model_config = ConfigDict(extra='forbid')

    conversation_id: str
    totals: ConversationUsageCounters  # aggregate on the conversation record
    completeness: Literal['full', 'partial', 'totals_only']
    incomplete_reasons: list[ConversationUsageGap] = Field(default_factory=list)
    latest_snapshot_at: datetime | None = None
    buckets: list[ConversationUsageBucket] = Field(default_factory=list)
    task_calls: list[ConversationTaskCall] = Field(default_factory=list)
