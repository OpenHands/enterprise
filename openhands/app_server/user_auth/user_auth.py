# IMPORTANT: LEGACY V0 CODE - Deprecated since version 1.0.0, scheduled for removal April 1, 2026
# This file is part of the legacy (V0) implementation of OpenHands and will be removed soon as we complete the migration to V1.
# OpenHands V1 uses the Software Agent SDK for the agentic core and runs a new application server. Please refer to:
#   - V1 agentic core (SDK): https://github.com/OpenHands/software-agent-sdk
#   - V1 application server (in this repo): openhands/app_server/
# Unless you are working on deprecation, please avoid extending this legacy file and consult the V1 codepaths above.
# Tag: Legacy-V0
# This module belongs to the old V0 web server. The V1 application server lives under openhands/app_server/.
from __future__ import annotations

from abc import ABC, abstractmethod
from enum import Enum

from fastapi import Request
from pydantic import SecretStr

from openhands.app_server.integrations.provider import (
    PROVIDER_TOKEN_TYPE,
    ProviderHandler,
)
from openhands.app_server.integrations.service_types import ProviderType, UserGitInfo
from openhands.app_server.sandbox.sandbox_models import SandboxInfo
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_store import SecretsStore
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.settings_store import SettingsStore
from openhands.app_server.shared import server_config
from openhands.app_server.user.user_models import GitProviderSelection
from openhands.app_server.utils.import_utils import get_impl


class AuthType(Enum):
    COOKIE = 'cookie'
    BEARER = 'bearer'


class UserAuth(ABC):
    """Abstract base class for user authentication.

    This is an extension point in OpenHands that allows applications to provide their own
    authentication mechanisms. Applications can substitute their own implementation by:
    1. Creating a class that inherits from UserAuth
    2. Implementing all required methods
    3. Setting server_config.user_auth_class to the fully qualified name of the class

    The class is instantiated via get_impl() in openhands.app_server.shared.py.
    """

    _settings: Settings | None
    # Separate memo for the resolved (effective launch) view; a class-level
    # default so subclasses need not declare it.
    _resolved_settings: Settings | None = None

    @abstractmethod
    async def get_user_id(self) -> str | None:
        """Get the unique identifier for the current user"""

    @abstractmethod
    async def get_user_email(self) -> str | None:
        """Get the email for the current user"""

    @abstractmethod
    async def get_access_token(self) -> SecretStr | None:
        """Get the access token for the current user"""

    @abstractmethod
    async def get_provider_tokens(
        self, git_provider_id: int | None = None
    ) -> PROVIDER_TOKEN_TYPE | None:
        """Get the provider tokens for the current user.

        ``git_provider_id`` names one connected git provider (an
        ``auth_providers`` id) whose token replaces the token of its type.
        Implementations that cannot tell connected providers apart ignore it.
        """

    def check_provider_token(self, provider: ProviderType) -> None:
        """Report a known refresh failure for a missing provider token."""
        return None

    async def select_git_provider(
        self, git_provider: ProviderType | None, git_provider_id: int | None
    ) -> GitProviderSelection:
        """Resolve the git provider a request names.

        The default ignores ``git_provider_id``: such an auth layer has one
        token per provider type.
        """
        return GitProviderSelection(git_provider=git_provider)

    async def get_git_access_error(
        self, repository: str, git_provider: ProviderType | None
    ) -> str | None:
        """Why the user cannot reach ``repository`` and how to fix it, when the
        auth layer knows better than the provider's generic error."""
        return None

    @abstractmethod
    async def get_user_settings_store(self) -> SettingsStore:
        """Get the settings store for the current user."""

    async def get_user_settings(
        self,
        *,
        resolve_agent_profile: bool = False,
        override_agent_profile_id: str | None = None,
    ) -> Settings | None:
        """Get the user settings for the current user.

        The default is the PERSISTED settings view (memoized in
        ``_settings``) — what settings round-trips edit and ``store()``
        accepts. ``resolve_agent_profile=True`` returns the *effective*
        launch view (the active Agent Profile resolved into
        ``agent_settings``), memoized separately in ``_resolved_settings``.
        ``override_agent_profile_id`` is a one-off launch override: it
        implies resolution and bypasses both memos in both directions, so a
        later call still gets the ordinary ambient result.
        """
        if override_agent_profile_id is not None:
            settings_store = await self.get_user_settings_store()
            return await settings_store.load(
                resolve_agent_profile=True,
                override_agent_profile_id=override_agent_profile_id,
            )
        if resolve_agent_profile:
            settings = self._resolved_settings
            if settings:
                return settings
            settings_store = await self.get_user_settings_store()
            settings = await settings_store.load(resolve_agent_profile=True)
            self._resolved_settings = settings
            return settings
        settings = self._settings
        if settings:
            return settings
        settings_store = await self.get_user_settings_store()
        settings = await settings_store.load()
        self._settings = settings
        return settings

    def invalidate_user_settings_cache(self) -> None:
        """Discard settings views cached for the current request.

        Callers that mutate settings outside ``UserAuth`` (for example, managed
        LLM key rotation) use this so later launch-stage reads cannot retain a
        credential that was just replaced in storage.
        """
        self._settings = None
        self._resolved_settings = None

    @abstractmethod
    async def get_secrets_store(self) -> SecretsStore:
        """Get secrets store"""

    @abstractmethod
    async def get_secrets(self) -> Secrets | None:
        """Get the user's secrets"""

    def get_auth_type(self) -> AuthType | None:
        return None

    def is_service_account(self) -> bool:
        """Whether the caller is a service account (a non-human member).

        Service accounts authenticate with API keys only and may not use
        account-level routes; see ``reject_service_account``.
        """
        return False

    def allows_sandbox_credentials(self) -> bool:
        """Whether responses may carry a sandbox's session key to the caller.

        The session key is shell access to the sandbox. Enterprise withholds it
        from API keys whose access level does not include that.
        """
        return True

    @abstractmethod
    async def get_mcp_api_key(self) -> str | None:
        """Get an mcp api key for the user"""

    async def get_user_git_info(self) -> UserGitInfo | None:
        """Get git meta for the current user"""
        provider_tokens = await self.get_provider_tokens()
        if not provider_tokens:
            return None

        access_token = await self.get_access_token()
        client = ProviderHandler(
            provider_tokens=provider_tokens, external_auth_token=access_token
        )

        user: UserGitInfo = await client.get_user()
        return user

    @classmethod
    @abstractmethod
    async def get_instance(cls, request: Request) -> UserAuth:
        """Get an instance of UserAuth from the request given"""

    @classmethod
    @abstractmethod
    async def get_for_user(cls, user_id: str) -> UserAuth:
        """Get an instance of UserAuth for the user given"""

    @classmethod
    async def get_for_sandbox(cls, sandbox: SandboxInfo) -> UserAuth:
        """Resolve sandbox credentials; Enterprise overrides this to enforce org binding."""
        if not sandbox.created_by_user_id:
            raise ValueError('Sandbox has no associated user')
        return await cls.get_for_user(sandbox.created_by_user_id)


async def get_user_auth(request: Request) -> UserAuth:
    user_auth: UserAuth | None = getattr(request.state, 'user_auth', None)
    if user_auth:
        return user_auth
    impl_name = server_config.user_auth_class
    impl = get_impl(UserAuth, impl_name)
    user_auth = await impl.get_instance(request)
    if user_auth is None:
        raise ValueError('Failed to get user auth instance')
    request.state.user_auth = user_auth
    return user_auth


async def get_for_user(user_id: str) -> UserAuth:
    impl_name = server_config.user_auth_class
    impl = get_impl(UserAuth, impl_name)
    user_auth = await impl.get_for_user(user_id)
    return user_auth


async def get_for_sandbox(sandbox: SandboxInfo) -> UserAuth:
    impl = get_impl(UserAuth, server_config.user_auth_class)
    return await impl.get_for_sandbox(sandbox)
