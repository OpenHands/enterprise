"""
Unit tests for LiteLlmManager class.
"""

import importlib
import os
import sys
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from openhands.app_server.settings.settings_models import Settings
from server.constants import (
    get_default_litellm_model,
)
from server.verified_models.verified_model_service import VerifiedModelService
from storage.lite_llm_manager import (
    _DEFAULT_FREE_LLM_MODELS,
    FREE_LLM_MODELS,
    LiteLlmManager,
    get_byor_key_alias,
    get_openhands_cloud_key_alias,
    get_org_team_alias,
)
from storage.org import Org
from storage.user_settings import UserSettings


def _agent_value(settings: Settings, key: str):
    """Navigate into settings.agent_settings using a dot-separated key."""
    obj = settings.agent_settings
    for part in key.split('.'):
        obj = getattr(obj, part)
    return obj


def _secret_value(settings: Settings, key: str):
    """Navigate into settings.agent_settings and unwrap SecretStr values."""
    secret = _agent_value(settings, key)
    return secret.get_secret_value() if secret else None


def test_free_llm_models_include_current_default_model():
    """The $0-cost allowlist must track the managed default model.

    When the default model is renamed (e.g. kimi-k3 -> deepseek-v4-flash), a
    free-tier team whose stored allowlist lags the rename starts 403ing on the
    new default. Pinning this coupling in a test makes the rename a two-line
    change instead of a runtime incident (OHE-3155).
    """
    from server.constants import get_default_litellm_model

    default = get_default_litellm_model()
    # The default is exposed as `litellm_proxy/<name>` (or `openhands/<name>`);
    # the allowlist stores bare model names.
    bare_default = default.split('/', 1)[1] if '/' in default else default
    assert bare_default in _DEFAULT_FREE_LLM_MODELS
    assert bare_default in FREE_LLM_MODELS


class TestOrgTeamAlias:
    """Human-readable LiteLLM team_alias derivation."""

    def test_personal_org_labeled_personal_workspace(self):
        # Personal org: org_id == user_id.
        assert get_org_team_alias('user-1', 'ignored', 'user-1') == 'Personal Workspace'

    def test_team_org_uses_display_name(self):
        assert get_org_team_alias('org-2', 'Acme Inc', 'user-1') == 'Acme Inc'

    def test_team_org_without_name_falls_back_to_id_not_uid(self):
        # Never the bare user uid (the old behavior that hid teams).
        assert get_org_team_alias('org-2', None, 'user-1') == 'Organization org-2'

    @pytest.mark.asyncio
    async def test_team_alias_for_org_personal_skips_lookup(self):
        # Personal org short-circuits without touching OrgStore.
        with patch(
            'storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock
        ) as mock_get:
            alias = await LiteLlmManager._team_alias_for_org('user-1', 'user-1')
        assert alias == 'Personal Workspace'
        mock_get.assert_not_called()

    @pytest.mark.asyncio
    async def test_team_alias_for_org_team_resolves_name(self):
        org = MagicMock()
        org.name = 'Acme Inc'
        with patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=org,
        ):
            alias = await LiteLlmManager._team_alias_for_org(
                '11111111-1111-1111-1111-111111111111', 'user-1'
            )
        assert alias == 'Acme Inc'

    @pytest.mark.asyncio
    async def test_team_alias_for_org_lookup_failure_falls_back(self):
        # A lookup failure must not crash team creation.
        with patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            side_effect=RuntimeError('db down'),
        ):
            alias = await LiteLlmManager._team_alias_for_org(
                '11111111-1111-1111-1111-111111111111', 'user-1'
            )
        assert alias == 'Organization 11111111-1111-1111-1111-111111111111'


class TestBudgetFromTeamInfo:
    def test_returns_unknown_without_team_info(self):
        assert LiteLlmManager.get_budget_from_team_info(None, 'user-1', 'org-1') is None

    def test_returns_unknown_for_incomplete_team_info(self):
        assert (
            LiteLlmManager.get_budget_from_team_info({'spend': 12.0}, 'user-1', 'org-1')
            is None
        )

    def test_returns_unknown_for_incomplete_personal_info(self):
        assert (
            LiteLlmManager.get_budget_from_team_info(
                {'spend': 12.0}, 'user-1', 'user-1'
            )
            is None
        )

    def test_preserves_explicit_unlimited_team_budget(self):
        assert LiteLlmManager.get_budget_from_team_info(
            {'spend': 12.0, 'max_budget_in_team': None}, 'user-1', 'org-1'
        ) == (None, 12.0)

    def test_preserves_explicit_unlimited_personal_budget(self):
        assert LiteLlmManager.get_budget_from_team_info(
            {'spend': 12.0, 'litellm_budget_table': None}, 'user-1', 'user-1'
        ) == (None, 12.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'team_info',
        [{'max_budget': None}, {'spend': 12.0}],
    )
    async def test_user_team_info_rejects_partial_team_financial_data(self, team_info):
        mock_http_client = AsyncMock()
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch.object(
                LiteLlmManager,
                '_get_team',
                AsyncMock(
                    return_value={
                        'team_info': team_info,
                        'team_memberships': [{'user_id': 'user-1', 'team_id': 'org-1'}],
                    }
                ),
            ),
        ):
            result = await LiteLlmManager._get_user_team_info(
                mock_http_client, 'user-1', 'org-1'
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_personal_workspace_falls_back_to_team_budget(self):
        """A personal workspace with no membership row reads the team budget.

        LiteLLM only creates a ``team_memberships`` row for members added with a
        per-member budget; teams set up while billing was off have none, so the
        member row falls back to ``members_with_roles`` with no financial data.
        """
        mock_http_client = AsyncMock()
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch.object(
                LiteLlmManager,
                '_get_team',
                AsyncMock(
                    return_value={
                        'team_memberships': [],
                        'team_info': {
                            'max_budget': 10.0,
                            'spend': 4.0,
                            'members_with_roles': [
                                {'user_id': 'default_user_id', 'role': 'admin'},
                                {'user_id': 'user-1', 'role': 'user'},
                            ],
                        },
                    }
                ),
            ),
        ):
            result = await LiteLlmManager._get_user_team_info(
                mock_http_client, 'user-1', 'user-1'
            )

        assert LiteLlmManager.get_budget_from_team_info(result, 'user-1', 'user-1') == (
            10.0,
            4.0,
        )

    @pytest.mark.asyncio
    async def test_personal_workspace_keeps_membership_row_budget(self):
        """An existing membership row still wins over the team budget."""
        mock_http_client = AsyncMock()
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch.object(
                LiteLlmManager,
                '_get_team',
                AsyncMock(
                    return_value={
                        'team_memberships': [
                            {
                                'user_id': 'user-1',
                                'team_id': 'user-1',
                                'spend': 1.0,
                                'litellm_budget_table': {'max_budget': 25.0},
                            }
                        ],
                        'team_info': {'max_budget': 10.0, 'spend': 4.0},
                    }
                ),
            ),
        ):
            result = await LiteLlmManager._get_user_team_info(
                mock_http_client, 'user-1', 'user-1'
            )

        assert LiteLlmManager.get_budget_from_team_info(result, 'user-1', 'user-1') == (
            25.0,
            1.0,
        )

    @pytest.mark.asyncio
    async def test_personal_workspace_rejects_partial_team_financial_data(self):
        """Missing team financials still yield unknown, not a bogus balance."""
        mock_http_client = AsyncMock()
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch.object(
                LiteLlmManager,
                '_get_team',
                AsyncMock(
                    return_value={
                        'team_memberships': [],
                        'team_info': {
                            'spend': 4.0,
                            'members_with_roles': [{'user_id': 'user-1'}],
                        },
                    }
                ),
            ),
        ):
            result = await LiteLlmManager._get_user_team_info(
                mock_http_client, 'user-1', 'user-1'
            )

        assert result is None


class TestDefaultInitialBudget:
    """Test cases for DEFAULT_INITIAL_BUDGET configuration."""

    @pytest.fixture(autouse=True)
    def restore_module_state(self):
        """Ensure module is properly restored after each test."""
        # Save original module if it exists
        original_module = sys.modules.get('storage.lite_llm_manager')

        yield

        # Restore module state after each test
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        # Clear the env vars
        os.environ.pop('DEFAULT_INITIAL_BUDGET', None)
        os.environ.pop('ENABLE_BILLING', None)

        # Restore original module or reimport fresh
        if original_module is not None:
            sys.modules['storage.lite_llm_manager'] = original_module
        else:
            importlib.import_module('storage.lite_llm_manager')

    def test_default_initial_budget_none_when_billing_disabled(self):
        """Test that DEFAULT_INITIAL_BUDGET is None when billing is disabled."""
        # Temporarily remove the module so we can reimport with different env vars
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        # Ensure billing is disabled (default) and reimport
        os.environ.pop('ENABLE_BILLING', None)
        os.environ.pop('DEFAULT_INITIAL_BUDGET', None)
        module = importlib.import_module('storage.lite_llm_manager')
        assert module.DEFAULT_INITIAL_BUDGET is None

    def test_default_initial_budget_defaults_to_zero_when_billing_enabled(self):
        """Test that DEFAULT_INITIAL_BUDGET defaults to 0.0 when billing is enabled."""
        # Temporarily remove the module so we can reimport with different env vars
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        # Enable billing and reimport
        os.environ['ENABLE_BILLING'] = 'true'
        os.environ.pop('DEFAULT_INITIAL_BUDGET', None)
        module = importlib.import_module('storage.lite_llm_manager')
        assert module.DEFAULT_INITIAL_BUDGET == 0.0

    def test_default_initial_budget_uses_env_var_when_billing_enabled(self):
        """Test that DEFAULT_INITIAL_BUDGET uses value from environment variable when billing enabled."""
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        os.environ['ENABLE_BILLING'] = 'true'
        os.environ['DEFAULT_INITIAL_BUDGET'] = '100.0'
        module = importlib.import_module('storage.lite_llm_manager')
        assert module.DEFAULT_INITIAL_BUDGET == 100.0

    def test_default_initial_budget_ignores_env_var_when_billing_disabled(self):
        """Test that DEFAULT_INITIAL_BUDGET returns None when billing disabled, ignoring env var."""
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        os.environ.pop('ENABLE_BILLING', None)  # billing disabled by default
        os.environ['DEFAULT_INITIAL_BUDGET'] = '100.0'
        module = importlib.import_module('storage.lite_llm_manager')
        assert module.DEFAULT_INITIAL_BUDGET is None

    def test_default_initial_budget_rejects_invalid_value(self):
        """Test that DEFAULT_INITIAL_BUDGET raises ValueError for invalid values."""
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        os.environ['ENABLE_BILLING'] = 'true'
        os.environ['DEFAULT_INITIAL_BUDGET'] = 'abc'
        with pytest.raises(ValueError) as exc_info:
            importlib.import_module('storage.lite_llm_manager')
        assert 'Invalid DEFAULT_INITIAL_BUDGET' in str(exc_info.value)

    def test_default_initial_budget_rejects_negative_value(self):
        """Test that DEFAULT_INITIAL_BUDGET raises ValueError for negative values."""
        if 'storage.lite_llm_manager' in sys.modules:
            del sys.modules['storage.lite_llm_manager']

        os.environ['ENABLE_BILLING'] = 'true'
        os.environ['DEFAULT_INITIAL_BUDGET'] = '-10.0'
        with pytest.raises(ValueError) as exc_info:
            importlib.import_module('storage.lite_llm_manager')
        assert 'must be non-negative' in str(exc_info.value)


class TestIsBillingEnabled:
    """Runtime resolution of the ENABLE_BILLING default flag.

    Delegates to the feature flag service's fault-tolerant ``resolve``; only
    an import failure (OSS installs without the enterprise package) falls
    back to the import-time env snapshot (``ENABLE_BILLING`` module constant).
    """

    @pytest.mark.asyncio
    async def test_passes_through_resolve_true(self):
        from storage import lite_llm_manager as module

        with patch(
            'server.services.feature_flag_service.feature_flag_service.resolve',
            new_callable=AsyncMock,
            return_value=True,
        ):
            assert await module._is_billing_enabled() is True

    @pytest.mark.asyncio
    async def test_passes_through_resolve_false(self):
        from storage import lite_llm_manager as module

        with patch(
            'server.services.feature_flag_service.feature_flag_service.resolve',
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await module._is_billing_enabled() is False

    @pytest.mark.asyncio
    async def test_falls_back_to_env_snapshot_on_import_error(self):
        from storage import lite_llm_manager as module

        with (
            patch(
                'builtins.__import__',
                side_effect=ImportError('no enterprise service'),
            ),
            patch.object(module, 'ENABLE_BILLING', True),
        ):
            assert await module._is_billing_enabled() is True

    @pytest.mark.asyncio
    async def test_env_snapshot_false_on_import_error(self):
        from storage import lite_llm_manager as module

        with (
            patch(
                'builtins.__import__',
                side_effect=ImportError('no enterprise service'),
            ),
            patch.object(module, 'ENABLE_BILLING', False),
        ):
            assert await module._is_billing_enabled() is False


class TestIsLitellmEnabled:
    """``is_litellm_enabled`` reflects the ``ENABLE_LEGACY_LITELLM`` env var only."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('value', [True, False])
    async def test_returns_env_value(self, value):
        from storage import lite_llm_manager as module

        with patch.object(module, 'ENABLE_LEGACY_LITELLM', value):
            assert await module.is_litellm_enabled() is value

    @pytest.mark.asyncio
    async def test_ignores_database_flag(self):
        from storage import lite_llm_manager as module

        with (
            patch.object(module, 'ENABLE_LEGACY_LITELLM', True),
            patch(
                'server.services.feature_flag_service.feature_flag_service.resolve',
                new_callable=AsyncMock,
                return_value=False,
            ) as resolve,
        ):
            assert await module.is_litellm_enabled() is True
        resolve.assert_not_called()


class TestLitellmDisabledNeverContactsGateway:
    """With ENABLE_LEGACY_LITELLM off, LiteLlmManager must never hit the network.

    Each case patches ``is_litellm_enabled`` to False and asserts both the
    method's safe-fallback return value and that no ``httpx.AsyncClient``
    was constructed (the sole means these methods reach the network).
    """

    @pytest.fixture(autouse=True)
    def _disable_litellm(self):
        with patch(
            'storage.lite_llm_manager.is_litellm_enabled',
            new_callable=AsyncMock,
            return_value=False,
        ):
            yield

    @pytest.fixture
    def _no_network(self):
        with patch('storage.lite_llm_manager.httpx.AsyncClient') as mock_client:
            yield mock_client

    @pytest.mark.asyncio
    async def test_create_entries_provisions_user_without_litellm(self, _no_network):
        """New-user provisioning must succeed without a LiteLLM user/team/key."""
        settings = Settings(language='en')
        result = await LiteLlmManager.create_entries(
            'test-org-id', 'test-user-id', settings, create_user=True
        )
        assert result is settings
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_verify_key_is_inconclusive_not_a_failure(self, _no_network):
        assert await LiteLlmManager.verify_key('some-key', 'test-user-id') is True
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_user_team_info_returns_none(self, _no_network):
        assert (
            await LiteLlmManager.get_user_team_info('test-user-id', 'test-org-id')
            is None
        )
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_team_members_financial_data_returns_empty(self, _no_network):
        assert await LiteLlmManager.get_team_members_financial_data('test-org-id') == {}
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_remove_user_from_team_is_a_noop(self, _no_network):
        await LiteLlmManager.remove_user_from_team('test-user-id', 'test-org-id')
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_team_is_a_noop(self, _no_network):
        await LiteLlmManager.delete_team('test-org-id')
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_ensure_free_team_models_returns_false(self, _no_network):
        assert await LiteLlmManager.ensure_free_team_models('test-org-id') is False
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_free_model_allowlists_is_a_noop(self, _no_network):
        await LiteLlmManager.sync_free_model_allowlists(db_session=MagicMock())
        _no_network.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'call',
        [
            lambda: LiteLlmManager.set_team_blocked('test-org-id', True),
            lambda: LiteLlmManager.block_team('test-org-id'),
        ],
        ids=['set_team_blocked', 'block_team'],
    )
    async def test_team_block_methods_are_noops_when_configured(
        self, _no_network, call
    ):
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm'),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'sk-test'),
        ):
            assert await call() is None
        _no_network.assert_not_called()


class TestLiteLlmManager:
    """Test cases for LiteLlmManager class."""

    @pytest.fixture
    def mock_settings(self):
        """Create a mock Settings object."""
        settings = Settings()
        settings.update(
            {
                'agent_settings_diff': {
                    'agent': 'TestAgent',
                    'llm': {
                        'model': 'test-model',
                        'api_key': 'test-key',
                        'base_url': 'http://test.com',
                    },
                },
            }
        )
        return settings

    @pytest.fixture
    def mock_user_settings(self):
        """Create a mock UserSettings object."""
        user_settings = UserSettings()
        user_settings.agent_settings = {
            'agent': 'TestAgent',
            'llm': {
                'model': 'test-model',
                'base_url': 'http://test.com',
                'api_key': 'test-key',
            },
        }
        user_settings.llm_api_key = SecretStr('test-key')
        user_settings.user_version = 4  # Set version to avoid None comparison
        return user_settings

    @pytest.fixture
    def mock_http_client(self):
        """Create a mock HTTP client."""
        client = AsyncMock(spec=httpx.AsyncClient)
        return client

    @pytest.fixture
    def mock_response(self):
        """Create a mock HTTP response."""
        response = MagicMock()
        response.is_success = True
        response.status_code = 200
        response.text = 'Success'
        response.json.return_value = {'key': 'test-api-key'}
        response.raise_for_status = MagicMock()
        return response

    @pytest.fixture
    def mock_team_response(self):
        """Create a mock team response."""
        response = MagicMock()
        response.is_success = True
        response.status_code = 200
        response.json.return_value = {
            'team_memberships': [
                {
                    'user_id': 'test-user-id',
                    'team_id': 'test-org-id',
                    'max_budget': 100.0,
                }
            ]
        }
        response.raise_for_status = MagicMock()
        return response

    @pytest.fixture
    def mock_user_response(self):
        """Create a mock user response."""
        response = MagicMock()
        response.is_success = True
        response.status_code = 200
        response.json.return_value = {
            'max_budget': 50.0,
            'spend': 10.0,
        }
        response.raise_for_status = MagicMock()
        return response

    @pytest.fixture
    def mock_key_info_response(self):
        """Create a mock key info response."""
        response = MagicMock()
        response.is_success = True
        response.status_code = 200
        response.json.return_value = {
            'info': {
                'max_budget': 100.0,
                'spend': 25.0,
            }
        }
        response.raise_for_status = MagicMock()
        return response

    @pytest.mark.asyncio
    async def test_create_entries_missing_config(self, mock_settings):
        """Test create_entries when LiteLLM config is missing."""
        with patch.dict(os.environ, {'LITE_LLM_API_KEY': '', 'LITE_LLM_API_URL': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
                with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                    result = await LiteLlmManager.create_entries(
                        'test-org-id', 'test-user-id', mock_settings, create_user=True
                    )
                    assert result is None

    @pytest.mark.asyncio
    async def test_create_entries_direct_defaults_skip_litellm(self, mock_settings):
        """Test direct LLM defaults without provisioning LiteLLM users or keys."""
        with (
            patch(
                'storage.lite_llm_manager.should_use_direct_llm_defaults',
                return_value=True,
            ),
            patch(
                'storage.lite_llm_manager.get_default_llm_model',
                return_value='openai/anthropic/claude-sonnet',
            ),
            patch(
                'storage.lite_llm_manager.get_default_llm_base_url',
                return_value='https://bifrost.example.com/openai/v1',
            ),
            patch(
                'storage.lite_llm_manager.get_default_llm_api_key',
                return_value='sk-bf-shared-smoke-test',
            ),
            patch('httpx.AsyncClient') as mock_client_class,
        ):
            result = await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=True
            )

            assert result is not None
            assert _agent_value(result, 'agent') == 'CodeActAgent'
            assert _agent_value(result, 'llm.model') == 'openai/anthropic/claude-sonnet'
            assert (
                _agent_value(result, 'llm.base_url')
                == 'https://bifrost.example.com/openai/v1'
            )
            assert _secret_value(result, 'llm.api_key') == 'sk-bf-shared-smoke-test'
            mock_client_class.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_entries_local_deployment(self, mock_settings):
        """Test create_entries in local deployment mode."""
        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': '1'}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    result = await LiteLlmManager.create_entries(
                        'test-org-id', 'test-user-id', mock_settings, create_user=True
                    )

                    assert result is not None
                    assert _agent_value(result, 'agent') == 'CodeActAgent'
                    assert (
                        _agent_value(result, 'llm.model') == get_default_litellm_model()
                    )
                    assert _secret_value(result, 'llm.api_key') == 'test-key'
                    assert _agent_value(result, 'llm.base_url') == 'http://test.com'

    @pytest.mark.asyncio
    async def test_create_entries_cloud_deployment(self, mock_settings, mock_response):
        """Test create_entries in cloud deployment mode."""
        mock_404_response = MagicMock()
        mock_404_response.status_code = 404
        mock_404_response.is_success = False
        mock_404_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='Not Found', request=MagicMock(), response=mock_404_response
        )

        # Mock user exists check response
        mock_user_exists_response = MagicMock()
        mock_user_exists_response.is_success = True
        mock_user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        # First GET is for _get_team (404), second GET is for _user_exists (success)
        mock_client.get.side_effect = [mock_404_response, mock_user_exists_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('storage.lite_llm_manager.LITELLM_MANAGEMENT_TIMEOUT', 30.0),
            patch('httpx.AsyncClient', mock_client_class),
        ):
            result = await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=False
            )

            assert result is not None
            assert _agent_value(result, 'agent') == 'CodeActAgent'
            assert _agent_value(result, 'llm.model') == get_default_litellm_model()
            assert _secret_value(result, 'llm.api_key') == 'test-api-key'
            assert _agent_value(result, 'llm.base_url') == 'http://test.com'
            client_timeout = mock_client_class.call_args.kwargs['timeout']
            assert client_timeout.read == 30.0

            # Verify API calls were made (get_team + user_exists + 4 posts)
            assert mock_client.get.call_count == 2  # get_team + user_exists
            assert (
                mock_client.post.call_count == 4
            )  # create_team, add_user_to_team, delete_key_by_alias, generate_key

    async def _create_entries_with_billing_flag(
        self, mock_settings, mock_response, billing_enabled: bool
    ):
        """Run create_entries with the billing flag stubbed; return team budget."""
        mock_404_response = MagicMock()
        mock_404_response.status_code = 404
        mock_404_response.is_success = False
        mock_404_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='Not Found', request=MagicMock(), response=mock_404_response
        )

        mock_user_exists_response = MagicMock()
        mock_user_exists_response.is_success = True
        mock_user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client.get.side_effect = [mock_404_response, mock_user_exists_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch(
                'storage.lite_llm_manager._is_billing_enabled',
                new_callable=AsyncMock,
                return_value=billing_enabled,
            ),
            patch(
                'storage.lite_llm_manager.LiteLlmManager._create_team',
                new_callable=AsyncMock,
            ) as mock_create_team,
        ):
            os.environ.pop('DEFAULT_INITIAL_BUDGET', None)
            await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=False
            )

        # _create_team(client, team_alias, org_id, team_budget)
        return mock_create_team.call_args.args[3]

    @pytest.mark.asyncio
    async def test_create_entries_team_budget_when_billing_flag_on(
        self, mock_settings, mock_response
    ):
        """A DB flag enabling billing applies the default budget to new teams."""
        team_budget = await self._create_entries_with_billing_flag(
            mock_settings, mock_response, billing_enabled=True
        )
        assert team_budget == 0.0

    @pytest.mark.asyncio
    async def test_create_entries_team_budget_when_billing_flag_off(
        self, mock_settings, mock_response
    ):
        """A DB flag disabling billing disables budget enforcement (None)."""
        team_budget = await self._create_entries_with_billing_flag(
            mock_settings, mock_response, billing_enabled=False
        )
        assert team_budget is None

    @pytest.mark.asyncio
    async def test_create_entries_can_create_team_without_adding_user(
        self, mock_settings, mock_response
    ):
        """Test org bootstrap can create a team without user membership/key."""
        mock_404_response = MagicMock()
        mock_404_response.status_code = 404
        mock_404_response.is_success = False
        mock_404_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='Not Found', request=MagicMock(), response=mock_404_response
        )

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client.get.side_effect = [mock_404_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
        ):
            result = await LiteLlmManager.create_entries(
                'test-org-id',
                'test-user-id',
                mock_settings,
                create_user=False,
                add_user_to_team=False,
            )

        assert result is not None
        assert _secret_value(result, 'llm.api_key') is None
        assert mock_client.get.call_count == 1
        assert mock_client.post.call_count == 1

    @pytest.mark.asyncio
    async def test_create_entries_inherits_existing_team_budget(
        self, mock_settings, mock_response
    ):
        """Test that create_entries inherits budget from existing team."""
        mock_team_response = MagicMock()
        mock_team_response.is_success = True
        mock_team_response.status_code = 200
        mock_team_response.json.return_value = {
            'team_info': {'max_budget': 30.0, 'spend': 5.0},
            'team_memberships': [],
        }
        mock_team_response.raise_for_status = MagicMock()

        # Mock user exists check response
        mock_user_exists_response = MagicMock()
        mock_user_exists_response.is_success = True
        mock_user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        # First GET is for _get_team (success), second GET is for _user_exists (success)
        mock_client.get.side_effect = [mock_team_response, mock_user_exists_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
        ):
            result = await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=False
            )

            assert result is not None

            # Verify _get_team was called first
            assert mock_client.get.call_count == 2  # get_team + user_exists
            get_call_url = mock_client.get.call_args_list[0][0][0]
            assert 'team/info' in get_call_url
            assert 'test-org-id' in get_call_url

            # Verify _create_team was called with inherited budget (30.0)
            create_team_call = mock_client.post.call_args_list[0]
            assert 'team/new' in create_team_call[0][0]
            assert create_team_call[1]['json']['max_budget'] == 30.0

            # Verify _add_user_to_team was called with inherited budget (30.0)
            add_user_call = mock_client.post.call_args_list[1]
            assert 'team/member_add' in add_user_call[0][0]
            assert add_user_call[1]['json']['max_budget_in_team'] == 30.0

    @pytest.mark.asyncio
    async def test_create_entries_new_org_uses_default_initial_budget(
        self, mock_settings, mock_response
    ):
        """With billing on, create_entries uses the 0.0 default budget for a
        new org (free tier)."""
        mock_404_response = MagicMock()
        mock_404_response.status_code = 404
        mock_404_response.is_success = False
        mock_404_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='Not Found', request=MagicMock(), response=mock_404_response
        )

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        # Mock user exists check response
        mock_user_exists_response = MagicMock()
        mock_user_exists_response.is_success = True
        mock_user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_client = AsyncMock()
        # First GET is for _get_team (404), second GET is for _user_exists (success)
        mock_client.get.side_effect = [mock_404_response, mock_user_exists_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch(
                'storage.lite_llm_manager._is_billing_enabled',
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            os.environ.pop('DEFAULT_INITIAL_BUDGET', None)
            result = await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=False
            )

            assert result is not None

            # Free tier (budget 0.0): budget enforcement is disabled and the
            # team is restricted to the $0-cost model allowlist instead.
            create_team_call = mock_client.post.call_args_list[0]
            assert 'team/new' in create_team_call[0][0]
            assert 'max_budget' not in create_team_call[1]['json']
            assert create_team_call[1]['json']['models'] == list(FREE_LLM_MODELS)

            # The member is added without a per-member budget; the team's model
            # restriction is what gates access for the free tier.
            add_user_call = mock_client.post.call_args_list[1]
            assert 'team/member_add' in add_user_call[0][0]
            assert 'max_budget_in_team' not in add_user_call[1]['json']

    @pytest.mark.asyncio
    async def test_create_entries_new_org_uses_custom_default_budget(
        self, mock_settings, mock_response
    ):
        """With billing on, create_entries uses the DEFAULT_INITIAL_BUDGET
        environment variable value for a new org."""
        mock_404_response = MagicMock()
        mock_404_response.status_code = 404
        mock_404_response.is_success = False
        mock_404_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='Not Found', request=MagicMock(), response=mock_404_response
        )

        # Mock user exists check response
        mock_user_exists_response = MagicMock()
        mock_user_exists_response.is_success = True
        mock_user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        # First GET is for _get_team (404), second GET is for _user_exists (success)
        mock_client.get.side_effect = [mock_404_response, mock_user_exists_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        custom_budget = 50.0
        with (
            patch.dict(
                os.environ,
                {'LOCAL_DEPLOYMENT': '', 'DEFAULT_INITIAL_BUDGET': '50.0'},
            ),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch(
                'storage.lite_llm_manager._is_billing_enabled',
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            result = await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=False
            )

            assert result is not None

            # Verify _create_team was called with custom DEFAULT_INITIAL_BUDGET
            create_team_call = mock_client.post.call_args_list[0]
            assert 'team/new' in create_team_call[0][0]
            assert create_team_call[1]['json']['max_budget'] == custom_budget
            # Paid tier keeps the full ("all models") allowlist.
            assert create_team_call[1]['json']['models'] == []

            # Verify _add_user_to_team was called with custom DEFAULT_INITIAL_BUDGET
            add_user_call = mock_client.post.call_args_list[1]
            assert 'team/member_add' in add_user_call[0][0]
            assert add_user_call[1]['json']['max_budget_in_team'] == custom_budget

    @pytest.mark.asyncio
    async def test_create_entries_re_derives_free_tier_from_restricted_models(
        self, mock_settings, mock_response
    ):
        """An existing free-tier team (max_budget None + restricted models) is
        recognized as free on re-provisioning, preserving the restriction
        instead of being widened to all models."""
        mock_team_response = MagicMock()
        mock_team_response.is_success = True
        mock_team_response.status_code = 200
        mock_team_response.json.return_value = {
            'team_info': {
                'max_budget': None,  # cleared by the free-tier restriction
                'models': list(FREE_LLM_MODELS),
                'spend': 0.0,
            },
            'team_memberships': [],
        }
        mock_team_response.raise_for_status = MagicMock()

        mock_user_exists_response = MagicMock()
        mock_user_exists_response.is_success = True
        mock_user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client.get.side_effect = [mock_team_response, mock_user_exists_response]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
        ):
            result = await LiteLlmManager.create_entries(
                'test-org-id', 'test-user-id', mock_settings, create_user=False
            )

        assert result is not None

        # The free tier is re-derived from the restricted model list, so the
        # team is created/updated with no budget and the free-model allowlist.
        create_team_call = mock_client.post.call_args_list[0]
        assert 'team/new' in create_team_call[0][0]
        assert 'max_budget' not in create_team_call[1]['json']
        assert create_team_call[1]['json']['models'] == list(FREE_LLM_MODELS)

    @pytest.mark.asyncio
    async def test_create_entries_propagates_non_404_errors(self, mock_settings):
        """Test that create_entries propagates non-404 errors from _get_team."""
        mock_500_response = MagicMock()
        mock_500_response.status_code = 500
        mock_500_response.is_success = False

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_500_response
        mock_client.get.return_value.raise_for_status.side_effect = (
            httpx.HTTPStatusError(
                message='Internal Server Error',
                request=MagicMock(),
                response=mock_500_response,
            )
        )

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
        ):
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                await LiteLlmManager.create_entries(
                    'test-org-id', 'test-user-id', mock_settings, create_user=False
                )

            assert exc_info.value.response.status_code == 500

    @pytest.mark.asyncio
    async def test_create_entries_resets_stale_litellm_user(self, mock_settings):
        """Onboarding a brand-new user must reset a pre-existing LiteLLM record.

        A surviving LiteLLM user under the same id is a stale orphan from a
        prior teardown (e.g. an account reset), so create_entries deletes it
        before _create_user rebuilds a clean record.
        """
        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch.object(LiteLlmManager, '_get_team', new=AsyncMock(return_value=None)),
            patch.object(LiteLlmManager, '_create_team', new=AsyncMock()),
            patch.object(
                LiteLlmManager,
                '_team_alias_for_org',
                new=AsyncMock(return_value='Personal Workspace'),
            ),
            # Pre-check sees the orphan; post-create verify sees the clean user.
            patch.object(
                LiteLlmManager, '_user_exists', new=AsyncMock(return_value=True)
            ),
            patch.object(LiteLlmManager, '_delete_user', new=AsyncMock()) as mock_del,
            patch.object(
                LiteLlmManager, '_create_user', new=AsyncMock(return_value=True)
            ) as mock_create,
            patch.object(LiteLlmManager, '_add_user_to_team', new=AsyncMock()),
            patch.object(LiteLlmManager, '_delete_key_by_alias', new=AsyncMock()),
            patch.object(
                LiteLlmManager, '_generate_key', new=AsyncMock(return_value='new-key')
            ),
        ):
            result = await LiteLlmManager.create_entries(
                'test-user-id', 'test-user-id', mock_settings, create_user=True
            )

        assert result is not None
        mock_del.assert_awaited_once_with(mock_client, 'test-user-id')
        mock_create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_entries_skips_reset_for_fresh_litellm_user(
        self, mock_settings
    ):
        """A genuinely new user (no LiteLLM record) is created without a delete."""
        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch.object(LiteLlmManager, '_get_team', new=AsyncMock(return_value=None)),
            patch.object(LiteLlmManager, '_create_team', new=AsyncMock()),
            patch.object(
                LiteLlmManager,
                '_team_alias_for_org',
                new=AsyncMock(return_value='Personal Workspace'),
            ),
            # Pre-check: absent; post-create verify: present.
            patch.object(
                LiteLlmManager,
                '_user_exists',
                new=AsyncMock(side_effect=[False, True]),
            ),
            patch.object(LiteLlmManager, '_delete_user', new=AsyncMock()) as mock_del,
            patch.object(
                LiteLlmManager, '_create_user', new=AsyncMock(return_value=True)
            ) as mock_create,
            patch.object(LiteLlmManager, '_add_user_to_team', new=AsyncMock()),
            patch.object(LiteLlmManager, '_delete_key_by_alias', new=AsyncMock()),
            patch.object(
                LiteLlmManager, '_generate_key', new=AsyncMock(return_value='new-key')
            ),
        ):
            result = await LiteLlmManager.create_entries(
                'test-user-id', 'test-user-id', mock_settings, create_user=True
            )

        assert result is not None
        mock_del.assert_not_awaited()
        mock_create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_entries_reset_failure_does_not_block_onboarding(
        self, mock_settings
    ):
        """A failed stale-user reset must not block onboarding (best-effort).

        If _delete_user raises (e.g. a transient 5xx from the proxy),
        create_entries swallows it and still calls _create_user, which
        tolerates the surviving record via its 409 handling.
        """
        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch.object(LiteLlmManager, '_get_team', new=AsyncMock(return_value=None)),
            patch.object(LiteLlmManager, '_create_team', new=AsyncMock()),
            patch.object(
                LiteLlmManager,
                '_team_alias_for_org',
                new=AsyncMock(return_value='Personal Workspace'),
            ),
            patch.object(
                LiteLlmManager, '_user_exists', new=AsyncMock(return_value=True)
            ),
            patch.object(
                LiteLlmManager,
                '_delete_user',
                new=AsyncMock(
                    side_effect=httpx.HTTPStatusError(
                        '500', request=MagicMock(), response=MagicMock()
                    )
                ),
            ) as mock_del,
            patch.object(
                LiteLlmManager, '_create_user', new=AsyncMock(return_value=True)
            ) as mock_create,
            patch.object(LiteLlmManager, '_add_user_to_team', new=AsyncMock()),
            patch.object(LiteLlmManager, '_delete_key_by_alias', new=AsyncMock()),
            patch.object(
                LiteLlmManager, '_generate_key', new=AsyncMock(return_value='new-key')
            ),
        ):
            result = await LiteLlmManager.create_entries(
                'test-user-id', 'test-user-id', mock_settings, create_user=True
            )

        assert result is not None
        mock_del.assert_awaited_once()
        mock_create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_entries_resets_stale_user_via_http(
        self, mock_settings, mock_response
    ):
        """Drive the real create_entries body over a mocked HTTP client.

        Unlike the method-mocked tests above, this exercises the actual
        _user_exists / _delete_user / _create_user bodies and asserts that
        POST /user/delete fires for the orphan before POST /user/new.
        """
        mock_404 = MagicMock()
        mock_404.status_code = 404
        mock_404.is_success = False
        mock_404.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='Not Found', request=MagicMock(), response=mock_404
        )

        # _user_exists: orphan present on the pre-check and after recreate.
        mock_user_exists = MagicMock()
        mock_user_exists.is_success = True
        mock_user_exists.json.return_value = {'user_id': 'test-user-id'}

        mock_token_manager = MagicMock()
        mock_token_manager.return_value.get_user_info_from_user_id = AsyncMock(
            return_value={'email': 'test@example.com'}
        )

        mock_client = AsyncMock()
        # GET: _get_team (404) -> _user_exists pre-check -> _user_exists verify
        mock_client.get.side_effect = [mock_404, mock_user_exists, mock_user_exists]
        mock_client.post.return_value = mock_response

        mock_client_class = MagicMock()
        mock_client_class.return_value.__aenter__.return_value = mock_client

        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('storage.lite_llm_manager.TokenManager', mock_token_manager),
            patch('httpx.AsyncClient', mock_client_class),
            patch.object(
                LiteLlmManager,
                '_team_alias_for_org',
                new=AsyncMock(return_value='Personal Workspace'),
            ),
        ):
            result = await LiteLlmManager.create_entries(
                'test-user-id', 'test-user-id', mock_settings, create_user=True
            )

        assert result is not None
        post_urls = [call.args[0] for call in mock_client.post.call_args_list]
        delete_idx = next(i for i, u in enumerate(post_urls) if '/user/delete' in u)
        new_idx = next(i for i, u in enumerate(post_urls) if '/user/new' in u)
        # The orphan is deleted before the clean record is created.
        assert delete_idx < new_idx
        delete_call = mock_client.post.call_args_list[delete_idx]
        assert delete_call.kwargs['json'] == {'user_ids': ['test-user-id']}

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_user_idempotent_on_404(self, mock_http_client):
        """_delete_user treats 404 as success (mirrors _delete_team)."""
        response = MagicMock()
        response.is_success = False
        response.status_code = 404
        response.text = 'User not found'
        response.raise_for_status = MagicMock(
            side_effect=AssertionError('should not raise on 404')
        )
        mock_http_client.post.return_value = response

        # Must not raise.
        await LiteLlmManager._delete_user(mock_http_client, 'missing-user')
        response.raise_for_status.assert_not_called()

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_user_raises_on_server_error(self, mock_http_client):
        """_delete_user still surfaces non-404 failures."""
        response = MagicMock()
        response.is_success = False
        response.status_code = 500
        response.text = 'Internal server error'
        response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                message='500', request=MagicMock(), response=response
            )
        )
        mock_http_client.post.return_value = response

        with pytest.raises(httpx.HTTPStatusError):
            await LiteLlmManager._delete_user(mock_http_client, 'test-user-id')

    @pytest.mark.asyncio
    async def test_migrate_entries_missing_config(self, mock_user_settings):
        """Test migrate_entries when LiteLLM config is missing."""
        with patch.dict(os.environ, {'LITE_LLM_API_KEY': '', 'LITE_LLM_API_URL': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
                with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                    result = await LiteLlmManager.migrate_entries(
                        'test-org-id',
                        'test-user-id',
                        mock_user_settings,
                    )
                    assert result is None

    @pytest.mark.asyncio
    async def test_migrate_entries_local_deployment(self, mock_user_settings):
        """Test migrate_entries in local deployment mode."""
        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': '1'}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    result = await LiteLlmManager.migrate_entries(
                        'test-org-id',
                        'test-user-id',
                        mock_user_settings,
                    )

                    # migrate_entries returns the user_settings unchanged
                    assert result is not None
                    effective_settings = result.to_settings()
                    assert _agent_value(effective_settings, 'agent') == 'TestAgent'
                    assert _agent_value(effective_settings, 'llm.model') == 'test-model'
                    assert result.llm_api_key.get_secret_value() == 'test-key'
                    assert (
                        _agent_value(effective_settings, 'llm.base_url')
                        == 'http://test.com'
                    )

    @pytest.mark.asyncio
    async def test_migrate_entries_no_user_found(self, mock_user_settings):
        """Test migrate_entries when user is not found."""
        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    with patch(
                        'storage.lite_llm_manager.TokenManager'
                    ) as mock_token_manager:
                        mock_token_manager.return_value.get_user_info_from_user_id = (
                            AsyncMock(return_value={'email': 'test@example.com'})
                        )

                        # Mock the _get_user method directly to return None
                        with patch.object(
                            LiteLlmManager, '_get_user', new_callable=AsyncMock
                        ) as mock_get_user:
                            mock_get_user.return_value = None

                            result = await LiteLlmManager.migrate_entries(
                                'test-org-id',
                                'test-user-id',
                                mock_user_settings,
                            )

                            assert result is None

    @pytest.mark.asyncio
    async def test_migrate_entries_uses_management_timeout(self, mock_user_settings):
        def lookup(request: httpx.Request) -> httpx.Response:
            assert request.url.path == '/user/info'
            assert request.extensions['timeout']['read'] == 30.0
            return httpx.Response(200, json={'user_info': {'max_budget': None}})

        client_factory = partial(
            httpx.AsyncClient, transport=httpx.MockTransport(lookup)
        )
        with (
            patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch(
                'storage.lite_llm_manager.LITE_LLM_API_URL',
                'https://litellm.example.test',
            ),
            patch('storage.lite_llm_manager.LITELLM_MANAGEMENT_TIMEOUT', 30.0),
            patch('httpx.AsyncClient', client_factory),
        ):
            result = await LiteLlmManager.migrate_entries(
                'test-org-id', 'test-user-id', mock_user_settings
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_migrate_entries_already_migrated(
        self, mock_user_settings, mock_user_response
    ):
        """Test migrate_entries when user is already migrated (no max_budget)."""
        mock_user_response.json.return_value = {
            'max_budget': None,  # Already migrated
            'spend': 10.0,
        }

        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    with patch(
                        'storage.lite_llm_manager.TokenManager'
                    ) as mock_token_manager:
                        mock_token_manager.return_value.get_user_info_from_user_id = (
                            AsyncMock(return_value={'email': 'test@example.com'})
                        )

                        with patch('httpx.AsyncClient') as mock_client_class:
                            mock_client = AsyncMock()
                            mock_client_class.return_value.__aenter__.return_value = (
                                mock_client
                            )
                            mock_client.get.return_value = mock_user_response

                            result = await LiteLlmManager.migrate_entries(
                                'test-org-id',
                                'test-user-id',
                                mock_user_settings,
                            )

                            assert result is None

    @pytest.mark.asyncio
    async def test_migrate_entries_successful_migration(
        self, mock_user_settings, mock_user_response, mock_response
    ):
        """Test successful migrate_entries operation."""
        # Mock response for key list
        mock_key_list_response = MagicMock()
        mock_key_list_response.is_success = True
        mock_key_list_response.status_code = 200
        mock_key_list_response.json.return_value = {
            'keys': ['test-key-1', 'test-key-2'],
            'total_count': 2,
        }
        mock_key_list_response.raise_for_status = MagicMock()

        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    with patch(
                        'storage.lite_llm_manager.TokenManager'
                    ) as mock_token_manager:
                        mock_token_manager.return_value.get_user_info_from_user_id = (
                            AsyncMock(return_value={'email': 'test@example.com'})
                        )

                        with patch('httpx.AsyncClient') as mock_client_class:
                            mock_client = AsyncMock()
                            mock_client_class.return_value.__aenter__.return_value = (
                                mock_client
                            )
                            # First GET is for _get_user, second GET is for _get_user_keys
                            mock_client.get.side_effect = [
                                mock_user_response,
                                mock_key_list_response,
                            ]
                            mock_client.post.return_value = mock_response

                            # Mock verify_key to return True (key exists in LiteLLM)
                            with patch.object(
                                LiteLlmManager, 'verify_key', return_value=True
                            ):
                                result = await LiteLlmManager.migrate_entries(
                                    'test-org-id',
                                    'test-user-id',
                                    mock_user_settings,
                                )

                            # migrate_entries returns the user_settings unchanged
                            assert result is not None
                            effective_settings = result.to_settings()
                            assert (
                                _agent_value(effective_settings, 'agent') == 'TestAgent'
                            )
                            assert (
                                _agent_value(effective_settings, 'llm.model')
                                == 'test-model'
                            )
                            assert result.llm_api_key.get_secret_value() == 'test-key'
                            assert (
                                _agent_value(effective_settings, 'llm.base_url')
                                == 'http://test.com'
                            )

                            # Verify migration steps were called:
                            # - 2 GET requests: _get_user, _get_user_keys
                            # - POST requests: create_team, update_user, add_user_to_team,
                            #   and update_key for each key (2 keys)
                            assert mock_client.get.call_count == 2
                            assert (
                                mock_client.post.call_count == 5
                            )  # create_team, update_user, add_user_to_team, 2x update_key

    @pytest.mark.asyncio
    async def test_migrate_entries_generates_key_when_db_key_not_in_litellm(
        self, mock_user_settings, mock_user_response, mock_response
    ):
        """Test migrate_entries generates a new key when the DB key doesn't exist in LiteLLM."""
        # Mock response for key list
        mock_key_list_response = MagicMock()
        mock_key_list_response.is_success = True
        mock_key_list_response.status_code = 200
        mock_key_list_response.json.return_value = {
            'keys': ['test-key-1', 'test-key-2'],
            'total_count': 2,
        }
        mock_key_list_response.raise_for_status = MagicMock()

        # Mock response for key generation
        mock_generate_response = MagicMock()
        mock_generate_response.is_success = True
        mock_generate_response.status_code = 200
        mock_generate_response.json.return_value = {'key': 'new-generated-key'}
        mock_generate_response.raise_for_status = MagicMock()

        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    with patch(
                        'storage.lite_llm_manager.TokenManager'
                    ) as mock_token_manager:
                        mock_token_manager.return_value.get_user_info_from_user_id = (
                            AsyncMock(return_value={'email': 'test@example.com'})
                        )

                        with patch('httpx.AsyncClient') as mock_client_class:
                            mock_client = AsyncMock()
                            mock_client_class.return_value.__aenter__.return_value = (
                                mock_client
                            )
                            # First GET is for _get_user, second GET is for _get_user_keys
                            mock_client.get.side_effect = [
                                mock_user_response,
                                mock_key_list_response,
                            ]
                            # POST responses: create_team, update_user, add_user_to_team,
                            # 2x update_key, and 1x generate_key
                            mock_client.post.side_effect = [
                                mock_response,  # create_team
                                mock_response,  # update_user
                                mock_response,  # add_user_to_team
                                mock_response,  # update_key 1
                                mock_response,  # update_key 2
                                mock_generate_response,  # generate_key
                            ]

                            # Mock verify_key to return False (key doesn't exist in LiteLLM)
                            with patch.object(
                                LiteLlmManager, 'verify_key', return_value=False
                            ):
                                result = await LiteLlmManager.migrate_entries(
                                    'test-org-id',
                                    'test-user-id',
                                    mock_user_settings,
                                )

                            # migrate_entries should update user_settings with the new key
                            assert result is not None
                            assert (
                                result.agent_settings['llm']['api_key']
                                == 'new-generated-key'
                            )
                            assert result.llm_api_key_for_byor_secret is not None
                            assert (
                                result.llm_api_key_for_byor_secret.get_secret_value()
                                == 'new-generated-key'
                            )

                            # Verify migration steps were called including key generation:
                            # - 2 GET requests: _get_user, _get_user_keys
                            # - 6 POST requests: create_team, update_user, add_user_to_team,
                            #   2x update_key, 1x generate_key
                            assert mock_client.get.call_count == 2
                            assert mock_client.post.call_count == 6

    @pytest.mark.asyncio
    async def test_update_team_and_users_budget_missing_config(self):
        """Test update_team_and_users_budget when LiteLLM config is missing."""
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                # Should not raise an exception, just return early
                await LiteLlmManager.update_team_and_users_budget('test-team-id', 100.0)

    @pytest.mark.asyncio
    async def test_update_team_and_users_budget_successful(
        self, mock_team_response, mock_response
    ):
        """Test successful update_team_and_users_budget operation."""
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with patch('httpx.AsyncClient') as mock_client_class:
                    mock_client = AsyncMock()
                    mock_client_class.return_value.__aenter__.return_value = mock_client
                    mock_client.post.return_value = mock_response
                    mock_client.get.return_value = mock_team_response

                    await LiteLlmManager.update_team_and_users_budget(
                        'test-team-id', 100.0
                    )

                    # Verify update_team and update_user_in_team were called
                    assert (
                        mock_client.post.call_count == 2
                    )  # update_team, update_user_in_team

    @pytest.mark.asyncio
    async def test_create_team_success(self, mock_http_client, mock_response):
        """Test successful _create_team operation."""
        mock_http_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._create_team(
                    mock_http_client, 'test-alias', 'test-team-id', 100.0
                )

                mock_http_client.post.assert_called_once()
                call_args = mock_http_client.post.call_args
                assert 'http://test.com/team/new' in call_args[0]
                assert call_args[1]['json']['team_id'] == 'test-team-id'
                assert call_args[1]['json']['team_alias'] == 'test-alias'
                assert call_args[1]['json']['max_budget'] == 100.0

    @pytest.mark.asyncio
    async def test_create_team_already_exists(self, mock_http_client):
        """Test _create_team when team already exists."""
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 400
        error_response.text = 'Team already exists. Please use a different team id'
        mock_http_client.post.return_value = error_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with patch.object(
                    LiteLlmManager, '_update_team', new_callable=AsyncMock
                ) as mock_update:
                    await LiteLlmManager._create_team(
                        mock_http_client, 'test-alias', 'test-team-id', 100.0
                    )

                    mock_update.assert_called_once_with(
                        mock_http_client, 'test-team-id', 'test-alias', 100.0
                    )

    @pytest.mark.asyncio
    async def test_create_team_error(self, mock_http_client):
        """Test _create_team with unexpected error."""
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 500
        error_response.text = 'Internal server error'
        error_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'Server error', request=MagicMock(), response=error_response
        )
        mock_http_client.post.return_value = error_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with pytest.raises(httpx.HTTPStatusError):
                    await LiteLlmManager._create_team(
                        mock_http_client, 'test-alias', 'test-team-id', 100.0
                    )

    @pytest.mark.asyncio
    async def test_get_team_success(self, mock_http_client, mock_team_response):
        """Test successful _get_team operation."""
        mock_http_client.get.return_value = mock_team_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_team(
                    mock_http_client, 'test-team-id'
                )

                assert result is not None
                assert 'team_memberships' in result
                mock_http_client.get.assert_called_once_with(
                    'http://test.com/team/info?team_id=test-team-id'
                )

    @pytest.mark.asyncio
    async def test_create_user_success(self, mock_http_client, mock_response):
        """Test successful _create_user operation returns True."""
        mock_http_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._create_user(
                    mock_http_client, 'test@example.com', 'test-user-id'
                )

                assert result is True
                mock_http_client.post.assert_called_once()
                call_args = mock_http_client.post.call_args
                assert 'http://test.com/user/new' in call_args[0]
                assert call_args[1]['json']['user_email'] == 'test@example.com'
                assert call_args[1]['json']['user_id'] == 'test-user-id'

    @pytest.mark.asyncio
    async def test_create_user_duplicate_email(self, mock_http_client, mock_response):
        """Test _create_user with duplicate email handling returns True."""
        # First call fails with duplicate email
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 400
        error_response.text = 'duplicate email'

        # Second call succeeds
        mock_http_client.post.side_effect = [error_response, mock_response]

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._create_user(
                    mock_http_client, 'test@example.com', 'test-user-id'
                )

                assert result is True
                assert mock_http_client.post.call_count == 2
                # Second call should have None email
                second_call_args = mock_http_client.post.call_args_list[1]
                assert second_call_args[1]['json']['user_email'] is None

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_user_exists_returns_true(self, mock_http_client):
        """Test _user_exists returns True when user exists in LiteLLM."""
        # Arrange
        user_response = MagicMock()
        user_response.is_success = True
        user_response.json.return_value = {
            'user_id': 'test-user-id',
            'email': 'test@example.com',
        }
        mock_http_client.get.return_value = user_response

        # Act
        result = await LiteLlmManager._user_exists(mock_http_client, 'test-user-id')

        # Assert
        assert result is True
        mock_http_client.get.assert_called_once_with(
            'http://test.com/v2/user/info', params={'user_id': 'test-user-id'}
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_user_exists_returns_false_when_not_found(self, mock_http_client):
        """Test _user_exists returns False when user not found."""
        # Arrange
        user_response = MagicMock()
        user_response.is_success = False
        mock_http_client.get.return_value = user_response

        # Act
        result = await LiteLlmManager._user_exists(mock_http_client, 'test-user-id')

        # Assert
        assert result is False

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_user_exists_returns_false_on_mismatched_user_id(
        self, mock_http_client
    ):
        """Test _user_exists returns False when returned user_id doesn't match."""
        # Arrange
        user_response = MagicMock()
        user_response.is_success = True
        user_response.json.return_value = {'user_id': 'different-user-id'}
        mock_http_client.get.return_value = user_response

        # Act
        result = await LiteLlmManager._user_exists(mock_http_client, 'test-user-id')

        # Assert
        assert result is False

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_create_user_already_exists_and_verified(
        self, mock_logger, mock_http_client
    ):
        """Test _create_user returns True when user already exists and is verified."""
        # Arrange
        first_response = MagicMock()
        first_response.is_success = False
        first_response.status_code = 400
        first_response.text = 'duplicate email'

        second_response = MagicMock()
        second_response.is_success = False
        second_response.status_code = 409
        second_response.text = 'User with id test-user-id already exists'

        user_exists_response = MagicMock()
        user_exists_response.is_success = True
        user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_http_client.post.side_effect = [first_response, second_response]
        mock_http_client.get.return_value = user_exists_response

        # Act
        result = await LiteLlmManager._create_user(
            mock_http_client, 'test@example.com', 'test-user-id'
        )

        # Assert
        assert result is True
        mock_logger.warning.assert_any_call(
            'litellm_user_already_exists',
            extra={'user_id': 'test-user-id'},
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_create_user_already_exists_but_not_found_returns_false(
        self, mock_logger, mock_http_client
    ):
        """Test _create_user returns False when LiteLLM claims user exists but verification fails."""
        # Arrange
        first_response = MagicMock()
        first_response.is_success = False
        first_response.status_code = 400
        first_response.text = 'duplicate email'

        second_response = MagicMock()
        second_response.is_success = False
        second_response.status_code = 409
        second_response.text = 'User with id test-user-id already exists'

        user_not_exists_response = MagicMock()
        user_not_exists_response.is_success = False

        mock_http_client.post.side_effect = [first_response, second_response]
        mock_http_client.get.return_value = user_not_exists_response

        # Act
        result = await LiteLlmManager._create_user(
            mock_http_client, 'test@example.com', 'test-user-id'
        )

        # Assert
        assert result is False
        mock_logger.error.assert_any_call(
            'litellm_user_claimed_exists_but_not_found',
            extra={
                'user_id': 'test-user-id',
                'status_code': 409,
                'text': 'User with id test-user-id already exists',
            },
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_create_user_failure_returns_false(
        self, mock_logger, mock_http_client
    ):
        """Test _create_user returns False when creation fails with non-'already exists' error."""
        # Arrange
        first_response = MagicMock()
        first_response.is_success = False
        first_response.status_code = 400
        first_response.text = 'duplicate email'

        second_response = MagicMock()
        second_response.is_success = False
        second_response.status_code = 500
        second_response.text = 'Internal server error'

        mock_http_client.post.side_effect = [first_response, second_response]

        # Act
        result = await LiteLlmManager._create_user(
            mock_http_client, 'test@example.com', 'test-user-id'
        )

        # Assert
        assert result is False
        mock_logger.error.assert_any_call(
            'error_creating_litellm_user',
            extra={
                'status_code': 500,
                'text': 'Internal server error',
                'user_id': 'test-user-id',
                'email': None,
            },
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_create_user_already_exists_with_409_status_code(
        self, mock_logger, mock_http_client
    ):
        """Test _create_user handles 409 Conflict when user already exists and verifies."""
        # Arrange
        first_response = MagicMock()
        first_response.is_success = False
        first_response.status_code = 400
        first_response.text = 'duplicate email'

        second_response = MagicMock()
        second_response.is_success = False
        second_response.status_code = 409
        second_response.text = 'User with id test-user-id already exists'

        user_exists_response = MagicMock()
        user_exists_response.is_success = True
        user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_http_client.post.side_effect = [first_response, second_response]
        mock_http_client.get.return_value = user_exists_response

        # Act
        result = await LiteLlmManager._create_user(
            mock_http_client, 'test@example.com', 'test-user-id'
        )

        # Assert
        assert result is True
        mock_logger.warning.assert_any_call(
            'litellm_user_already_exists',
            extra={'user_id': 'test-user-id'},
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_create_user_already_exists_with_400_status_code(
        self, mock_logger, mock_http_client
    ):
        """Test _create_user handles 400 Bad Request when user already exists and verifies."""
        # Arrange
        first_response = MagicMock()
        first_response.is_success = False
        first_response.status_code = 400
        first_response.text = 'duplicate email'

        second_response = MagicMock()
        second_response.is_success = False
        second_response.status_code = 400
        second_response.text = 'User already exists'

        user_exists_response = MagicMock()
        user_exists_response.is_success = True
        user_exists_response.json.return_value = {'user_id': 'test-user-id'}

        mock_http_client.post.side_effect = [first_response, second_response]
        mock_http_client.get.return_value = user_exists_response

        # Act
        result = await LiteLlmManager._create_user(
            mock_http_client, 'test@example.com', 'test-user-id'
        )

        # Assert
        assert result is True
        mock_logger.warning.assert_any_call(
            'litellm_user_already_exists',
            extra={'user_id': 'test-user-id'},
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_add_user_to_team_success(self, mock_http_client, mock_response):
        """Test successful _add_user_to_team operation."""
        # Arrange
        mock_http_client.post.return_value = mock_response

        # Act
        await LiteLlmManager._add_user_to_team(
            mock_http_client, 'test-user-id', 'test-team-id', 100.0
        )

        # Assert
        mock_http_client.post.assert_called_once()
        call_args = mock_http_client.post.call_args
        assert 'http://test.com/team/member_add' in call_args[0]
        assert call_args[1]['json']['team_id'] == 'test-team-id'
        assert call_args[1]['json']['member'] == {
            'user_id': 'test-user-id',
            'role': 'user',
        }
        assert call_args[1]['json']['max_budget_in_team'] == 100.0

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_add_user_to_team_already_in_team(
        self, mock_logger, mock_http_client
    ):
        """Test _add_user_to_team handles 'already in team' error gracefully."""
        # Arrange
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 400
        error_response.text = (
            '{"error":{"message":"User already in team. Member: '
            'user_id=test-user-id","type":"team_member_already_in_team"}}'
        )
        mock_http_client.post.return_value = error_response

        # Act
        await LiteLlmManager._add_user_to_team(
            mock_http_client, 'test-user-id', 'test-team-id', 100.0
        )

        # Assert
        mock_logger.warning.assert_called_once_with(
            'user_already_in_team',
            extra={
                'user_id': 'test-user-id',
                'team_id': 'test-team-id',
            },
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_add_user_to_team_other_error_raises_exception(
        self, mock_http_client
    ):
        """Test _add_user_to_team raises exception for non-'already in team' errors."""
        # Arrange
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 500
        error_response.text = 'Internal server error'
        error_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'Server error', request=MagicMock(), response=error_response
        )
        mock_http_client.post.return_value = error_response

        # Act & Assert
        with pytest.raises(httpx.HTTPStatusError):
            await LiteLlmManager._add_user_to_team(
                mock_http_client, 'test-user-id', 'test-team-id', 100.0
            )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_update_key_success(self, mock_http_client, mock_response):
        """Test successful _update_key operation."""
        # Arrange
        mock_http_client.post.return_value = mock_response

        # Act
        await LiteLlmManager._update_key(
            mock_http_client, 'test-user-id', 'test-api-key', team_id='test-team-id'
        )

        # Assert
        mock_http_client.post.assert_called_once()
        call_args = mock_http_client.post.call_args
        assert 'http://test.com/key/update' in call_args[0]
        assert call_args[1]['json']['key'] == 'test-api-key'
        assert call_args[1]['json']['team_id'] == 'test-team-id'

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_update_key_invalid_key_returns_gracefully(
        self, mock_logger, mock_http_client
    ):
        """Test _update_key handles 401 Unauthorized for invalid keys gracefully."""
        # Arrange
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 401
        error_response.text = 'Unauthorized'
        mock_http_client.post.return_value = error_response

        # Act
        await LiteLlmManager._update_key(
            mock_http_client, 'test-user-id', 'invalid-api-key', team_id='test-team-id'
        )

        # Assert
        mock_logger.warning.assert_called_once_with(
            'invalid_litellm_key_during_update',
            extra={'user_id': 'test-user-id', 'text': 'Unauthorized'},
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_update_key_other_error_raises_exception(self, mock_http_client):
        """Test _update_key raises exception for non-401 errors."""
        # Arrange
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 500
        error_response.text = 'Internal server error'
        error_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'Server error', request=MagicMock(), response=error_response
        )
        mock_http_client.post.return_value = error_response

        # Act & Assert
        with pytest.raises(httpx.HTTPStatusError):
            await LiteLlmManager._update_key(
                mock_http_client, 'test-user-id', 'test-api-key', team_id='test-team-id'
            )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_get_user_keys_success(self, mock_http_client):
        """Test successful _get_user_keys operation."""
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'keys': ['key-1', 'key-2', 'key-3'],
            'total_count': 3,
        }
        mock_http_client.get.return_value = mock_response

        # Act
        keys = await LiteLlmManager._get_user_keys(mock_http_client, 'test-user-id')

        # Assert
        assert keys == ['key-1', 'key-2', 'key-3']
        mock_http_client.get.assert_called_once()
        call_args = mock_http_client.get.call_args
        assert 'http://test.com/key/list' in call_args[0]
        assert call_args[1]['params'] == {'user_id': 'test-user-id'}

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_get_user_keys_empty_list(self, mock_http_client):
        """Test _get_user_keys returns empty list when user has no keys."""
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'keys': [],
            'total_count': 0,
        }
        mock_http_client.get.return_value = mock_response

        # Act
        keys = await LiteLlmManager._get_user_keys(mock_http_client, 'test-user-id')

        # Assert
        assert keys == []

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_get_user_keys_error_returns_empty_list(self, mock_http_client):
        """Test _get_user_keys returns empty list on error."""
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = False
        mock_response.status_code = 500
        mock_response.text = 'Internal server error'
        mock_http_client.get.return_value = mock_response

        # Act
        keys = await LiteLlmManager._get_user_keys(mock_http_client, 'test-user-id')

        # Assert
        assert keys == []

    @pytest.mark.asyncio
    async def test_get_user_keys_missing_config(self, mock_http_client):
        """Test _get_user_keys returns empty list when config is missing."""
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                keys = await LiteLlmManager._get_user_keys(
                    mock_http_client, 'test-user-id'
                )
                assert keys == []

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_update_user_keys_success(self, mock_http_client, mock_response):
        """Test successful _update_user_keys operation."""
        # Arrange
        mock_key_list_response = MagicMock()
        mock_key_list_response.is_success = True
        mock_key_list_response.status_code = 200
        mock_key_list_response.json.return_value = {
            'keys': ['key-1', 'key-2'],
            'total_count': 2,
        }
        mock_http_client.get.return_value = mock_key_list_response
        mock_http_client.post.return_value = mock_response

        # Act
        await LiteLlmManager._update_user_keys(
            mock_http_client, 'test-user-id', team_id='test-team-id'
        )

        # Assert
        # Should call GET once for key list
        assert mock_http_client.get.call_count == 1
        # Should call POST twice (once for each key)
        assert mock_http_client.post.call_count == 2

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_update_user_keys_no_keys(self, mock_http_client, mock_response):
        """Test _update_user_keys when user has no keys."""
        # Arrange
        mock_key_list_response = MagicMock()
        mock_key_list_response.is_success = True
        mock_key_list_response.status_code = 200
        mock_key_list_response.json.return_value = {
            'keys': [],
            'total_count': 0,
        }
        mock_http_client.get.return_value = mock_key_list_response

        # Act
        await LiteLlmManager._update_user_keys(
            mock_http_client, 'test-user-id', team_id='test-team-id'
        )

        # Assert
        # Should call GET once for key list
        assert mock_http_client.get.call_count == 1
        # Should not call POST since there are no keys
        assert mock_http_client.post.call_count == 0

    @pytest.mark.asyncio
    async def test_generate_key_success(self, mock_http_client, mock_response):
        """Test successful _generate_key operation."""
        mock_http_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._generate_key(
                    mock_http_client,
                    'test-user-id',
                    'test-team-id',
                    'test-alias',
                    {'test': 'metadata'},
                )

                assert result == 'test-api-key'
                mock_http_client.post.assert_called_once()
                call_args = mock_http_client.post.call_args
                assert 'http://test.com/key/generate' in call_args[0]
                assert call_args[1]['json']['user_id'] == 'test-user-id'
                assert call_args[1]['json']['team_id'] == 'test-team-id'
                assert call_args[1]['json']['key_alias'] == 'test-alias'
                assert call_args[1]['json']['metadata'] == {'test': 'metadata'}

    @pytest.mark.asyncio
    async def test_get_key_info_success(self, mock_http_client, mock_key_info_response):
        """Test successful _get_key_info operation."""
        mock_http_client.get.return_value = mock_key_info_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with patch('storage.user_store.UserStore') as mock_user_store:
                    # Mock user with org member
                    mock_user = MagicMock()
                    mock_org_member = MagicMock()
                    mock_org_member.org_id = 'test-ord-id'
                    mock_org_member.llm_api_key = 'test-api-key'
                    mock_user.org_members = [mock_org_member]
                    mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)

                    result = await LiteLlmManager._get_key_info(
                        mock_http_client, 'test-ord-id', 'test-user-id'
                    )

                    assert result is not None
                    assert result['key_max_budget'] == 100.0
                    assert result['key_spend'] == 25.0

    @pytest.mark.asyncio
    async def test_get_key_info_no_user(self, mock_http_client):
        """Test _get_key_info when user is not found."""
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with patch('storage.user_store.UserStore') as mock_user_store:
                    mock_user_store.get_user_by_id = AsyncMock(return_value=None)

                    result = await LiteLlmManager._get_key_info(
                        mock_http_client, 'test-ord-id', 'test-user-id'
                    )

                    assert result == {}

    @pytest.mark.asyncio
    async def test_delete_key_success(self, mock_http_client, mock_response):
        """Test successful _delete_key operation."""
        mock_http_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._delete_key(mock_http_client, 'test-key-id')

                mock_http_client.post.assert_called_once()
                call_args = mock_http_client.post.call_args
                assert 'http://test.com/key/delete' in call_args[0]
                assert call_args[1]['json']['keys'] == ['test-key-id']

    @pytest.mark.asyncio
    async def test_delete_key_not_found(self, mock_http_client):
        """Test _delete_key when key is not found (404 error)."""
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 404
        error_response.text = 'Key not found'
        mock_http_client.post.return_value = error_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                # Should not raise an exception for 404
                await LiteLlmManager._delete_key(mock_http_client, 'test-key-id')

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_not_found_with_alias_triggers_alias_deletion(
        self, mock_http_client
    ):
        """Test _delete_key falls back to alias deletion when key_id returns 404."""
        # Arrange
        not_found_response = MagicMock()
        not_found_response.is_success = False
        not_found_response.status_code = 404
        not_found_response.text = 'Key not found'

        alias_success_response = MagicMock()
        alias_success_response.is_success = True
        alias_success_response.status_code = 200

        mock_http_client.post.side_effect = [not_found_response, alias_success_response]

        # Act
        await LiteLlmManager._delete_key(
            mock_http_client, 'test-key-id', key_alias='BYOR Key - user 123, org 456'
        )

        # Assert
        assert mock_http_client.post.call_count == 2
        first_call = mock_http_client.post.call_args_list[0]
        assert first_call[1]['json']['keys'] == ['test-key-id']
        second_call = mock_http_client.post.call_args_list[1]
        assert second_call[1]['json']['key_aliases'] == ['BYOR Key - user 123, org 456']

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_not_found_without_alias_no_fallback(
        self, mock_http_client
    ):
        """Test _delete_key without alias does not attempt alias deletion on 404."""
        # Arrange
        not_found_response = MagicMock()
        not_found_response.is_success = False
        not_found_response.status_code = 404
        not_found_response.text = 'Key not found'
        mock_http_client.post.return_value = not_found_response

        # Act
        await LiteLlmManager._delete_key(mock_http_client, 'test-key-id')

        # Assert
        assert mock_http_client.post.call_count == 1

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_by_alias_success(self, mock_http_client, mock_response):
        """Test successful _delete_key_by_alias operation."""
        # Arrange
        mock_http_client.post.return_value = mock_response

        # Act
        await LiteLlmManager._delete_key_by_alias(
            mock_http_client, 'BYOR Key - user 123, org 456'
        )

        # Assert
        mock_http_client.post.assert_called_once()
        call_args = mock_http_client.post.call_args
        assert 'http://test.com/key/delete' in call_args[0]
        assert call_args[1]['json']['key_aliases'] == ['BYOR Key - user 123, org 456']

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_by_alias_not_found(self, mock_http_client):
        """Test _delete_key_by_alias when alias is not found (404)."""
        # Arrange
        not_found_response = MagicMock()
        not_found_response.is_success = False
        not_found_response.status_code = 404
        not_found_response.text = 'Key alias not found'
        mock_http_client.post.return_value = not_found_response

        # Act & Assert - should not raise exception for 404
        await LiteLlmManager._delete_key_by_alias(
            mock_http_client, 'BYOR Key - user 123, org 456'
        )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.logger')
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_by_alias_server_error_logs_warning(
        self, mock_logger, mock_http_client
    ):
        """Test _delete_key_by_alias logs warning for non-404 errors."""
        # Arrange
        error_response = MagicMock()
        error_response.is_success = False
        error_response.status_code = 500
        error_response.text = 'Internal server error'
        mock_http_client.post.return_value = error_response

        # Act
        await LiteLlmManager._delete_key_by_alias(
            mock_http_client, 'BYOR Key - user 123, org 456'
        )

        # Assert
        mock_logger.warning.assert_called_once()
        call_args = mock_logger.warning.call_args
        assert call_args[0][0] == 'error_deleting_key_by_alias'

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', None)
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None)
    async def test_delete_key_by_alias_missing_config(self, mock_http_client):
        """Test _delete_key_by_alias returns early when config is missing."""
        # Act
        await LiteLlmManager._delete_key_by_alias(
            mock_http_client, 'BYOR Key - user 123, org 456'
        )

        # Assert
        mock_http_client.post.assert_not_called()

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_by_alias_strict_raises_on_server_error(
        self, mock_http_client
    ):
        error_response = MagicMock()
        error_response.status_code = 500
        error_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'server error',
            request=MagicMock(),
            response=MagicMock(),
        )
        mock_http_client.post.return_value = error_response

        with pytest.raises(httpx.HTTPStatusError):
            await LiteLlmManager._delete_key_by_alias_strict(
                mock_http_client, 'OpenHands Cloud - user 123 - org 456'
            )

    @pytest.mark.asyncio
    @patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com')
    @patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key')
    async def test_delete_key_by_alias_strict_allows_not_found(self, mock_http_client):
        not_found_response = MagicMock()
        not_found_response.status_code = 404
        mock_http_client.post.return_value = not_found_response

        await LiteLlmManager._delete_key_by_alias_strict(
            mock_http_client, 'OpenHands Cloud - user 123 - org 456'
        )
        not_found_response.raise_for_status.assert_not_called()

    @pytest.mark.asyncio
    async def test_with_http_client_decorator(self):
        """Test the with_http_client decorator functionality."""

        # Create a mock internal function
        async def mock_internal_fn(client, arg1, arg2, kwarg1=None):
            return f'client={type(client).__name__}, arg1={arg1}, arg2={arg2}, kwarg1={kwarg1}'

        # Apply the decorator
        decorated_fn = LiteLlmManager.with_http_client(mock_internal_fn)

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('httpx.AsyncClient') as mock_client_class:
                mock_client = AsyncMock()
                mock_client_class.return_value.__aenter__.return_value = mock_client

                result = await decorated_fn('test1', 'test2', kwarg1='test3')

                # Verify the client was injected as the first argument
                assert 'client=AsyncMock' in result
                assert 'arg1=test1' in result
                assert 'arg2=test2' in result
                assert 'kwarg1=test3' in result

    def test_public_methods_exist(self):
        """Test that all public wrapper methods exist and are properly decorated."""
        public_methods = [
            'create_team',
            'get_team',
            'update_team',
            'create_user',
            'get_user',
            'update_user',
            'delete_user',
            'add_user_to_team',
            'get_user_team_info',
            'update_user_in_team',
            'generate_key',
            'get_key_info',
            'delete_key',
        ]

        for method_name in public_methods:
            assert hasattr(LiteLlmManager, method_name)
            method = getattr(LiteLlmManager, method_name)
            assert callable(method)
            # The methods are created by the with_http_client decorator, so they're functions
            # We can verify they exist and are callable, which is the important part

    @pytest.mark.asyncio
    async def test_error_handling_missing_config_all_methods(self):
        """Test that all methods handle missing configuration gracefully."""
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                mock_client = AsyncMock()

                # Test all private methods that check for config
                await LiteLlmManager._create_team(
                    mock_client, 'alias', 'team_id', 100.0
                )
                await LiteLlmManager._update_team(
                    mock_client, 'team_id', 'alias', 100.0
                )
                await LiteLlmManager._create_user(mock_client, 'email', 'user_id')
                await LiteLlmManager._update_user(mock_client, 'user_id')
                await LiteLlmManager._delete_user(mock_client, 'user_id')
                await LiteLlmManager._add_user_to_team(
                    mock_client, 'user_id', 'team_id', 100.0
                )
                await LiteLlmManager._update_user_in_team(
                    mock_client, 'user_id', 'team_id', 100.0
                )
                await LiteLlmManager._delete_key(mock_client, 'key_id')

                result1 = await LiteLlmManager._get_team(mock_client, 'team_id')
                result2 = await LiteLlmManager._get_user(mock_client, 'user_id')
                # _generate_key raises ValueError when config is missing
                with pytest.raises(
                    ValueError, match='LiteLLM API configuration not found'
                ):
                    await LiteLlmManager._generate_key(
                        mock_client, 'user_id', 'team_id', 'alias', {}
                    )
                result4 = await LiteLlmManager._get_user_team_info(
                    mock_client, 'user_id', 'team_id'
                )
                result5 = await LiteLlmManager._get_key_info(
                    mock_client, 'test-ord-id', 'user_id'
                )

                # Methods that return None when config is missing
                assert result1 is None
                assert result2 is None
                assert result4 is None
                assert result5 is None

                # Verify no HTTP calls were made
                mock_client.get.assert_not_called()
                mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_team_success(self, mock_http_client, mock_response):
        """
        GIVEN: Valid team_id and configured LiteLLM API
        WHEN: delete_team is called
        THEN: Team is deleted successfully via POST /team/delete
        """
        # Arrange
        team_id = 'test-team-123'
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_http_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'),
            patch('storage.lite_llm_manager.LITE_LLM_TEAM_ID', 'test-team'),
        ):
            # Act
            await LiteLlmManager._delete_team(mock_http_client, team_id)

            # Assert
            mock_http_client.post.assert_called_once_with(
                'http://test.url/team/delete',
                json={'team_ids': [team_id]},
            )

    @pytest.mark.asyncio
    async def test_delete_team_not_found_is_idempotent(
        self, mock_http_client, mock_response
    ):
        """
        GIVEN: Team does not exist (404 response)
        WHEN: delete_team is called
        THEN: Operation succeeds without raising exception (idempotent)
        """
        # Arrange
        team_id = 'non-existent-team'
        mock_response.is_success = False
        mock_response.status_code = 404
        mock_http_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'),
            patch('storage.lite_llm_manager.LITE_LLM_TEAM_ID', 'test-team'),
        ):
            # Act - should not raise
            await LiteLlmManager._delete_team(mock_http_client, team_id)

            # Assert
            mock_http_client.post.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_team_api_error_raises_exception(
        self, mock_http_client, mock_response
    ):
        """
        GIVEN: LiteLLM API returns error (non-404)
        WHEN: delete_team is called
        THEN: HTTPStatusError is raised
        """
        # Arrange
        team_id = 'test-team-123'
        mock_response.is_success = False
        mock_response.status_code = 500
        mock_response.text = 'Internal Server Error'
        mock_response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                'Server error', request=MagicMock(), response=mock_response
            )
        )
        mock_http_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'),
            patch('storage.lite_llm_manager.LITE_LLM_TEAM_ID', 'test-team'),
        ):
            # Act & Assert
            with pytest.raises(httpx.HTTPStatusError):
                await LiteLlmManager._delete_team(mock_http_client, team_id)

    @pytest.mark.asyncio
    async def test_delete_team_no_config_returns_early(self, mock_http_client):
        """
        GIVEN: LiteLLM API is not configured
        WHEN: delete_team is called
        THEN: Function returns early without making API call
        """
        # Arrange
        team_id = 'test-team-123'

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', None),
        ):
            # Act
            await LiteLlmManager._delete_team(mock_http_client, team_id)

            # Assert
            mock_http_client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_team_public_method(self):
        """
        GIVEN: Valid team_id
        WHEN: Public delete_team method is called
        THEN: HTTP client is created and team is deleted
        """
        # Arrange
        team_id = 'test-team-123'
        mock_response = AsyncMock()
        mock_response.is_success = True
        mock_response.status_code = 200

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'),
            patch('storage.lite_llm_manager.LITE_LLM_TEAM_ID', 'test-team'),
            patch('httpx.AsyncClient') as mock_client_class,
        ):
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response
            mock_client_class.return_value.__aenter__.return_value = mock_client

            # Act
            await LiteLlmManager.delete_team(team_id)

            # Assert
            mock_client.post.assert_called_once_with(
                'http://test.url/team/delete',
                json={'team_ids': [team_id]},
            )

    @pytest.mark.asyncio
    async def test_remove_user_from_team_successful(self):
        """
        GIVEN: Valid user_id and team_id
        WHEN: _remove_user_from_team is called
        THEN: HTTP POST is made to remove user from team
        """
        mock_response = AsyncMock()
        mock_response.is_success = True
        mock_response.status_code = 200

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'),
        ):
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response

            await LiteLlmManager._remove_user_from_team(
                mock_client, 'test-user-id', 'test-team-id'
            )

            mock_client.post.assert_called_once_with(
                'http://test.url/team/member_delete',
                json={
                    'team_id': 'test-team-id',
                    'user_id': 'test-user-id',
                },
            )

    @pytest.mark.asyncio
    async def test_remove_user_from_team_not_found(self):
        """
        GIVEN: User not in team
        WHEN: _remove_user_from_team is called
        THEN: 404 response is handled gracefully without raising
        """
        mock_response = AsyncMock()
        mock_response.is_success = False
        mock_response.status_code = 404
        mock_response.text = 'User not found in team'
        mock_response.raise_for_status = MagicMock()

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'),
        ):
            mock_client = AsyncMock()
            mock_client.post.return_value = mock_response

            # Should not raise an exception
            await LiteLlmManager._remove_user_from_team(
                mock_client, 'test-user-id', 'test-team-id'
            )

    @pytest.mark.asyncio
    async def test_downgrade_entries_missing_config(self, mock_user_settings):
        """Test downgrade_entries when LiteLLM config is missing."""
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                result = await LiteLlmManager.downgrade_entries(
                    'test-org-id',
                    'test-user-id',
                    mock_user_settings,
                )
                assert result is None

    @pytest.mark.asyncio
    async def test_downgrade_entries_team_not_found(self, mock_user_settings):
        """Test downgrade_entries when team is not found."""
        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    with patch.object(
                        LiteLlmManager, '_get_team', new_callable=AsyncMock
                    ) as mock_get_team:
                        mock_get_team.return_value = None

                        result = await LiteLlmManager.downgrade_entries(
                            'test-org-id',
                            'test-user-id',
                            mock_user_settings,
                        )

                        assert result is None

    @pytest.mark.asyncio
    async def test_downgrade_entries_successful(self, mock_user_settings):
        """Test successful downgrade_entries operation."""
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()

        mock_team_info_response = MagicMock()
        mock_team_info_response.is_success = True
        mock_team_info_response.status_code = 200
        mock_team_info_response.json.return_value = {
            'team_info': {
                'max_budget': 100.0,
                'spend': 20.0,
            },
            'team_memberships': [
                {
                    'user_id': 'test-user-id',
                    'team_id': 'test-org-id',
                    'max_budget_in_team': 100.0,
                    'spend': 20.0,
                }
            ],
        }
        mock_team_info_response.raise_for_status = MagicMock()

        mock_key_list_response = MagicMock()
        mock_key_list_response.is_success = True
        mock_key_list_response.status_code = 200
        mock_key_list_response.json.return_value = {
            'keys': ['test-key-1', 'test-key-2'],
            'total_count': 2,
        }
        mock_key_list_response.raise_for_status = MagicMock()

        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': ''}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    with patch(
                        'storage.lite_llm_manager.LITE_LLM_TEAM_ID', 'default-team'
                    ):
                        with patch('httpx.AsyncClient') as mock_client_class:
                            mock_client = AsyncMock()
                            mock_client_class.return_value.__aenter__.return_value = (
                                mock_client
                            )
                            # GET requests: get_team (x2 for team info), get_user_keys
                            mock_client.get.side_effect = [
                                mock_team_info_response,
                                mock_team_info_response,
                                mock_key_list_response,
                            ]
                            mock_client.post.return_value = mock_response

                            result = await LiteLlmManager.downgrade_entries(
                                'test-org-id',
                                'test-user-id',
                                mock_user_settings,
                            )

                            # downgrade_entries returns the user_settings
                            assert result is not None
                            assert (
                                _agent_value(result.to_settings(), 'agent')
                                == 'TestAgent'
                            )

                            # Verify downgrade steps were called:
                            # GET requests:
                            # 1. get_team (GET)
                            # 2. get_user_team_info (GET via _get_team)
                            # 3. get_user_keys (GET)
                            # POST requests:
                            # 1. update_user (POST)
                            # 2. add_user_to_team (POST)
                            # 3. update_key for key 1 (POST)
                            # 4. update_key for key 2 (POST)
                            # 5. remove_user_from_team (POST)
                            # 6. delete_team (POST)
                            assert mock_client.get.call_count == 3
                            assert mock_client.post.call_count == 6

    @pytest.mark.asyncio
    async def test_downgrade_entries_local_deployment(self, mock_user_settings):
        """Test downgrade_entries in local deployment mode (skips LiteLLM calls)."""
        with patch.dict(os.environ, {'LOCAL_DEPLOYMENT': 'true'}):
            with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
                with patch(
                    'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'
                ):
                    result = await LiteLlmManager.downgrade_entries(
                        'test-org-id',
                        'test-user-id',
                        mock_user_settings,
                    )

                    # In local deployment, should return user_settings without
                    # making any LiteLLM calls
                    assert result is not None
                    assert _agent_value(result.to_settings(), 'agent') == 'TestAgent'


class TestEnsureFreeTeamModels:
    """Test cases for LiteLlmManager.ensure_free_team_models."""

    @pytest.mark.asyncio
    async def test_repairs_stale_free_team_allowlist(self):
        """A free-tier team missing the current free model set is rewritten."""
        team_info = {
            'team_info': {'max_budget': None, 'models': ['glm-5.2']},
            'team_memberships': [],
        }
        client = AsyncMock()
        client.get.return_value = MagicMock(
            is_success=True, json=MagicMock(return_value=team_info)
        )
        client.post.return_value = MagicMock(is_success=True)
        client_class = MagicMock()
        client_class.return_value.__aenter__.return_value = client

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('httpx.AsyncClient', client_class),
        ):
            result = await LiteLlmManager.ensure_free_team_models('org-1')

        assert result is True
        # _update_team posts to /team/update with the free-tier canonical state.
        update_call = client.post.call_args_list[0]
        assert 'team/update' in update_call[0][0]
        assert update_call[1]['json']['models'] == list(FREE_LLM_MODELS)
        assert update_call[1]['json']['max_budget'] is None

    @pytest.mark.asyncio
    async def test_skips_when_already_converged(self):
        """A free team already on the full current set is not written to."""
        team_info = {
            'team_info': {
                'max_budget': None,
                'models': list(FREE_LLM_MODELS),
            },
            'team_memberships': [],
        }
        client = AsyncMock()
        client.get.return_value = MagicMock(
            is_success=True, json=MagicMock(return_value=team_info)
        )
        client_class = MagicMock()
        client_class.return_value.__aenter__.return_value = client

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('httpx.AsyncClient', client_class),
        ):
            result = await LiteLlmManager.ensure_free_team_models('org-1')

        assert result is False
        client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_paid_team(self):
        """A team with a positive budget is never touched."""
        team_info = {
            'team_info': {'max_budget': 50.0, 'models': []},
            'team_memberships': [],
        }
        client = AsyncMock()
        client.get.return_value = MagicMock(
            is_success=True, json=MagicMock(return_value=team_info)
        )
        client_class = MagicMock()
        client_class.return_value.__aenter__.return_value = client

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('httpx.AsyncClient', client_class),
        ):
            result = await LiteLlmManager.ensure_free_team_models('org-1')

        assert result is False
        client.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_false_when_config_missing(self):
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            result = await LiteLlmManager.ensure_free_team_models('org-1')
        assert result is False

    @pytest.mark.asyncio
    async def test_swallows_litellm_errors(self):
        """An unreachable LiteLLM must not raise out of the version bump."""
        client = AsyncMock()
        client.get.side_effect = httpx.ConnectError('boom')
        client_class = MagicMock()
        client_class.return_value.__aenter__.return_value = client

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            patch('httpx.AsyncClient', client_class),
        ):
            result = await LiteLlmManager.ensure_free_team_models('org-1')

        assert result is False


class TestGetAllKeysForUser:
    """Test cases for _get_all_keys_for_user method."""

    @pytest.mark.asyncio
    async def test_get_all_keys_missing_config(self):
        """Test _get_all_keys_for_user when LiteLLM config is missing."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                result = await LiteLlmManager._get_all_keys_for_user(
                    mock_client, 'test-user-id'
                )
                assert result is None
                mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_all_keys_success(self):
        """Test _get_all_keys_for_user returns keys on success."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'keys': [
                {
                    'user_id': 'test-user-id',
                    'key_name': 'sk-test1234',
                    'key_alias': 'test-alias',
                    'team_id': 'test-org',
                    'metadata': {'type': 'openhands'},
                },
                {
                    'user_id': 'test-user-id',
                    'key_name': 'sk-test5678',
                    'key_alias': 'another-alias',
                    'team_id': 'test-org',
                    'metadata': None,
                },
            ],
            'total_pages': 1,
        }
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_all_keys_for_user(
                    mock_client, 'test-user-id'
                )

                assert len(result) == 2
                assert result[0]['key_name'] == 'sk-test1234'
                assert result[1]['key_name'] == 'sk-test5678'

                # Verify API key header is included
                mock_client.get.assert_called_once()
                call_kwargs = mock_client.get.call_args
                assert call_kwargs.kwargs['headers'] == {
                    'x-goog-api-key': 'test-api-key'
                }

    @pytest.mark.asyncio
    async def test_get_all_keys_empty_response(self):
        """Test _get_all_keys_for_user returns empty list when user has no keys."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {'keys': [], 'total_pages': 0}
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_all_keys_for_user(
                    mock_client, 'test-user-id'
                )
                assert result == []

    @pytest.mark.asyncio
    async def test_get_all_keys_api_error(self):
        """Test _get_all_keys_for_user skips invalidation on API errors."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get.side_effect = Exception('API Error')

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_all_keys_for_user(
                    mock_client, 'test-user-id'
                )
                assert result is None

    @pytest.mark.asyncio
    async def test_get_all_keys_reads_every_page_for_exact_user(self):
        """Every page is read, and keys of similarly named users are dropped."""

        def page(*keys):
            response = MagicMock(status_code=200, is_success=True)
            response.json.return_value = {
                'keys': [{'user_id': u, 'key_name': k} for u, k in keys],
                'total_pages': 2,
            }
            return response

        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get.side_effect = [
            page(('test-user-id', 'sk-...0001'), ('test-user-id-2', 'sk-...0002')),
            page(('test-user-id', 'sk-...0003')),
        ]

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_all_keys_for_user(
                    mock_client, 'test-user-id'
                )

        assert [k['key_name'] for k in result] == ['sk-...0001', 'sk-...0003']
        calls = mock_client.get.call_args_list
        assert [c.kwargs['params']['page'] for c in calls] == [1, 2]
        assert all(c.args == ('http://test.com/key/list',) for c in calls)

    @pytest.mark.asyncio
    async def test_get_all_keys_partial_failure_returns_none(self):
        """A failed later page must not look like a complete key list."""
        first = MagicMock(status_code=200, is_success=True)
        first.json.return_value = {'keys': [], 'total_pages': 2}
        failed = MagicMock(status_code=500, is_success=False, text='error')
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.get.side_effect = [first, failed]

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_all_keys_for_user(
                    mock_client, 'test-user-id'
                )

        assert result is None


class TestVerifyExistingKey:
    """Test cases for _verify_existing_key method."""

    @pytest.mark.asyncio
    async def test_verify_existing_key_openhands_type_found(self):
        """Test _verify_existing_key finds matching OpenHands key."""
        mock_keys = [
            {
                'key_name': 'sk-test1234',
                'key_alias': 'some-alias',
                'team_id': 'test-org',
                'metadata': {'type': 'openhands'},
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            # Key ending with '1234' should match 'sk-test1234'
            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'my-key-ending-with-1234',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_verify_existing_key_openhands_type_not_found(self):
        """Test _verify_existing_key returns False when key doesn't match."""
        mock_keys = [
            {
                'key_name': 'sk-test1234',
                'key_alias': 'some-alias',
                'team_id': 'test-org',
                'metadata': {'type': 'openhands'},
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            # Key ending with '5678' should NOT match 'sk-test1234'
            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'my-key-ending-with-5678',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_verify_existing_key_by_alias_openhands_cloud(self):
        """Test _verify_existing_key finds key by OpenHands Cloud alias."""
        user_id = 'test-user-id'
        org_id = 'test-org'
        mock_keys = [
            {
                'key_name': 'sk-testABCD',
                'key_alias': get_openhands_cloud_key_alias(user_id, org_id),
                'team_id': org_id,
                'metadata': None,
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'my-key-ending-with-ABCD',
                user_id,
                org_id,
                openhands_type=False,
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_verify_existing_key_by_alias_byor(self):
        """Test _verify_existing_key finds key by BYOR alias."""
        user_id = 'test-user-id'
        org_id = 'test-org'
        mock_keys = [
            {
                'key_name': 'sk-testXYZW',
                'key_alias': get_byor_key_alias(user_id, org_id),
                'team_id': org_id,
                'metadata': None,
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'my-key-ending-with-XYZW',
                user_id,
                org_id,
                openhands_type=False,
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_verify_existing_key_wrong_team(self):
        """Test _verify_existing_key returns False for wrong team_id."""
        mock_keys = [
            {
                'key_name': 'sk-test1234',
                'key_alias': 'some-alias',
                'team_id': 'different-org',
                'metadata': {'type': 'openhands'},
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'my-key-ending-with-1234',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_verify_existing_key_no_keys(self):
        """Test _verify_existing_key returns False when user has no keys."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'some-key-value',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_verify_existing_key_skips_on_litellm_error(self):
        """Test _verify_existing_key preserves key when LiteLLM lookup fails."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = None

            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'some-key-value',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_strict_verify_existing_key_raises_on_litellm_error(self):
        """Ownership repair must retry instead of rotating during an outage."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = None

            with pytest.raises(RuntimeError, match='Unable to inspect LiteLLM keys'):
                await LiteLlmManager._verify_existing_key_strict(
                    mock_client,
                    'some-key-value',
                    'test-user-id',
                    'test-org',
                    openhands_type=True,
                )

    @staticmethod
    def _key_info_client(status_code: int, info: dict | None = None):
        response = MagicMock()
        response.status_code = status_code
        response.is_success = 200 <= status_code < 300
        response.json.return_value = {'info': info}
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get.return_value = response
        return client

    @pytest.mark.asyncio
    async def test_strict_verify_finds_key_for_user_missing_from_user_info(self):
        """A key LiteLLM holds is owned even when the user listing has no keys."""
        client = self._key_info_client(
            200,
            {
                'user_id': 'test-user-id',
                'team_id': 'test-org',
                'key_alias': get_openhands_cloud_key_alias('test-user-id', 'test-org'),
                'key_name': 'sk-...zzzz',
            },
        )

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            result = await LiteLlmManager._verify_existing_key_strict(
                client, 'raw-key-1234', 'test-user-id', 'test-org'
            )

        assert result is True
        assert client.get.await_args.kwargs['params'] == {'key': 'raw-key-1234'}

    @pytest.mark.asyncio
    async def test_strict_verify_rejects_key_owned_by_another_user(self):
        client = self._key_info_client(
            200,
            {
                'user_id': 'someone-else',
                'team_id': 'test-org',
                'key_alias': get_openhands_cloud_key_alias('test-user-id', 'test-org'),
            },
        )

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            result = await LiteLlmManager._verify_existing_key_strict(
                client, 'raw-key-1234', 'test-user-id', 'test-org'
            )

        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'info',
        [
            {
                'user_id': 'test-user-id',
                'team_id': 'another-org',
                'key_alias': get_openhands_cloud_key_alias(
                    'test-user-id', 'another-org'
                ),
            },
            {
                'user_id': 'test-user-id',
                'team_id': 'test-org',
                'key_alias': 'some-other-alias',
            },
        ],
        ids=['other_team', 'other_alias'],
    )
    async def test_strict_verify_rejects_key_of_another_team_or_alias(self, info):
        client = self._key_info_client(200, info)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            result = await LiteLlmManager._verify_existing_key_strict(
                client, 'raw-key-1234', 'test-user-id', 'test-org'
            )

        assert result is False

    @pytest.mark.asyncio
    async def test_strict_verify_raises_when_key_lookup_cannot_connect(self):
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get.side_effect = httpx.ConnectError('connection refused')

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            with pytest.raises(RuntimeError, match='Unable to inspect LiteLLM keys'):
                await LiteLlmManager._verify_existing_key_strict(
                    client, 'raw-key-1234', 'test-user-id', 'test-org'
                )

    @pytest.mark.asyncio
    async def test_strict_verify_returns_false_when_key_is_unknown(self):
        client = self._key_info_client(404)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            result = await LiteLlmManager._verify_existing_key_strict(
                client, 'raw-key-1234', 'test-user-id', 'test-org'
            )

        assert result is False

    @pytest.mark.asyncio
    async def test_strict_verify_raises_when_key_lookup_fails(self):
        client = self._key_info_client(500)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = []

            with pytest.raises(RuntimeError, match='Unable to inspect LiteLLM keys'):
                await LiteLlmManager._verify_existing_key_strict(
                    client, 'raw-key-1234', 'test-user-id', 'test-org'
                )

    @pytest.mark.asyncio
    async def test_verify_existing_key_handles_none_key_name(self):
        """Test _verify_existing_key handles None key_name gracefully."""
        mock_keys = [
            {
                'key_name': None,
                'key_alias': 'some-alias',
                'team_id': 'test-org',
                'metadata': {'type': 'openhands'},
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            # Should not raise TypeError, should return False
            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'some-key-value',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_verify_existing_key_handles_empty_key_name(self):
        """Test _verify_existing_key handles empty key_name gracefully."""
        mock_keys = [
            {
                'key_name': '',
                'key_alias': 'some-alias',
                'team_id': 'test-org',
                'metadata': {'type': 'openhands'},
            }
        ]

        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with patch.object(
            LiteLlmManager, '_get_all_keys_for_user', new_callable=AsyncMock
        ) as mock_get_keys:
            mock_get_keys.return_value = mock_keys

            # Should not raise error, should return False
            result = await LiteLlmManager._verify_existing_key(
                mock_client,
                'some-key-value',
                'test-user-id',
                'test-org',
                openhands_type=True,
            )
            assert result is False


class TestBudgetPayloadHandling:
    """Test cases for budget field handling in API payloads.

    These tests verify that when max_budget is None, the budget field is NOT
    included in the JSON payload (which tells LiteLLM to disable budget
    enforcement), and when max_budget has a value, it IS included.
    """

    @pytest.mark.asyncio
    async def test_create_team_excludes_max_budget_when_none(self):
        """Test that _create_team does NOT include max_budget when it is None."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._create_team(
                    mock_client,
                    team_alias='test-team',
                    team_id='test-team-id',
                    max_budget=None,  # None = no budget limit
                )

        # Verify the call was made
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args

        # Verify URL
        assert call_args[0][0] == 'http://test.com/team/new'

        # Verify that max_budget is NOT in the JSON payload
        json_payload = call_args[1]['json']
        assert 'max_budget' not in json_payload, (
            'max_budget should NOT be in payload when None '
            '(omitting it tells LiteLLM to disable budget enforcement)'
        )

    @pytest.mark.asyncio
    async def test_create_team_includes_max_budget_when_set(self):
        """Test that _create_team includes max_budget when it has a value."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._create_team(
                    mock_client,
                    team_alias='test-team',
                    team_id='test-team-id',
                    max_budget=100.0,  # Explicit budget limit
                )

        # Verify the call was made
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args

        # Verify that max_budget IS in the JSON payload with the correct value
        json_payload = call_args[1]['json']
        assert 'max_budget' in json_payload, (
            'max_budget should be in payload when set to a value'
        )
        assert json_payload['max_budget'] == 100.0

    @pytest.mark.asyncio
    async def test_add_user_to_team_excludes_max_budget_when_none(self):
        """Test that _add_user_to_team does NOT include max_budget_in_team when None."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._add_user_to_team(
                    mock_client,
                    keycloak_user_id='test-user-id',
                    team_id='test-team-id',
                    max_budget=None,  # None = no budget limit
                )

        # Verify the call was made
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args

        # Verify URL
        assert call_args[0][0] == 'http://test.com/team/member_add'

        # Verify that max_budget_in_team is NOT in the JSON payload
        json_payload = call_args[1]['json']
        assert 'max_budget_in_team' not in json_payload, (
            'max_budget_in_team should NOT be in payload when None '
            '(omitting it tells LiteLLM to disable budget enforcement)'
        )

    @pytest.mark.asyncio
    async def test_add_user_to_team_includes_max_budget_when_set(self):
        """Test that _add_user_to_team includes max_budget_in_team when set."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._add_user_to_team(
                    mock_client,
                    keycloak_user_id='test-user-id',
                    team_id='test-team-id',
                    max_budget=50.0,  # Explicit budget limit
                )

        # Verify the call was made
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args

        # Verify that max_budget_in_team IS in the JSON payload
        json_payload = call_args[1]['json']
        assert 'max_budget_in_team' in json_payload, (
            'max_budget_in_team should be in payload when set to a value'
        )
        assert json_payload['max_budget_in_team'] == 50.0

    @pytest.mark.asyncio
    async def test_update_user_in_team_excludes_max_budget_when_none(self):
        """Test that _update_user_in_team does NOT include max_budget_in_team when None."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._update_user_in_team(
                    mock_client,
                    keycloak_user_id='test-user-id',
                    team_id='test-team-id',
                    max_budget=None,  # None = no budget limit
                )

        # Verify the call was made
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args

        # Verify URL
        assert call_args[0][0] == 'http://test.com/team/member_update'

        # Verify that max_budget_in_team is NOT in the JSON payload
        json_payload = call_args[1]['json']
        assert 'max_budget_in_team' not in json_payload, (
            'max_budget_in_team should NOT be in payload when None '
            '(omitting it tells LiteLLM to disable budget enforcement)'
        )

    @pytest.mark.asyncio
    async def test_update_user_in_team_includes_max_budget_when_set(self):
        """Test that _update_user_in_team includes max_budget_in_team when set."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                await LiteLlmManager._update_user_in_team(
                    mock_client,
                    keycloak_user_id='test-user-id',
                    team_id='test-team-id',
                    max_budget=75.0,  # Explicit budget limit
                )

        # Verify the call was made
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args

        # Verify that max_budget_in_team IS in the JSON payload
        json_payload = call_args[1]['json']
        assert 'max_budget_in_team' in json_payload, (
            'max_budget_in_team should be in payload when set to a value'
        )
        assert json_payload['max_budget_in_team'] == 75.0


class TestFreeTierModelRestriction:
    """Free-tier (no-credit) teams must reach $0-cost models while staying
    blocked from paid ones.

    A max_budget of 0.0 is the free-tier signal: budget enforcement is
    disabled (max_budget omitted / set to None) and the team/key/member model
    lists are restricted to FREE_LLM_MODELS. Purchased credits (budget > 0)
    must restore the full model list.
    """

    @pytest.mark.asyncio
    async def test_resolve_free_llm_models_reads_db_is_free_flags(
        self, async_session_maker
    ):
        async with async_session_maker() as session:
            service = VerifiedModelService(session)
            with patch.object(
                service,
                '_sync_litellm_free_model_allowlists',
                new=AsyncMock(),
            ):
                await service.create_verified_model(
                    'free-model', 'openhands', is_free=True
                )
                await service.create_verified_model(
                    'paid-model', 'openhands', is_free=False
                )
                await service.create_verified_model(
                    'disabled-free-model',
                    'openhands',
                    is_enabled=False,
                    is_free=True,
                )
                await service.create_verified_model(
                    'openai-free-model', 'openai', is_free=True
                )

            free_models = await LiteLlmManager._resolve_free_llm_models(session)

        assert free_models == ['free-model']

    @pytest.mark.asyncio
    async def test_sync_free_model_allowlists_updates_existing_free_tier_teams(
        self, async_session_maker
    ):
        async with async_session_maker() as session:
            service = VerifiedModelService(session)
            with patch.object(
                service,
                '_sync_litellm_free_model_allowlists',
                new=AsyncMock(),
            ):
                await service.create_verified_model(
                    'current-free-model', 'openhands', is_free=True
                )
            org = Org(name='Test Org')
            session.add(org)
            await session.commit()
            org_id = str(org.id)

            team_response = MagicMock()
            team_response.is_success = True
            team_response.status_code = 200
            team_response.json.return_value = {
                'team_info': {
                    'max_budget': None,
                    'models': ['previous-free-model'],
                }
            }
            team_response.raise_for_status = MagicMock()

            update_response = MagicMock()
            update_response.is_success = True
            update_response.status_code = 200
            update_response.raise_for_status = MagicMock()

            mock_client = AsyncMock(spec=httpx.AsyncClient)
            mock_client.get.return_value = team_response
            mock_client.post.return_value = update_response
            mock_client_class = MagicMock()
            mock_client_class.return_value.__aenter__.return_value = mock_client

            with (
                patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
                patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
                patch('httpx.AsyncClient', mock_client_class),
            ):
                await LiteLlmManager.sync_free_model_allowlists(
                    session, previous_free_models=['previous-free-model']
                )

        mock_client.get.assert_called_once_with(
            f'http://test.com/team/info?team_id={org_id}'
        )
        json_payload = mock_client.post.call_args[1]['json']
        assert json_payload['team_id'] == org_id
        assert json_payload['max_budget'] is None
        assert json_payload['models'] == ['current-free-model']

    @pytest.mark.asyncio
    async def test_empty_db_free_models_use_blocking_sentinel(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._update_team(
                mock_client,
                team_id='test-team-id',
                team_alias=None,
                max_budget=0.0,
                free_models=[],
            )

        json_payload = mock_client.post.call_args[1]['json']
        assert json_payload['models'] == ['__openhands_no_free_models__']

    @pytest.mark.asyncio
    @pytest.mark.parametrize('blocked', [True, False])
    async def test_set_team_blocked_updates_only_admission_state(self, blocked):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._set_team_blocked(
                mock_client,
                team_id='test-team-id',
                blocked=blocked,
            )

        mock_client.post.assert_awaited_once_with(
            'http://test.com/team/update',
            json={'team_id': 'test-team-id', 'blocked': blocked},
        )
        mock_response.raise_for_status.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('response_body', 'confirmed'),
        [
            ({'team_id': 'test-team-id', 'blocked': True}, True),
            ({'team_id': 'other-team', 'blocked': True}, False),
            ({'team_id': 'test-team-id', 'blocked': False}, False),
            ({'team_id': 'test-team-id'}, False),
        ],
    )
    async def test_block_team_requires_native_confirmation(
        self, response_body, confirmed
    ):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        response = httpx.Response(
            200,
            json=response_body,
            request=httpx.Request('POST', 'http://test.com/team/block'),
        )
        mock_client.post.return_value = response
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            if confirmed:
                await LiteLlmManager._block_team(mock_client, 'test-team-id')
            else:
                with pytest.raises(RuntimeError, match='did not confirm'):
                    await LiteLlmManager._block_team(mock_client, 'test-team-id')

        mock_client.post.assert_awaited_once_with(
            'http://test.com/team/block', json={'team_id': 'test-team-id'}
        )

    @pytest.mark.asyncio
    async def test_block_team_propagates_management_failure(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post.return_value = httpx.Response(
            500, request=httpx.Request('POST', 'http://test.com/team/block')
        )
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
            pytest.raises(httpx.HTTPStatusError),
        ):
            await LiteLlmManager._block_team(mock_client, 'test-team-id')

    @pytest.mark.asyncio
    async def test_block_team_fails_without_management_config(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', None),
            pytest.raises(RuntimeError, match='LiteLLM API configuration not found'),
        ):
            await LiteLlmManager._block_team(mock_client, 'test-team-id')
        mock_client.post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_set_team_blocked_fails_without_management_config(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', None),
            pytest.raises(RuntimeError, match='LiteLLM API configuration not found'),
        ):
            await LiteLlmManager._set_team_blocked(
                mock_client,
                team_id='test-team-id',
                blocked=True,
            )

        mock_client.post.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_create_team_free_tier_restricts_models_and_disables_budget(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._create_team(
                mock_client,
                team_alias='test-team',
                team_id='test-team-id',
                max_budget=0.0,
            )

        json_payload = mock_client.post.call_args[1]['json']
        assert 'max_budget' not in json_payload
        assert json_payload['models'] == list(FREE_LLM_MODELS)

    @pytest.mark.asyncio
    async def test_update_team_free_tier_clears_budget_and_restricts_models(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._update_team(
                mock_client,
                team_id='test-team-id',
                team_alias=None,
                max_budget=0.0,
            )

        json_payload = mock_client.post.call_args[1]['json']
        assert json_payload['max_budget'] is None
        assert json_payload['models'] == list(FREE_LLM_MODELS)

    @pytest.mark.asyncio
    async def test_update_team_paid_tier_restores_full_model_list(self):
        """Purchasing credits must un-restrict the model list (free -> paid)."""
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._update_team(
                mock_client,
                team_id='test-team-id',
                team_alias=None,
                max_budget=25.0,
            )

        json_payload = mock_client.post.call_args[1]['json']
        assert json_payload['max_budget'] == 25.0
        assert json_payload['models'] == []

    @pytest.mark.asyncio
    async def test_add_user_to_team_free_tier_omits_member_budget(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._add_user_to_team(
                mock_client,
                keycloak_user_id='test-user-id',
                team_id='test-team-id',
                max_budget=0.0,
            )

        json_payload = mock_client.post.call_args[1]['json']
        assert 'max_budget_in_team' not in json_payload

    @pytest.mark.asyncio
    async def test_update_user_in_team_free_tier_clears_member_budget(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_client.post.return_value = mock_response

        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-api-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            await LiteLlmManager._update_user_in_team(
                mock_client,
                keycloak_user_id='test-user-id',
                team_id='test-team-id',
                max_budget=0.0,
            )

        json_payload = mock_client.post.call_args[1]['json']
        assert json_payload['max_budget_in_team'] is None


class TestGetTeamMembersFinancialData:
    """Test cases for _get_team_members_financial_data method."""

    @pytest.fixture
    def mock_http_client(self):
        """Create a mock HTTP client."""
        return AsyncMock(spec=httpx.AsyncClient)

    @pytest.mark.asyncio
    async def test_returns_financial_data_for_all_team_members(self, mock_http_client):
        """
        GIVEN: Team with multiple members having financial data
        WHEN: _get_team_members_financial_data is called
        THEN: Returns dict with team info and member data
        """
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {
                'team_id': 'test-team',
                'max_budget': 500.0,
                'spend': 125.5,
                'metadata': {'team_member_budget_id': 'shared-default-budget'},
            },
            'team_memberships': [
                {
                    'user_id': 'user-1',
                    'team_id': 'test-team',
                    'budget_id': 'private-budget-1',
                    'spend': 50.0,
                    'litellm_budget_table': {'max_budget': 200.0},
                },
                {
                    'user_id': 'user-2',
                    'team_id': 'test-team',
                    'budget_id': 'private-budget-2',
                    'spend': 75.5,
                    'litellm_budget_table': {'max_budget': 150.0},
                },
            ],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                # Act
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team'
                )

        # Assert
        assert result['team_max_budget'] == 500.0
        assert result['team_spend'] == 125.5
        assert len(result['members']) == 2
        # LiteLLM 1.94.1 returns each private cap on the related budget table.
        assert result['members']['user-1'] == {
            'spend': 50.0,
            'max_budget': 200.0,
            'uses_shared_budget': False,
        }
        assert result['members']['user-2'] == {
            'spend': 75.5,
            'max_budget': 150.0,
            'uses_shared_budget': False,
        }

    @pytest.mark.asyncio
    async def test_reads_current_litellm_members_with_roles_shape(
        self, mock_http_client
    ):
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {
                'team_id': 'test-team',
                'max_budget': 500.0,
                'spend': 125.5,
                'members_with_roles': [
                    {
                        'user_id': 'default_user_id',
                        'user_email': None,
                        'role': 'admin',
                    },
                    {
                        'user_id': 'user-1',
                        'user_email': 'user-1@example.com',
                        'role': 'user',
                    },
                    {
                        'user_id': 'user-2',
                        'user_email': 'user-2@example.com',
                        'role': 'user',
                    },
                ],
            },
            'team_memberships': [],
            'keys': [
                {'user_id': 'user-1', 'spend': 20.0},
                {'user_id': 'user-1', 'spend': 30.0},
                {'user_id': 'user-2', 'spend': 75.5},
            ],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team'
                )

        assert result['team_max_budget'] == 500.0
        assert result['team_spend'] == 125.5
        assert result['members'] == {
            'user-1': {
                'spend': 50.0,
                'max_budget': 500.0,
                'uses_shared_budget': True,
            },
            'user-2': {
                'spend': 75.5,
                'max_budget': 500.0,
                'uses_shared_budget': True,
            },
        }

    @pytest.mark.asyncio
    async def test_membership_spend_wins_over_key_spend_for_mixed_roster(
        self, mock_http_client
    ):
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {
                'team_id': 'test-team',
                'max_budget': 500.0,
                'spend': 130.0,
                'members_with_roles': [
                    {'user_id': 'member-with-budget', 'role': 'user'},
                    {'user_id': 'role-only-member', 'role': 'user'},
                ],
            },
            'team_memberships': [
                {
                    'user_id': 'member-with-budget',
                    'team_id': 'test-team',
                    'budget_id': 'private-budget',
                    'spend': 80.0,
                    'litellm_budget_table': {'max_budget': 200.0},
                }
            ],
            'keys': [
                {'user_id': 'member-with-budget', 'spend': 999.0},
                {'user_id': 'role-only-member', 'spend': 50.0},
            ],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team'
                )

        assert result['members']['member-with-budget']['spend'] == 80.0
        assert result['members']['role-only-member'] == {
            'spend': 50.0,
            'max_budget': 500.0,
            'uses_shared_budget': True,
        }

    @pytest.mark.asyncio
    async def test_rejects_role_only_member_without_validated_key_spend(
        self, mock_http_client
    ):
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {
                'team_id': 'test-team',
                'max_budget': 500.0,
                'spend': 0.0,
                'members_with_roles': [{'user_id': 'role-only-member', 'role': 'user'}],
            },
            'team_memberships': [],
            'keys': [],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with pytest.raises(ValueError, match='no validated key spend'):
                    await LiteLlmManager._get_team_members_financial_data(
                        mock_http_client, 'test-team'
                    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize('other_member', [False, True])
    async def test_unkeyed_exception_is_limited_to_provisioned_member(
        self, mock_http_client, other_member
    ):
        response = MagicMock(is_success=True, status_code=200)
        roles = [{'user_id': 'pending', 'role': 'user'}]
        if other_member:
            roles.append({'user_id': 'other', 'role': 'user'})
        response.json.return_value = {
            'team_info': {
                'team_id': 'test-team',
                'max_budget': 5,
                'spend': 0,
                'members_with_roles': roles,
            },
            'team_memberships': [],
            'keys': [],
        }
        mock_http_client.get.return_value = response
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'),
        ):
            if other_member:
                with pytest.raises(ValueError, match='no validated key spend'):
                    await LiteLlmManager._get_team_members_financial_data(
                        mock_http_client, 'test-team', unkeyed_member_id='pending'
                    )
            else:
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team', unkeyed_member_id='pending'
                )
                assert result['members']['pending'] == {
                    'spend': 0,
                    'max_budget': 5,
                    'uses_shared_budget': True,
                }

    @pytest.mark.asyncio
    async def test_returns_empty_dict_when_litellm_not_configured(
        self, mock_http_client
    ):
        """
        GIVEN: LiteLLM API key or URL not configured
        WHEN: _get_team_members_financial_data is called
        THEN: Returns empty dict
        """
        # Arrange - no patching, so LITE_LLM_API_KEY/URL are None
        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
                # Act
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team'
                )

        # Assert
        assert result == {}
        mock_http_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_empty_dict_when_team_not_found(self, mock_http_client):
        """
        GIVEN: Team does not exist in LiteLLM
        WHEN: _get_team_members_financial_data is called
        THEN: Returns empty dict
        """
        # Arrange
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'Not found', request=MagicMock(), response=mock_response
        )
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                # Act & Assert
                with pytest.raises(httpx.HTTPStatusError):
                    await LiteLlmManager._get_team_members_financial_data(
                        mock_http_client, 'nonexistent-team'
                    )

    @pytest.mark.asyncio
    async def test_returns_empty_members_when_team_has_no_members(
        self, mock_http_client
    ):
        """
        GIVEN: Team exists but has no members
        WHEN: _get_team_members_financial_data is called
        THEN: Returns structure with empty members dict
        """
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {'team_id': 'empty-team', 'max_budget': 100.0, 'spend': 0},
            'team_memberships': [],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                # Act
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'empty-team'
                )

        # Assert
        assert result['team_max_budget'] == 100.0
        assert result['team_spend'] == 0
        assert result['members'] == {}

    @pytest.mark.asyncio
    async def test_falls_back_to_team_budget_when_member_budget_missing(
        self, mock_http_client
    ):
        """
        GIVEN: Team members using no budget, a private budget, and the shared default
        WHEN: _get_team_members_financial_data is called
        THEN: Falls back to team_info.max_budget for members without individual budget
        """
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {
                'team_id': 'test-team',
                'max_budget': 500.0,
                'spend': 150.0,
                'metadata': {'team_member_budget_id': 'shared-default-budget'},
            },
            'team_memberships': [
                {
                    'user_id': 'user-no-individual-budget',
                    'spend': 50.0,
                },
                {
                    'user_id': 'user-with-individual-budget',
                    'spend': 75.0,
                    'budget_id': 'private-budget',
                    'litellm_budget_table': {'max_budget': 200.0},
                },
                {
                    'user_id': 'user-shared-default-budget',
                    'spend': 25.0,
                    'budget_id': 'shared-default-budget',
                    'litellm_budget_table': {'max_budget': 100.0},
                },
            ],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                # Act
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team'
                )

        # Assert
        assert result['team_max_budget'] == 500.0
        assert result['team_spend'] == 150.0
        members = result['members']
        assert members['user-no-individual-budget'] == {
            'spend': 50.0,
            'max_budget': 500.0,
            'uses_shared_budget': True,
        }
        assert members['user-with-individual-budget'] == {
            'spend': 75.0,
            'max_budget': 200.0,
            'uses_shared_budget': False,
        }
        assert members['user-shared-default-budget'] == {
            'spend': 25.0,
            'max_budget': 500.0,
            'uses_shared_budget': True,
        }

    @pytest.mark.asyncio
    async def test_rejects_response_when_budget_data_is_missing(self, mock_http_client):
        """
        GIVEN: Team without required budget counters
        WHEN: _get_team_members_financial_data is called
        THEN: Raises rather than manufacturing zero spend
        """
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {'team_id': 'test-team'},  # No max_budget at team level
            'team_memberships': [
                {
                    'user_id': 'user-no-data',
                    # No spend or max_budget_in_team
                },
                {
                    'user_id': 'user-null-spend',
                    'spend': None,  # Explicit null
                },
            ],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                with pytest.raises(ValueError, match='required budget fields'):
                    await LiteLlmManager._get_team_members_financial_data(
                        mock_http_client, 'test-team'
                    )

    @pytest.mark.asyncio
    async def test_skips_members_without_user_id(self, mock_http_client):
        """
        GIVEN: Team with members, some missing user_id
        WHEN: _get_team_members_financial_data is called
        THEN: Skips members without user_id
        """
        # Arrange
        mock_response = MagicMock()
        mock_response.is_success = True
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'team_info': {'team_id': 'test-team', 'max_budget': 300.0, 'spend': 105.0},
            'team_memberships': [
                {
                    'user_id': 'valid-user',
                    'spend': 25.0,
                    'budget_id': 'valid-user-budget',
                    'litellm_budget_table': {'max_budget': 100.0},
                },
                {
                    # Missing user_id
                    'spend': 50.0,
                    'max_budget_in_team': 200.0,
                },
                {
                    'user_id': None,  # Explicit null
                    'spend': 30.0,
                },
            ],
        }
        mock_response.raise_for_status = MagicMock()
        mock_http_client.get.return_value = mock_response

        with patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'):
            with patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.com'):
                # Act
                result = await LiteLlmManager._get_team_members_financial_data(
                    mock_http_client, 'test-team'
                )

        # Assert - only valid user should be included
        assert result['team_max_budget'] == 300.0
        assert result['team_spend'] == 105.0
        assert len(result['members']) == 1
        assert 'valid-user' in result['members']
        assert result['members']['valid-user'] == {
            'spend': 25.0,
            'max_budget': 100.0,
            'uses_shared_budget': False,
        }


class TestDiagnoseState:
    """LiteLLM state probe used by the managed-key refresh endpoint when a
    freshly-minted key fails ``verify_key``. Uses ``httpx.MockTransport`` so
    the actual ``httpx.AsyncClient`` code paths (URL construction, header
    injection, timeout wiring) are exercised, not mocked away.
    """

    @staticmethod
    def _install_transport(monkeypatch, handler):
        """Route every ``httpx.AsyncClient(...)`` inside diagnose_state
        through a MockTransport whose behavior is defined by ``handler``.
        """
        real_init = httpx.AsyncClient.__init__

        def _init(self, *args, **kwargs):
            kwargs['transport'] = httpx.MockTransport(handler)
            real_init(self, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, '__init__', _init)

    @pytest.mark.asyncio
    async def test_all_green_when_liveliness_readiness_and_master_key_all_200(
        self, monkeypatch
    ):
        """Happy path: LiteLLM is up, DB reachable, master key still works.
        If this is what diagnose_state reports while ``verify_key`` still
        fails, the fault is in the app-server verify path or in the key
        metadata — not in LiteLLM itself.
        """
        seen_paths = []

        def handler(request):
            seen_paths.append(request.url.path)
            return httpx.Response(200, json={'status': 'healthy'})

        self._install_transport(monkeypatch, handler)
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm.test'),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'sk-master-key'),
        ):
            result = await LiteLlmManager.diagnose_state()

        assert result == {
            'liveliness_status': 200,
            'readiness_status': 200,
            'master_key_health_status': 200,
        }
        assert seen_paths == [
            '/health/liveliness',
            '/health/readiness',
            '/health',
        ]

    @pytest.mark.asyncio
    async def test_master_key_401_with_healthy_unauth_probes_indicates_drift(
        self, monkeypatch
    ):
        """Master-key drift signature: unauth probes green, master-key probe
        401. When we see this in a support bundle, the master key configured
        on the app-server no longer matches what LiteLLM is running with —
        no amount of app-server rotation will fix it until they are
        reconciled.
        """

        def handler(request):
            if request.url.path == '/health':
                return httpx.Response(401, json={'error': 'invalid master key'})
            return httpx.Response(200, json={'status': 'healthy'})

        self._install_transport(monkeypatch, handler)
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm.test'),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'sk-master-key'),
        ):
            result = await LiteLlmManager.diagnose_state()

        assert result['liveliness_status'] == 200
        assert result['readiness_status'] == 200
        assert result['master_key_health_status'] == 401

    @pytest.mark.asyncio
    async def test_master_key_probe_sends_bearer_header(self, monkeypatch):
        """Master-key probe must send ``Authorization: Bearer <master_key>`` —
        anything else and a 401 becomes ambiguous ("did we probe the master
        key or did we probe unauthenticated?"). The unauth probes must NOT
        send this header, so a leaked master key does not appear in probe
        traffic that could otherwise be anonymous.
        """
        seen_auth_by_path = {}

        def handler(request):
            seen_auth_by_path[request.url.path] = request.headers.get('authorization')
            return httpx.Response(200)

        self._install_transport(monkeypatch, handler)
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm.test'),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'sk-master-key'),
        ):
            await LiteLlmManager.diagnose_state()

        assert seen_auth_by_path['/health/liveliness'] is None
        assert seen_auth_by_path['/health/readiness'] is None
        assert seen_auth_by_path['/health'] == 'Bearer sk-master-key'

    @pytest.mark.asyncio
    async def test_never_raises_when_litellm_is_unreachable(self, monkeypatch):
        """LiteLLM down / DNS failure / connection refused must yield a dict,
        not an exception — the caller (refresh endpoint) treats this as
        diagnostic data alongside the failed verify, not a route-level 500.
        """

        def handler(request):
            raise httpx.ConnectError('connection refused')

        self._install_transport(monkeypatch, handler)
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm.test'),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'sk-master-key'),
        ):
            result = await LiteLlmManager.diagnose_state()

        assert 'liveliness_error' in result
        assert 'ConnectError' in result['liveliness_error']
        assert 'readiness_error' in result
        assert 'master_key_health_error' in result

    @pytest.mark.asyncio
    async def test_missing_master_key_reported_without_probing_health(
        self, monkeypatch
    ):
        """No master key configured: the master-key probe MUST be skipped
        entirely (not sent with an empty Authorization header, which would
        return a misleading 401). The error field distinguishes "we didn't
        even try" from "we tried and it returned 401".
        """
        seen_paths = []

        def handler(request):
            seen_paths.append(request.url.path)
            return httpx.Response(200)

        self._install_transport(monkeypatch, handler)
        with (
            patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm.test'),
            patch('storage.lite_llm_manager.LITE_LLM_API_KEY', None),
        ):
            result = await LiteLlmManager.diagnose_state()

        assert '/health' not in seen_paths
        assert (
            result.get('master_key_health_error') == 'LITE_LLM_API_KEY not configured'
        )
        assert 'master_key_health_status' not in result

    @pytest.mark.asyncio
    async def test_no_url_configured_short_circuits(self, monkeypatch):
        """If LiteLLM isn't configured at all, we don't attempt any probes;
        we surface a single config_error so triage doesn't chase phantom
        network failures.
        """
        # No transport install: any real network attempt would fail loudly.
        with patch('storage.lite_llm_manager.LITE_LLM_API_URL', None):
            result = await LiteLlmManager.diagnose_state()

        assert result == {'config_error': 'LITE_LLM_API_URL not configured'}
