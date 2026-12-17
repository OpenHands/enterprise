"""Unit tests for SAAS-specific /api/v1/users endpoints.

Tests:
- SaasUserInfo model with org fields
- get_current_user_saas endpoint with org info
- _get_org_info_from_context helper function
- SDK compatibility fields (llm_model, llm_api_key, llm_base_url, mcp_config)
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest


class TestGitOrganizations:
    @pytest.mark.parametrize('organizations', [[], ['first-org', 'second-org']])
    async def test_azure_organizations_use_authenticated_provider(
        self, monkeypatch, organizations
    ):
        from openhands.app_server.integrations.provider import (
            ProviderHandler,
            ProviderToken,
        )
        from openhands.app_server.integrations.service_types import ProviderType
        from server.routes.users_v1 import get_current_user_git_organizations

        service = MagicMock()
        service.get_installations = AsyncMock(return_value=organizations)
        get_service = MagicMock(return_value=service)
        monkeypatch.setattr(ProviderHandler, 'get_service', get_service)
        context = MagicMock()
        context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.AZURE_DEVOPS: ProviderToken(token='test-azure-token')
            }
        )
        context.get_user_id = AsyncMock(return_value='user-123')

        response = await get_current_user_git_organizations(context)

        assert response.model_dump(mode='json') == {
            'provider': 'azure_devops',
            'organizations': organizations,
        }
        get_service.assert_called_once_with(ProviderType.AZURE_DEVOPS)
        service.get_installations.assert_awaited_once_with()

    async def test_missing_provider_token_is_forbidden(self):
        from fastapi import HTTPException

        from server.routes.users_v1 import get_current_user_git_organizations

        context = MagicMock()
        context.get_provider_tokens = AsyncMock(return_value={})
        with pytest.raises(HTTPException) as exc:
            await get_current_user_git_organizations(context)
        assert exc.value.status_code == 403


class TestSaasUserInfoModel:
    """Test suite for SaasUserInfo model."""

    def test_saas_user_info_with_all_org_fields(self):
        """SaasUserInfo should accept all org-related fields."""
        from server.models.user_models import SaasUserInfo

        user_info = SaasUserInfo(
            id='user-123',
            org_id='org-456',
            org_name='Test Organization',
            role='admin',
            permissions=['read', 'write', 'delete'],
        )

        assert user_info.id == 'user-123'
        assert user_info.org_id == 'org-456'
        assert user_info.org_name == 'Test Organization'
        assert user_info.role == 'admin'
        assert user_info.permissions == ['read', 'write', 'delete']

    def test_saas_user_info_without_org_fields(self):
        """SaasUserInfo should work without org fields (fallback mode)."""
        from server.models.user_models import SaasUserInfo

        user_info = SaasUserInfo(id='user-123')

        assert user_info.id == 'user-123'
        assert user_info.org_id is None
        assert user_info.org_name is None
        assert user_info.role is None
        assert user_info.permissions is None

    def test_saas_user_info_with_partial_org_fields(self):
        """SaasUserInfo should handle partial org fields (e.g., role is None)."""
        from server.models.user_models import SaasUserInfo

        user_info = SaasUserInfo(
            id='user-123',
            org_id='org-456',
            org_name='Test Organization',
            role=None,
            permissions=[],
        )

        assert user_info.org_id == 'org-456'
        assert user_info.org_name == 'Test Organization'
        assert user_info.role is None
        assert user_info.permissions == []

    def test_saas_user_info_model_dump_includes_org_fields(self):
        """SaasUserInfo model_dump should include org fields."""
        from server.models.user_models import SaasUserInfo

        user_info = SaasUserInfo(
            id='user-123',
            org_id='org-456',
            org_name='Test Organization',
            role='member',
            permissions=['read'],
        )

        data = user_info.model_dump()
        assert data['org_id'] == 'org-456'
        assert data['org_name'] == 'Test Organization'
        assert data['role'] == 'member'
        assert data['permissions'] == ['read']

    def test_saas_user_info_extends_base_user_info(self):
        """SaasUserInfo should inherit from UserInfo base class."""
        from openhands.app_server.user.user_models import UserInfo
        from server.models.user_models import SaasUserInfo

        assert issubclass(SaasUserInfo, UserInfo)


class TestGetOrgInfoFromContext:
    """Test suite for _get_org_info_from_context helper function."""

    @pytest.mark.asyncio
    async def test_returns_org_info_from_saas_user_auth(self):
        """Should return org info when context has SaasUserAuth."""
        from openhands.app_server.user.auth_user_context import AuthUserContext
        from server.auth.saas_user_auth import SaasUserAuth
        from server.routes.users_v1 import _get_org_info_from_context

        # Create a SaasUserAuth with mocked get_org_info
        mock_user_auth = MagicMock(spec=SaasUserAuth)
        mock_user_auth.get_org_info = AsyncMock(
            return_value={
                'org_id': 'org-456',
                'org_name': 'Test Organization',
                'role': 'admin',
                'permissions': ['read', 'write'],
            }
        )

        # Create AuthUserContext with the mock
        context = MagicMock(spec=AuthUserContext)
        context.user_auth = mock_user_auth

        org_info = await _get_org_info_from_context(context)

        assert org_info is not None
        assert org_info['org_id'] == 'org-456'
        assert org_info['org_name'] == 'Test Organization'
        assert org_info['role'] == 'admin'
        mock_user_auth.get_org_info.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_none_for_non_auth_user_context(self):
        """Should return None when context is not AuthUserContext."""
        from openhands.app_server.user.user_context import UserContext
        from server.routes.users_v1 import _get_org_info_from_context

        # Create a non-AuthUserContext
        mock_context = MagicMock(spec=UserContext)

        org_info = await _get_org_info_from_context(mock_context)

        assert org_info is None

    @pytest.mark.asyncio
    async def test_returns_none_for_non_saas_user_auth(self):
        """Should return None when user_auth is not SaasUserAuth."""
        from openhands.app_server.user.auth_user_context import AuthUserContext
        from openhands.app_server.user_auth.user_auth import UserAuth
        from server.routes.users_v1 import _get_org_info_from_context

        # Create AuthUserContext with a non-SaasUserAuth
        mock_user_auth = MagicMock(spec=UserAuth)
        mock_context = MagicMock(spec=AuthUserContext)
        mock_context.user_auth = mock_user_auth

        org_info = await _get_org_info_from_context(mock_context)

        assert org_info is None


class TestGetCurrentUserSaasEndpoint:
    """Test suite for get_current_user_saas endpoint."""

    @pytest.fixture
    def mock_user_context(self):
        """Create a mock user context."""
        return AsyncMock()

    @pytest.mark.parametrize('signal', ['1', None, '0'])
    async def test_record_gpc_only_for_affirmative_signal(
        self, mock_user_context, monkeypatch, signal
    ):
        from openhands.app_server.user.user_models import UserInfo
        from server.routes.users_v1 import get_current_user_saas
        from storage.user_store import UserStore

        mock_user_context.get_user_info.return_value = UserInfo(id='user-123')
        record = AsyncMock()
        monkeypatch.setattr(UserStore, 'record_gpc_observed', record)
        await get_current_user_saas(
            user_context=mock_user_context, expose_secrets=False, sec_gpc=signal
        )
        if signal == '1':
            record.assert_awaited_once_with('user-123')
        else:
            record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_endpoint_returns_saas_user_info_with_org_fields(
        self, mock_user_context
    ):
        """Endpoint should return user info with org fields."""
        from unittest.mock import patch

        from fastapi.responses import JSONResponse

        from openhands.app_server.user.user_models import UserInfo
        from server.routes.users_v1 import get_current_user_saas

        # Mock base user info
        base_user_info = UserInfo(id='user-123')
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        # Mock _get_org_info_from_context to return org info
        org_info = {
            'org_id': 'org-456',
            'org_name': 'Test Organization',
            'role': 'member',
            'permissions': ['read', 'write'],
        }

        with patch(
            'server.routes.users_v1._get_org_info_from_context',
            return_value=org_info,
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        assert isinstance(result, JSONResponse)
        data = json.loads(result.body)
        assert data['id'] == 'user-123'
        assert data['org_id'] == 'org-456'
        assert data['org_name'] == 'Test Organization'
        assert data['role'] == 'member'
        assert data['permissions'] == ['read', 'write']

    @pytest.mark.asyncio
    async def test_endpoint_returns_saas_user_info_without_org_fields(
        self, mock_user_context
    ):
        """Endpoint should work when org info is not available."""
        from unittest.mock import patch

        from fastapi.responses import JSONResponse

        from openhands.app_server.user.user_models import UserInfo
        from server.routes.users_v1 import get_current_user_saas

        # Mock base user info
        base_user_info = UserInfo(id='user-123')
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        # Mock _get_org_info_from_context to return None
        with patch(
            'server.routes.users_v1._get_org_info_from_context',
            return_value=None,
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        assert isinstance(result, JSONResponse)
        data = json.loads(result.body)
        assert data['id'] == 'user-123'
        assert data.get('org_id') is None
        assert data.get('org_name') is None
        assert data.get('role') is None
        assert data.get('permissions') is None

    @pytest.mark.asyncio
    async def test_endpoint_raises_401_when_user_info_is_none(self, mock_user_context):
        """Endpoint should raise 401 when user info is None."""
        from fastapi import HTTPException

        from server.routes.users_v1 import get_current_user_saas

        mock_user_context.get_user_info = AsyncMock(return_value=None)

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == 'Not authenticated'


class TestSdkCompatFields:
    """Test suite for flat SDK compatibility fields in the response."""

    @pytest.fixture
    def mock_user_context(self):
        """Create a mock user context."""
        return AsyncMock()

    @pytest.mark.asyncio
    async def test_non_expose_response_contains_llm_model_and_base_url(
        self, mock_user_context
    ):
        """Non-expose response should include llm_model and llm_base_url."""
        from unittest.mock import patch

        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        base_user_info = UserInfo(
            id='user-123',
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model='test-model', base_url='https://test.com')
            ),
        )
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with patch(
            'server.routes.users_v1._get_org_info_from_context',
            return_value=None,
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        data = json.loads(result.body)
        assert data['llm_model'] == 'test-model'
        assert data['llm_base_url'] == 'https://test.com'
        assert 'llm_api_key' not in data

    @pytest.mark.asyncio
    async def test_expose_secrets_response_contains_llm_api_key(
        self, mock_user_context
    ):
        """Expose-secrets response should include llm_api_key."""
        from unittest.mock import patch

        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        base_user_info = UserInfo(
            id='user-123',
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(
                    model='test-model',
                    api_key='sk-test-secret',
                    base_url='https://test.com',
                )
            ),
        )
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with (
            patch(
                'server.routes.users_v1._get_org_info_from_context',
                return_value=None,
            ),
            patch(
                'server.routes.users_v1.validate_session_key_ownership',
                new_callable=AsyncMock,
            ),
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context,
                expose_secrets=True,
                x_session_api_key='session-key',
            )

        data = json.loads(result.body)
        assert data['llm_model'] == 'test-model'
        assert data['llm_api_key'] == 'sk-test-secret'
        assert data['llm_base_url'] == 'https://test.com'

    @pytest.mark.asyncio
    async def test_expose_secrets_is_refused_without_sandbox_access(self):
        """An API key whose access level has no sandbox access gets no secrets."""
        from fastapi import HTTPException
        from pydantic import SecretStr

        from openhands.app_server.user.auth_user_context import AuthUserContext
        from server.auth.saas_user_auth import SaasUserAuth
        from server.routes.users_v1 import get_current_user_saas

        # Arrange
        user_context = AuthUserContext(
            user_auth=SaasUserAuth(
                user_id='user-123',
                refresh_token=SecretStr(''),
                api_key_token_role='read_only',
            )
        )

        # Act
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user_saas(
                user_context=user_context,
                expose_secrets=True,
                x_session_api_key='session-key',
            )

        # Assert
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_expose_secrets_resolves_keyless_profile_with_effective_key(
        self, mock_user_context
    ):
        """Expose-secrets response should overlay a keyless managed profile with.

        the effective settings key and the managed proxy base_url.
        """
        from unittest.mock import patch

        from openhands.app_server.settings.llm_profiles import LLMProfiles
        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.llm.utils.openhands_provider import litellm_call_kwargs
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.constants import LITE_LLM_API_URL
        from server.routes.users_v1 import get_current_user_saas

        # Managed profiles persist a masked placeholder key, which the LLM
        # validator nulls at load — so the masked literal is the faithful
        # arrangement of a stored managed profile.
        base_user_info = UserInfo(
            id='user-123',
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model='openhands/test-model', api_key='sk-effective-key')
            ),
            llm_profiles=LLMProfiles(
                profiles={
                    'opus8': LLM(model='openhands/test-model', api_key='**********')
                }
            ),
        )
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with (
            patch(
                'server.routes.users_v1._get_org_info_from_context',
                return_value=None,
            ),
            patch(
                'server.routes.users_v1.validate_session_key_ownership',
                new_callable=AsyncMock,
            ),
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context,
                expose_secrets=True,
                x_session_api_key='session-key',
            )

        profile = json.loads(result.body)['llm_profiles']['profiles']['opus8']
        assert profile['api_key'] == 'sk-effective-key'
        # The canonical form may drop the SaaS proxy base_url; the SDK fills it.
        call = litellm_call_kwargs(profile['model'], profile['base_url'])
        assert call['api_base'] == LITE_LLM_API_URL

    @pytest.mark.asyncio
    async def test_expose_secrets_keeps_byor_profile_own_key(self, mock_user_context):
        """Expose-secrets response should not overwrite a BYOR profile's own key."""
        from unittest.mock import patch

        from openhands.app_server.settings.llm_profiles import LLMProfiles
        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        base_user_info = UserInfo(
            id='user-123',
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model='openhands/test-model', api_key='sk-effective-key')
            ),
            llm_profiles=LLMProfiles(
                profiles={
                    'byor': LLM(model='anthropic/test-model', api_key='sk-byor-key')
                }
            ),
        )
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with (
            patch(
                'server.routes.users_v1._get_org_info_from_context',
                return_value=None,
            ),
            patch(
                'server.routes.users_v1.validate_session_key_ownership',
                new_callable=AsyncMock,
            ),
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context,
                expose_secrets=True,
                x_session_api_key='session-key',
            )

        profile = json.loads(result.body)['llm_profiles']['profiles']['byor']
        assert profile['api_key'] == 'sk-byor-key'

    @pytest.mark.asyncio
    async def test_expose_secrets_applies_profile_provider_connection(
        self, mock_user_context
    ):
        """The overlay takes the provider connections from the user context
        (the effective org, member-gated) and applies a linked one; a
        profile-pinned automation run builds its LLM from this response. The
        rule itself is tested in ``test_resolve_profile_llm``."""
        from unittest.mock import patch

        from openhands.app_server.settings.llm_profiles import LLMProfiles
        from openhands.app_server.settings.provider_connections import (
            ProviderConnection,
            ProviderConnections,
        )
        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        mock_user_context.get_provider_connections = AsyncMock(
            return_value=ProviderConnections(
                connections={
                    'proxy': ProviderConnection(
                        id='proxy',
                        display_name='Proxy',
                        api_key='sk-connection-key',
                        base_url='https://llm-proxy.example.test',
                    )
                }
            )
        )
        mock_user_context.get_user_info = AsyncMock(
            return_value=UserInfo(
                id='user-123',
                agent_settings=OpenHandsAgentSettings(
                    llm=LLM(model='anthropic/test-model', api_key='sk-effective-key')
                ),
                llm_profiles=LLMProfiles(
                    profiles={
                        'linked': LLM(
                            model='anthropic/test-model',
                            provider_connection_id='proxy',
                        ),
                        'dangling': LLM(
                            model='anthropic/test-model',
                            provider_connection_id='gone',
                        ),
                    }
                ),
            )
        )

        with (
            patch(
                'server.routes.users_v1._get_org_info_from_context',
                return_value={'org_id': 'org-123'},
            ),
            patch(
                'server.routes.users_v1.validate_session_key_ownership',
                new_callable=AsyncMock,
            ),
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context,
                expose_secrets=True,
                x_session_api_key='session-key',
            )

        profiles = json.loads(result.body)['llm_profiles']['profiles']
        assert profiles['linked']['base_url'] == 'https://llm-proxy.example.test'
        assert profiles['linked']['api_key'] == 'sk-connection-key'
        # /me is not strict: one dangling profile must not fail the whole
        # response, and it gets no key rather than the fallback key.
        assert profiles['dangling']['api_key'] is None

    @pytest.mark.asyncio
    async def test_expose_secrets_canonicalizes_profiles_without_an_org(
        self, mock_user_context
    ):
        """Without org info, profiles still resolve as launch does, so the
        response shape does not depend on the org lookup."""
        from unittest.mock import patch

        from openhands.app_server.settings.llm_profiles import LLMProfiles
        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.llm.utils.openhands_provider import (
            OPENHANDS_LLM_PROXY_BASE_URL,
        )
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        mock_user_context.get_user_info = AsyncMock(
            return_value=UserInfo(
                id='user-123',
                agent_settings=OpenHandsAgentSettings(
                    llm=LLM(model='openhands/test-model', api_key='sk-effective-key')
                ),
                llm_profiles=LLMProfiles(
                    profiles={
                        'proxy': LLM(
                            model='litellm_proxy/claude-sonnet-5-5',
                            base_url=OPENHANDS_LLM_PROXY_BASE_URL,
                        )
                    }
                ),
            )
        )

        with (
            patch(
                'server.routes.users_v1._get_org_info_from_context',
                return_value=None,
            ),
            patch(
                'server.routes.users_v1.validate_session_key_ownership',
                new_callable=AsyncMock,
            ),
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context,
                expose_secrets=True,
                x_session_api_key='session-key',
            )

        profile = json.loads(result.body)['llm_profiles']['profiles']['proxy']
        assert profile['model'] == 'openhands/claude-sonnet-5-5'
        assert profile['base_url'] is None
        assert profile['api_key'] == 'sk-effective-key'

    @pytest.mark.asyncio
    async def test_non_expose_response_does_not_resolve_profile_keys(
        self, mock_user_context
    ):
        """Non-expose response should leave profile keys unresolved."""
        from unittest.mock import patch

        from openhands.app_server.settings.llm_profiles import LLMProfiles
        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        base_user_info = UserInfo(
            id='user-123',
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model='openhands/test-model', api_key='sk-effective-key')
            ),
            llm_profiles=LLMProfiles(
                profiles={
                    'opus8': LLM(model='openhands/test-model', api_key='**********')
                }
            ),
        )
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with patch(
            'server.routes.users_v1._get_org_info_from_context',
            return_value=None,
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        profile = json.loads(result.body)['llm_profiles']['profiles']['opus8']
        assert profile.get('api_key') is None

    @pytest.mark.asyncio
    async def test_response_contains_mcp_config_at_top_level(self, mock_user_context):
        """Response should include mcp_config at top level."""
        from unittest.mock import patch

        from openhands.app_server.user.user_models import UserInfo
        from server.routes.users_v1 import get_current_user_saas

        base_user_info = UserInfo(id='user-123')
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with patch(
            'server.routes.users_v1._get_org_info_from_context',
            return_value=None,
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        data = json.loads(result.body)
        assert 'mcp_config' in data

    @pytest.mark.asyncio
    async def test_nested_agent_settings_still_present(self, mock_user_context):
        """Flat fields should not remove the nested agent_settings."""
        from unittest.mock import patch

        from openhands.app_server.user.user_models import UserInfo
        from openhands.sdk.llm import LLM
        from openhands.sdk.settings import OpenHandsAgentSettings
        from server.routes.users_v1 import get_current_user_saas

        base_user_info = UserInfo(
            id='user-123',
            agent_settings=OpenHandsAgentSettings(llm=LLM(model='test-model')),
        )
        mock_user_context.get_user_info = AsyncMock(return_value=base_user_info)

        with patch(
            'server.routes.users_v1._get_org_info_from_context',
            return_value=None,
        ):
            result = await get_current_user_saas(
                user_context=mock_user_context, expose_secrets=False
            )

        data = json.loads(result.body)
        assert 'agent_settings' in data
        assert data['agent_settings']['llm']['model'] == 'test-model'


class TestOverrideUsersEndpoint:
    """Test suite for override_users_me_endpoint function."""

    def test_override_removes_oss_route_and_adds_saas_route(self):
        """override_users_me_endpoint should remove OSS route and add SAAS route."""
        from fastapi import FastAPI

        from server.routes.users_v1 import override_users_me_endpoint

        # Create a minimal app with a mock OSS route
        app = FastAPI()

        @app.get('/api/v1/users/me')
        def mock_oss_endpoint():
            return {'source': 'oss'}

        # Verify OSS route exists
        oss_routes = [
            r for r in app.routes if hasattr(r, 'path') and r.path == '/api/v1/users/me'
        ]
        assert len(oss_routes) == 1
        assert oss_routes[0].endpoint.__name__ == 'mock_oss_endpoint'

        # Apply the override
        override_users_me_endpoint(app)

        # Verify SAAS route exists and OSS route is gone
        saas_routes = [
            r for r in app.routes if hasattr(r, 'path') and r.path == '/api/v1/users/me'
        ]
        assert len(saas_routes) == 1
        assert saas_routes[0].endpoint.__name__ == 'get_current_user_saas'


class TestDisconnectGitProvider:
    """Test suite for DELETE /api/v1/users/git-providers/{provider}."""

    @pytest.fixture
    def mock_user_context(self):
        """Create a mock user context for a signed-in user."""
        context = AsyncMock()
        context.get_user_id = AsyncMock(return_value='user-123')
        return context

    @pytest.mark.asyncio
    async def test_unlinks_the_provider_for_the_current_user(self, mock_user_context):
        """Disconnecting hands the user's Keycloak id and provider to the unlink."""
        from unittest.mock import patch

        from openhands.app_server.integrations.service_types import ProviderType
        from server.routes.users_v1 import disconnect_git_provider

        # Arrange
        with patch('server.routes.users_v1.token_manager') as mock_token_manager:
            mock_token_manager.unlink_idp = AsyncMock()

            # Act
            result = await disconnect_git_provider(
                provider=ProviderType.GITHUB, user_context=mock_user_context
            )

        # Assert
        assert result.status_code == 204
        mock_token_manager.unlink_idp.assert_awaited_once_with(
            'user-123', ProviderType.GITHUB
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize('provider_value', ['enterprise_sso', 'jira', 'jira_dc'])
    async def test_rejects_non_git_providers(self, mock_user_context, provider_value):
        """Login/token-only brands are not git providers, so they can't be disconnected."""
        from unittest.mock import patch

        from fastapi import HTTPException

        from openhands.app_server.integrations.service_types import ProviderType
        from server.routes.users_v1 import disconnect_git_provider

        # Arrange
        with patch('server.routes.users_v1.token_manager') as mock_token_manager:
            mock_token_manager.unlink_idp = AsyncMock()

            # Act / Assert
            with pytest.raises(HTTPException) as exc_info:
                await disconnect_git_provider(
                    provider=ProviderType(provider_value),
                    user_context=mock_user_context,
                )

        assert exc_info.value.status_code == 400
        mock_token_manager.unlink_idp.assert_not_called()
