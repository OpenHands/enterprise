import logging
from abc import ABC, abstractmethod

from fastapi import HTTPException

from openhands.app_server.integrations.provider import (
    PROVIDER_TOKEN_TYPE,
    ProviderHandler,
    ProviderType,
)
from openhands.app_server.integrations.service_types import UserGitInfo
from openhands.app_server.services.injector import Injector
from openhands.app_server.settings.provider_connections import ProviderConnections
from openhands.app_server.user.user_models import (
    GitProviderSelection,
    NamedOAuthSecrets,
    UserInfo,
)
from openhands.sdk.secret import SecretSource
from openhands.sdk.utils.models import DiscriminatedUnionMixin

_logger = logging.getLogger(__name__)


class UserContext(ABC):
    """Service for managing users."""

    # Read methods

    @abstractmethod
    async def get_user_id(self) -> str | None:
        """Get the user id"""

    @abstractmethod
    async def get_user_email(self) -> str | None:
        """Get the email for the current user, if available.

        Returns the user's email address for attribution in observability
        traces (e.g. Laminar). In SaaS/enterprise mode this is typically
        the Keycloak email; in OSS mode or for admin-scoped contexts this
        returns ``None`` so callers can fall back to the internal user id.

        Note: this value is considered PII and may be forwarded to
        third-party observability services. Treat it accordingly when
        adding new callers.
        """

    @abstractmethod
    async def get_user_info(
        self,
        *,
        resolve_agent_profile: bool = False,
        override_agent_profile_id: str | None = None,
    ) -> UserInfo:
        """Get the user info.

        Defaults to the PERSISTED settings view. ``resolve_agent_profile=True``
        opts into the effective launch view (the active Agent Profile resolved
        into ``agent_settings`` — cloud-only concept);
        ``override_agent_profile_id`` is a one-off launch override and implies
        resolution. Implementations without the concept ignore both.
        """

    def invalidate_user_info_cache(self) -> None:  # noqa: B027
        """Discard user/settings views cached for the current request.

        Most contexts do not cache and can use this no-op implementation.
        """
        pass

    @abstractmethod
    async def get_authenticated_git_url(
        self,
        repository: str,
        is_optional: bool = False,
        specified_provider: ProviderType | None = None,
        git_provider_id: int | None = None,
    ) -> str:
        """Get an authenticated git URL for a repository.

        Args:
            repository: Repository name (owner/repo)
            is_optional: If True, logs at debug level instead of error level
                when repository is not found. Use for optional repositories.
            specified_provider: If set, resolve only against this provider
                instead of trying every token in turn. This prevents a
                host-blind resolver from claiming a same-named repository on
                the wrong provider.
            git_provider_id: The connected provider (an ``auth_providers`` id)
                whose token and host to clone with, when the user connected
                several of one type.
        """

    @abstractmethod
    async def get_provider_tokens(
        self, as_env_vars: bool = False, git_provider_id: int | None = None
    ) -> PROVIDER_TOKEN_TYPE | dict[str, str] | None:
        """Get the latest tokens for all provider types.

        Args:
            as_env_vars: When True, return a ``dict[str, str]`` mapping env
                var names (e.g. ``GITHUB_TOKEN``) to plain-text token values.
                When False (default), return the raw provider token mapping.
            git_provider_id: The connected provider whose token replaces the
                token of its type.
        """

    @abstractmethod
    async def get_latest_token(
        self, provider_type: ProviderType, git_provider_id: int | None = None
    ) -> str | None:
        """Get the latest token for the provider type given, or for the
        connected provider ``git_provider_id`` of that type."""

    async def select_git_provider(
        self, git_provider: ProviderType | None, git_provider_id: int | None
    ) -> GitProviderSelection:
        """Resolve the git provider a request names, rejecting an invalid one.

        Contexts that cannot tell connected providers apart ignore the id.
        """
        return GitProviderSelection(git_provider=git_provider)

    @abstractmethod
    async def get_secrets(self) -> dict[str, SecretSource]:
        """Get custom secrets and github provider secrets for the conversation."""

    @abstractmethod
    async def get_mcp_api_key(self) -> str | None:
        """Get an MCP API Key."""

    @abstractmethod
    async def get_user_git_info(self) -> UserGitInfo | None:
        """Get an User Meta"""

    @abstractmethod
    async def get_default_sandbox_spec_id(self) -> str | None:
        """Get the user's preferred default sandbox spec ID, or None to use the global default."""

    async def get_agent_profile_sandbox_spec_id(self) -> str | None:
        """The image of the user's effective Agent Profile, or None.

        Consulted only for a new sandbox started without a launch's resolved
        profile (the public sandbox start endpoint), and only when neither an
        explicit nor a saved personal image chose one. Contexts without Agent
        Profiles have none.
        """
        return None

    async def get_named_oauth_secrets(
        self, git_provider_id: int | None = None
    ) -> NamedOAuthSecrets | None:
        """Conversation secrets named by the OAuth providers the user linked.

        ``git_provider_id`` is the conversation's connected git provider: when
        several linked providers share a secret name, it wins its own name.

        ``None`` means named OAuth secrets are not in use, so provider tokens
        are exposed as ``<PROVIDER_TYPE>_TOKEN`` secrets instead.
        """
        return None

    async def get_named_oauth_secret_value(self, oauth_provider_id: int) -> str | None:
        """The user's current access token for a named OAuth secret's provider."""
        return None

    async def get_provider_connections(self) -> ProviderConnections:
        """The LLM provider connections that the user's linked profiles use.

        Pass them to ``resolve_profile_llm``. Contexts without orgs return none,
        so a linked profile resolves with no key.
        """
        return ProviderConnections()

    def check_provider_token(self, provider: ProviderType) -> None:
        """Report a known refresh failure for a missing provider token."""
        return None

    async def get_provider_handler(
        self, git_provider_id: int | None = None
    ) -> ProviderHandler:
        """Get a ProviderHandler bound to this user's provider tokens.

        With ``git_provider_id``, the token of that connected provider replaces
        the token of its type.

        Not all contexts can build one (e.g. admin-scoped contexts without
        provider tokens). Such contexts leave this unimplemented; callers are
        expected to degrade gracefully when it raises.
        """
        raise NotImplementedError

    async def get_max_concurrent_sandboxes(self, default: int = 10) -> int:
        """Get the user's maximum concurrent sandboxes limit.

        This method returns the effective limit for concurrent sandboxes for the user.
        The resolution order is:
        1. User-specific override (if set)
        2. Organization default (if in enterprise/SaaS mode)
        3. The provided default value (OSS mode fallback)

        Args:
            default: The fallback limit if no user/org-specific limit is set.

        Returns:
            The effective maximum number of concurrent sandboxes allowed.
        """
        return default


class UserContextInjector(DiscriminatedUnionMixin, Injector[UserContext], ABC):
    """Injector for user contexts."""

    pass


async def effective_agent_profile_sandbox_spec_id(
    user_context: UserContext,
) -> str | None:
    """The image of the profile ``user_context``'s launches resolve to.

    An unresolvable profile rejects conversation launches, but a plain sandbox
    start never depended on one, so it falls through to the next image.
    """
    try:
        user_info = await user_context.get_user_info(resolve_agent_profile=True)
    except HTTPException as exc:
        _logger.warning('Agent profile sandbox spec unavailable: %s', exc.status_code)
        return None
    return user_info.active_agent_profile_sandbox_spec_id
