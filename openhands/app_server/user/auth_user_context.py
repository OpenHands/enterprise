import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, AsyncGenerator, cast
from uuid import UUID

from fastapi import Request
from pydantic import PrivateAttr, SecretStr

from openhands.app_server.errors import AuthError
from openhands.app_server.integrations.provider import (
    PROVIDER_TOKEN_TYPE,
    GitRepositoryAccessError,
    ProviderHandler,
    ProviderType,
    custom_secret_to_static,
)
from openhands.app_server.integrations.service_types import UserGitInfo
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.settings.provider_connections import ProviderConnections
from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR
from openhands.app_server.user.user_context import (
    UserContext,
    UserContextInjector,
    effective_agent_profile_sandbox_spec_id,
)
from openhands.app_server.user.user_models import NamedOAuthSecrets, UserInfo
from openhands.app_server.user_auth.user_auth import (
    GitProviderSelection,
    UserAuth,
    get_user_auth,
)
from openhands.sdk.secret import SecretSource

USER_AUTH_ATTR = 'user_auth'
_logger = logging.getLogger(__name__)


def is_gitlab_token_secret_name(name: str) -> bool:
    """Whether a custom secret's name is the GitLab provider token's name.

    ``GITLAB_TOKEN`` in any case: the env var GitLab tooling reads, and the
    name the sandbox's secret lookup (including the legacy lower-case form)
    resolves to the GitLab token. A saved secret under it is indistinguishable
    from a GitLab credential, so a context whose GitLab credentials are
    suppressed (OHE-4328) withholds it too. Other names are untouched.
    """
    gitlab_key = ProviderHandler.get_provider_env_key(ProviderType.GITLAB)
    return name.strip().upper() == gitlab_key


def is_broker_withheld_secret_name(name: str) -> bool:
    """Whether a GitLab-restricted sandbox must withhold this credential."""
    return is_gitlab_token_secret_name(name) or name.strip().upper() in {
        'OPENHANDS_API_KEY',
        'MCP_API_KEY',
    }


@dataclass
class AuthUserContext(UserContext):
    """Interface to old user settings service. Eventually we want to migrate
    this to use true database asyncio."""

    user_auth: UserAuth
    _user_info: UserInfo | None = None
    _resolved_user_info: UserInfo | None = None
    _override_user_infos: dict[str, UserInfo] = field(default_factory=dict)
    _provider_handlers: dict[int | None, ProviderHandler] = field(default_factory=dict)
    # OHE-4328: the sandbox this context launches into or restores, once
    # known, and whether that sandbox must receive no GitLab credential
    # (brokered, or in a broker-only org). Set by ``scope_gitlab_credentials``.
    _gitlab_sandbox_id: str | None = None
    _gitlab_suppressed: bool = False
    _github_broker_suppressed: bool = False

    def suppress_github_broker_credentials(self) -> None:
        self._github_broker_suppressed = True
        self._gitlab_suppressed = True
        self._provider_handlers.clear()

    @property
    def github_credentials_suppressed(self) -> bool:
        return self._github_broker_suppressed

    def scope_gitlab_credentials(self, sandbox_id: str, suppressed: bool) -> None:
        """Bind this context's GitLab credential handling to a sandbox.

        Once suppressed, it stays suppressed for the context's lifetime: no
        authenticated GitLab URL, no GitLab token.
        """
        self._gitlab_sandbox_id = sandbox_id
        if suppressed and not self._gitlab_suppressed:
            self._gitlab_suppressed = True
            # Handlers built before now still hold the GitLab token.
            self._provider_handlers.clear()

    @property
    def gitlab_sandbox_id(self) -> str | None:
        return self._gitlab_sandbox_id

    @property
    def gitlab_credentials_suppressed(self) -> bool:
        return self._gitlab_suppressed

    async def get_user_id(self) -> str | None:
        # If you have an auth object here you are logged in. If user_id is None
        # it means we are in OpenHands (OSS mode).
        user_id = await self.user_auth.get_user_id()
        return user_id

    async def get_user_email(self) -> str | None:
        return await self.user_auth.get_user_email()

    @staticmethod
    def _user_info_from_settings(user_id: str | None, settings: Any | None) -> UserInfo:
        if settings is None:
            return UserInfo(id=user_id)
        user_info = UserInfo(
            id=user_id,
            **settings.model_dump(context={'expose_secrets': True}),
        )
        user_info._resolved_view = settings._resolved_view
        return user_info

    async def get_user_info(
        self,
        *,
        resolve_agent_profile: bool = False,
        override_agent_profile_id: str | None = None,
    ) -> UserInfo:
        if override_agent_profile_id is not None:
            cached = self._override_user_infos.get(override_agent_profile_id)
            if cached is not None:
                return cached
            user_id = await self.get_user_id()
            settings = await self.user_auth.get_user_settings(
                resolve_agent_profile=True,
                override_agent_profile_id=override_agent_profile_id,
            )
            override_user_info = self._user_info_from_settings(user_id, settings)
            self._override_user_infos[override_agent_profile_id] = override_user_info
            return override_user_info
        if resolve_agent_profile:
            user_info = self._resolved_user_info
            if user_info is None:
                user_id = await self.get_user_id()
                settings = await self.user_auth.get_user_settings(
                    resolve_agent_profile=True
                )
                user_info = self._user_info_from_settings(user_id, settings)
                self._resolved_user_info = user_info
            return user_info
        user_info = self._user_info
        if user_info is None:
            user_id = await self.get_user_id()
            settings = await self.user_auth.get_user_settings()
            user_info = self._user_info_from_settings(user_id, settings)
            self._user_info = user_info
        return user_info

    def invalidate_user_info_cache(self) -> None:
        """Discard both user views after an out-of-band settings mutation."""
        self._user_info = None
        self._resolved_user_info = None
        self._override_user_infos.clear()
        self.user_auth.invalidate_user_settings_cache()

    async def _get_user_auth_provider_tokens(
        self, git_provider_id: int | None
    ) -> PROVIDER_TOKEN_TYPE | None:
        if self._github_broker_suppressed:
            return None
        if git_provider_id is None:
            provider_tokens = await self.user_auth.get_provider_tokens()
        else:
            provider_tokens = await self.user_auth.get_provider_tokens(git_provider_id)
        if self._gitlab_suppressed and provider_tokens:
            # Every token, handler, env var and authenticated URL this context
            # produces comes from here: without the GitLab token none can
            # carry it, and a GitLab repository fails as an inaccessible one.
            provider_tokens = MappingProxyType(
                {
                    provider: token
                    for provider, token in provider_tokens.items()
                    if provider != ProviderType.GITLAB
                }
            )
        return provider_tokens

    async def select_git_provider(
        self, git_provider: ProviderType | None, git_provider_id: int | None
    ) -> GitProviderSelection:
        return await self.user_auth.select_git_provider(git_provider, git_provider_id)

    async def get_provider_tokens(
        self, as_env_vars: bool = False, git_provider_id: int | None = None
    ) -> PROVIDER_TOKEN_TYPE | dict[str, str] | None:
        """Return provider tokens.

        Args:
            as_env_vars: When True, return a ``dict[str, str]`` mapping env
                var names (e.g. ``GITHUB_TOKEN``) to plain-text token values,
                resolving the latest value at call time.  When False (default),
                return the raw ``dict[ProviderType, ProviderToken]``.
            git_provider_id: The connected provider whose token replaces the
                token of its type.
        """
        provider_tokens = await self._get_user_auth_provider_tokens(git_provider_id)
        if not as_env_vars:
            return provider_tokens
        results: dict[str, str] = {}
        if provider_tokens:
            for provider_type, provider_token in provider_tokens.items():
                env_key = ProviderHandler.get_provider_env_key(provider_type)
                latest_token = None
                if provider_type in (
                    ProviderType.AZURE_DEVOPS,
                    ProviderType.BITBUCKET_DATA_CENTER,
                ):
                    try:
                        latest_token = await self.get_latest_token(
                            provider_type, git_provider_id
                        )
                    except Exception as exc:
                        _logger.warning(
                            'Failed to refresh provider token for %s: %s',
                            provider_type.value,
                            exc,
                        )
                if latest_token:
                    results[env_key] = latest_token
                elif provider_token.token:
                    token_value = provider_token.token.get_secret_value()
                    if token_value:
                        results[env_key] = token_value
        return results

    async def get_provider_handler(
        self, git_provider_id: int | None = None
    ) -> ProviderHandler:
        provider_handler = self._provider_handlers.get(git_provider_id)
        if not provider_handler:
            provider_tokens = await self._get_user_auth_provider_tokens(git_provider_id)
            assert provider_tokens is not None
            if not isinstance(provider_tokens, MappingProxyType):
                provider_tokens = MappingProxyType(provider_tokens)
            auth_provider_ids: dict[ProviderType, int] = {}
            if git_provider_id is not None:
                selection = await self.select_git_provider(None, git_provider_id)
                if (
                    selection.git_provider
                    and selection.git_provider_id is not None
                    and not (
                        self._gitlab_suppressed
                        and selection.git_provider == ProviderType.GITLAB
                    )
                ):
                    auth_provider_ids[selection.git_provider] = (
                        selection.git_provider_id
                    )
            user_id = await self.get_user_id()
            provider_handler = ProviderHandler(
                provider_tokens=provider_tokens,
                external_auth_id=user_id,
                auth_provider_ids=auth_provider_ids,
            )
            self._provider_handlers[git_provider_id] = provider_handler
        return provider_handler

    async def get_authenticated_git_url(
        self,
        repository: str,
        is_optional: bool = False,
        specified_provider: ProviderType | None = None,
        git_provider_id: int | None = None,
    ) -> str:
        provider_handler = await self.get_provider_handler(git_provider_id)
        try:
            return await provider_handler.get_authenticated_git_url(
                repository,
                is_optional=is_optional,
                specified_provider=specified_provider,
            )
        except GitRepositoryAccessError as exc:
            message = await self.user_auth.get_git_access_error(
                repository, specified_provider
            )
            if message is None:
                raise
            raise Exception(message) from exc

    def check_provider_token(self, provider: ProviderType) -> None:
        self.user_auth.check_provider_token(provider)

    async def get_latest_token(
        self, provider_type: ProviderType, git_provider_id: int | None = None
    ) -> str | None:
        if self._gitlab_suppressed and provider_type == ProviderType.GITLAB:
            return None
        provider_handler = await self.get_provider_handler(git_provider_id)
        provider_token = provider_handler.provider_tokens.get(provider_type)
        if provider_token is None:
            self.check_provider_token(provider_type)
            return None
        if provider_token.managed:
            managed_token = provider_token.token
            return managed_token.get_secret_value() if managed_token else None
        service = provider_handler.get_service(provider_type)
        token = await service.get_latest_token()
        if isinstance(token, SecretStr):
            return token.get_secret_value()
        return token

    async def get_secrets(self) -> dict[str, SecretSource]:
        if self._github_broker_suppressed:
            return {}
        results: dict[str, SecretSource] = {}

        # Include custom secrets (includes OPENHANDS_API_KEY in SaaS mode).
        # Each secret carries its scope (personal vs. org-shared) so the agent
        # is told whose identity it is before acting with it.
        secrets = await self.user_auth.get_secrets()
        if secrets:
            for name, custom_secret in secrets.custom_secrets.items():
                if self._gitlab_suppressed and is_broker_withheld_secret_name(name):
                    _logger.info('gitlab_relay:restricted_secret_withheld')
                    continue
                results[name] = custom_secret_to_static(custom_secret)

        return results

    async def get_mcp_api_key(self) -> str | None:
        if self._gitlab_suppressed:
            return None
        return await self.user_auth.get_mcp_api_key()

    async def get_user_git_info(self) -> UserGitInfo | None:
        return await self.user_auth.get_user_git_info()

    async def get_agent_profile_sandbox_spec_id(self) -> str | None:
        return await effective_agent_profile_sandbox_spec_id(self)

    async def get_named_oauth_secrets(
        self, git_provider_id: int | None = None
    ) -> NamedOAuthSecrets | None:
        if self._github_broker_suppressed:
            return None
        get_named_oauth_secrets = getattr(
            self.user_auth, 'get_named_oauth_secrets', None
        )
        if get_named_oauth_secrets is None:
            return None
        if git_provider_id is None:
            named = await cast(
                Callable[[], Awaitable[NamedOAuthSecrets | None]],
                get_named_oauth_secrets,
            )()
        else:
            named = await cast(
                Callable[[int], Awaitable[NamedOAuthSecrets | None]],
                get_named_oauth_secrets,
            )(git_provider_id)
        if named is not None and self._gitlab_suppressed:
            named = await self._without_gitlab_named_secrets(named)
        return named

    async def _without_gitlab_named_secrets(
        self, named: NamedOAuthSecrets
    ) -> NamedOAuthSecrets:
        """``named`` without the secrets of GitLab OAuth providers (OHE-4328)."""
        from server.gitlab_relay.policy import is_gitlab_oauth_provider

        kept = [
            secret
            for secret in named.secrets
            if not await is_gitlab_oauth_provider(secret.oauth_provider_id)
        ]
        return named.model_copy(update={'secrets': kept})

    async def get_named_oauth_secret_value(self, oauth_provider_id: int) -> str | None:
        if self._github_broker_suppressed:
            return None
        get_named_oauth_secret_value = getattr(
            self.user_auth, 'get_named_oauth_secret_value', None
        )
        if get_named_oauth_secret_value is None:
            return None
        if self._gitlab_suppressed:
            from server.gitlab_relay.policy import is_gitlab_oauth_provider

            if await is_gitlab_oauth_provider(oauth_provider_id):
                return None
        return await cast(
            Callable[[int], Awaitable[str | None]], get_named_oauth_secret_value
        )(oauth_provider_id)

    async def get_effective_org_id(self) -> UUID | None:
        get_effective_org_id = getattr(self.user_auth, 'get_effective_org_id', None)
        if get_effective_org_id is None:
            return None
        return await cast(Callable[[], Awaitable[UUID | None]], get_effective_org_id)()

    async def get_provider_connections(self) -> ProviderConnections:
        get_provider_connections = getattr(
            self.user_auth, 'get_provider_connections', None
        )
        if get_provider_connections is None:
            return ProviderConnections()
        return await cast(
            Callable[[], Awaitable[ProviderConnections]], get_provider_connections
        )()


USER_ID_ATTR = 'user_id'


class AuthUserContextInjector(UserContextInjector):
    _user_auth_class: Any = PrivateAttr(default=None)

    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[UserContext, None]:
        user_context = getattr(state, USER_CONTEXT_ATTR, None)
        if user_context is None:
            if request is None:
                raise AuthError()
            user_auth = await get_user_auth(request)
            user_context = AuthUserContext(user_auth=user_auth)
            setattr(state, USER_CONTEXT_ATTR, user_context)

        yield user_context
