"""Tests for DefaultWebClientConfigInjector.

This module tests environment variable handling in DefaultWebClientConfigInjector.
"""

import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest


class TestGetPosthogClientKey:
    """Test cases for _get_posthog_client_key helper function."""

    OSS_DEFAULT_KEY = 'phc_3ESMmY9SgqEAGBB6sMGK5ayYHkeUuknH2vP6FmWH9RA'

    def test_returns_env_var_when_set(self):
        """When POSTHOG_CLIENT_KEY is set, return that value."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_posthog_client_key,
        )

        with patch.dict(os.environ, {'POSTHOG_CLIENT_KEY': 'phc_saas_key_123'}):
            result = _get_posthog_client_key()
            assert result == 'phc_saas_key_123'

    def test_returns_oss_default_when_env_var_unset(self):
        """When POSTHOG_CLIENT_KEY is not set, return the OSS default key."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_posthog_client_key,
        )

        with patch.dict(os.environ, {}, clear=True):
            # Ensure POSTHOG_CLIENT_KEY is not in environment
            os.environ.pop('POSTHOG_CLIENT_KEY', None)
            result = _get_posthog_client_key()
            assert result == self.OSS_DEFAULT_KEY

    def test_returns_oss_default_when_env_var_empty(self):
        """When POSTHOG_CLIENT_KEY is empty string, return the OSS default key."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_posthog_client_key,
        )

        with patch.dict(os.environ, {'POSTHOG_CLIENT_KEY': ''}):
            result = _get_posthog_client_key()
            assert result == self.OSS_DEFAULT_KEY

    def test_strips_whitespace_from_env_var(self):
        """When POSTHOG_CLIENT_KEY has whitespace, strip it."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_posthog_client_key,
        )

        with patch.dict(os.environ, {'POSTHOG_CLIENT_KEY': '  phc_trimmed_key  '}):
            result = _get_posthog_client_key()
            assert result == 'phc_trimmed_key'

    def test_returns_oss_default_when_env_var_only_whitespace(self):
        """When POSTHOG_CLIENT_KEY is only whitespace, return the OSS default key."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_posthog_client_key,
        )

        with patch.dict(os.environ, {'POSTHOG_CLIENT_KEY': '   '}):
            result = _get_posthog_client_key()
            assert result == self.OSS_DEFAULT_KEY


class TestGetAuthUrl:
    """Test cases for _get_auth_url helper function."""

    def test_returns_env_var_when_set(self):
        """When AUTH_URL is set, return that value."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_auth_url,
        )

        with patch.dict(os.environ, {'AUTH_URL': 'https://auth.example.com'}):
            result = _get_auth_url()
            assert result == 'https://auth.example.com'

    def test_returns_none_when_env_var_unset(self):
        """When AUTH_URL is not set, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_auth_url,
        )

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop('AUTH_URL', None)
            result = _get_auth_url()
            assert result is None

    def test_returns_none_when_env_var_empty(self):
        """When AUTH_URL is empty string, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_auth_url,
        )

        with patch.dict(os.environ, {'AUTH_URL': ''}):
            result = _get_auth_url()
            assert result is None

    def test_strips_whitespace_from_env_var(self):
        """When AUTH_URL has whitespace, strip it."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_auth_url,
        )

        with patch.dict(os.environ, {'AUTH_URL': '  https://auth.example.com  '}):
            result = _get_auth_url()
            assert result == 'https://auth.example.com'

    def test_returns_none_when_env_var_only_whitespace(self):
        """When AUTH_URL is only whitespace, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_auth_url,
        )

        with patch.dict(os.environ, {'AUTH_URL': '   '}):
            result = _get_auth_url()
            assert result is None


class TestGetFeatureFlags:
    """Test cases for _get_feature_flags helper function."""

    def test_returns_all_false_when_no_env_vars_set(self):
        """When no feature flag env vars are set, all flags default to False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            # Remove any existing feature flag env vars
            for var in [
                'ENABLE_BILLING',
                'HIDE_LLM_SETTINGS',
                'ENABLE_JIRA',
                'ENABLE_JIRA_DC',
                'ENABLE_LINEAR',
            ]:
                os.environ.pop(var, None)
            result = _get_feature_flags()
            assert result.enable_billing is False
            assert result.hide_llm_settings is False
            assert result.enable_jira is False
            assert result.enable_jira_dc is False
            assert result.enable_linear is False

    def test_enable_billing_true_when_env_var_true(self):
        """When ENABLE_BILLING is 'true', enable_billing flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_BILLING': 'true'}):
            result = _get_feature_flags()
            assert result.enable_billing is True

    def test_enable_billing_false_when_env_var_false(self):
        """When ENABLE_BILLING is 'false', enable_billing flag is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_BILLING': 'false'}):
            result = _get_feature_flags()
            assert result.enable_billing is False

    def test_enable_billing_false_when_env_var_other_value(self):
        """When ENABLE_BILLING is any value other than 'true', enable_billing is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_BILLING': 'yes'}):
            result = _get_feature_flags()
            assert result.enable_billing is False

    @pytest.mark.parametrize(
        'value,expected',
        [('true', True), ('1', True), ('TRUE', True), ('false', False), ('0', False)],
    )
    def test_enable_litellm_env_values(self, value, expected):
        """ENABLE_LEGACY_LITELLM accepts 'true' and '1' (older Helm charts use '1')."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_LEGACY_LITELLM': value}):
            assert _get_feature_flags().enable_litellm is expected

    def test_enable_litellm_defaults_true(self):
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        env = {k: v for k, v in os.environ.items() if k != 'ENABLE_LEGACY_LITELLM'}
        with patch.dict(os.environ, env, clear=True):
            assert _get_feature_flags().enable_litellm is True

    def test_hide_llm_settings_true_when_env_var_true(self):
        """When HIDE_LLM_SETTINGS is 'true', hide_llm_settings flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'HIDE_LLM_SETTINGS': 'true'}):
            result = _get_feature_flags()
            assert result.hide_llm_settings is True

    def test_enable_jira_true_when_env_var_true(self):
        """When ENABLE_JIRA is 'true', enable_jira flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_JIRA': 'true'}):
            result = _get_feature_flags()
            assert result.enable_jira is True

    def test_enable_jira_dc_true_when_env_var_true(self):
        """When ENABLE_JIRA_DC is 'true', enable_jira_dc flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_JIRA_DC': 'true'}):
            result = _get_feature_flags()
            assert result.enable_jira_dc is True

    def test_enable_linear_true_when_env_var_true(self):
        """When ENABLE_LINEAR is 'true', enable_linear flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_LINEAR': 'true'}):
            result = _get_feature_flags()
            assert result.enable_linear is True

    def test_allow_user_llm_configuration_true_when_env_var_unset(self):
        """OH_ALLOW_USER_LLM_CONFIGURATION defaults to True when unset.

        Critical: SaaS and existing installs never set this env var, so the
        BYOK editing UI must stay visible for them.
        """
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            result = _get_feature_flags()
            assert result.allow_user_llm_configuration is True

    def test_allow_user_llm_configuration_true_when_env_var_true(self):
        """When OH_ALLOW_USER_LLM_CONFIGURATION is 'true', the flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'OH_ALLOW_USER_LLM_CONFIGURATION': 'true'}):
            result = _get_feature_flags()
            assert result.allow_user_llm_configuration is True

    def test_allow_user_llm_configuration_false_when_env_var_false(self):
        """When OH_ALLOW_USER_LLM_CONFIGURATION is 'false', the flag is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'OH_ALLOW_USER_LLM_CONFIGURATION': 'false'}):
            result = _get_feature_flags()
            assert result.allow_user_llm_configuration is False

    def test_multiple_flags_can_be_set(self):
        """Multiple feature flags can be enabled simultaneously."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(
            os.environ,
            {
                'ENABLE_BILLING': 'true',
                'HIDE_LLM_SETTINGS': 'true',
                'ENABLE_JIRA': 'false',
                'ENABLE_LINEAR': 'true',
            },
        ):
            result = _get_feature_flags()
            assert result.enable_billing is True
            assert result.hide_llm_settings is True
            assert result.enable_jira is False
            assert result.enable_jira_dc is False
            assert result.enable_linear is True

    def test_enable_automations_true_by_default(self):
        """When ENABLE_AUTOMATIONS is unset, enable_automations defaults to True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop('ENABLE_AUTOMATIONS', None)
            result = _get_feature_flags()
            assert result.enable_automations is True

    def test_enable_automations_false_when_env_var_false(self):
        """When ENABLE_AUTOMATIONS is 'false', enable_automations flag is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_AUTOMATIONS': 'false'}):
            result = _get_feature_flags()
            assert result.enable_automations is False

    def test_enable_automations_true_when_env_var_true(self):
        """When ENABLE_AUTOMATIONS is 'true', enable_automations flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_AUTOMATIONS': 'true'}):
            result = _get_feature_flags()
            assert result.enable_automations is True

    def test_enable_acp_true_by_default(self):
        """When ENABLE_ACP is unset, enable_acp defaults to True.

        Keeps the ACP agent configuration UI (Settings > Agent) visible on
        SaaS and existing installs, matching Agent Canvas.
        """
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop('ENABLE_ACP', None)
            result = _get_feature_flags()
            assert result.enable_acp is True

    def test_enable_acp_false_when_env_var_false(self):
        """When ENABLE_ACP is 'false', enable_acp flag is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_ACP': 'false'}):
            result = _get_feature_flags()
            assert result.enable_acp is False

    def test_enable_acp_true_when_env_var_true(self):
        """When ENABLE_ACP is 'true', enable_acp flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_ACP': 'true'}):
            result = _get_feature_flags()
            assert result.enable_acp is True

    def test_enable_oauth_v2_login_false_by_default(self):
        """When ENABLE_OAUTH_V2_LOGIN is unset, enable_oauth_v2_login is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop('ENABLE_OAUTH_V2_LOGIN', None)
            result = _get_feature_flags()
            assert result.enable_oauth_v2_login is False

    def test_enable_oauth_v2_login_true_when_env_var_true(self):
        """When ENABLE_OAUTH_V2_LOGIN is 'true', enable_oauth_v2_login is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_OAUTH_V2_LOGIN': 'true'}):
            result = _get_feature_flags()
            assert result.enable_oauth_v2_login is True

    def test_enable_oauth_v2_login_true_when_env_var_is_one(self):
        """When ENABLE_OAUTH_V2_LOGIN is '1', enable_oauth_v2_login is True.

        Older Helm chart versions default boolean toggles to '1' rather than
        'true', so both forms must be accepted.
        """
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_OAUTH_V2_LOGIN': '1'}):
            result = _get_feature_flags()
            assert result.enable_oauth_v2_login is True

    def test_enable_oauth_v2_login_false_when_env_var_false(self):
        """When ENABLE_OAUTH_V2_LOGIN is 'false', enable_oauth_v2_login is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_OAUTH_V2_LOGIN': 'false'}):
            result = _get_feature_flags()
            assert result.enable_oauth_v2_login is False

    def test_enable_agent_canvas_banner_false_by_default(self):
        """When ENABLE_AGENT_CANVAS_BANNER is unset, the banner flag is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            result = _get_feature_flags()
            assert result.enable_agent_canvas_banner is False

    def test_enable_agent_canvas_banner_true_when_env_var_true(self):
        """When ENABLE_AGENT_CANVAS_BANNER is 'true', the banner flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_AGENT_CANVAS_BANNER': 'true'}):
            result = _get_feature_flags()
            assert result.enable_agent_canvas_banner is True

    def test_enable_agent_canvas_banner_true_when_env_var_one(self):
        """When ENABLE_AGENT_CANVAS_BANNER is '1', the banner flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_AGENT_CANVAS_BANNER': '1'}):
            result = _get_feature_flags()
            assert result.enable_agent_canvas_banner is True

    def test_enable_agent_canvas_banner_true_from_structured_env(self):
        """Structured web-client env can enable the Agent Canvas banner flag."""
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        with patch.dict(
            os.environ,
            {'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_CANVAS_BANNER': 'true'},
            clear=True,
        ):
            config = from_env(DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')

        assert config.feature_flags.enable_agent_canvas_banner is True

    def test_enable_super_admin_false_by_default(self):
        """When ENABLE_SUPER_ADMIN is unset, the Super Admin flag is False."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            result = _get_feature_flags()
            assert result.enable_super_admin is False

    def test_enable_super_admin_true_when_env_var_true(self):
        """When ENABLE_SUPER_ADMIN is 'true', the Super Admin flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_SUPER_ADMIN': 'true'}):
            result = _get_feature_flags()
            assert result.enable_super_admin is True

    def test_enable_super_admin_true_when_env_var_one(self):
        """When ENABLE_SUPER_ADMIN is '1', the Super Admin flag is True."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_SUPER_ADMIN': '1'}):
            result = _get_feature_flags()
            assert result.enable_super_admin is True

    def test_enable_super_admin_true_from_structured_env(self):
        """Structured web-client env can enable the Super Admin flag."""
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        with patch.dict(
            os.environ,
            {'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_SUPER_ADMIN': 'true'},
            clear=True,
        ):
            config = from_env(DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')

        assert config.feature_flags.enable_super_admin is True

    def test_enable_org_mcp_servers_false_by_default(self):
        """Without ENABLE_ORG_MCP_SERVERS the org MCP servers UI stays hidden."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {}, clear=True):
            result = _get_feature_flags()
            assert result.enable_org_mcp_servers is False

    def test_enable_org_mcp_servers_true_when_env_var_true(self):
        """ENABLE_ORG_MCP_SERVERS=true shows the org MCP servers UI."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_ORG_MCP_SERVERS': 'true'}):
            result = _get_feature_flags()
            assert result.enable_org_mcp_servers is True

    def test_enable_org_mcp_servers_true_when_env_var_one(self):
        """ENABLE_ORG_MCP_SERVERS=1 also enables the flag."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, {'ENABLE_ORG_MCP_SERVERS': '1'}):
            result = _get_feature_flags()
            assert result.enable_org_mcp_servers is True

    def test_enable_org_mcp_servers_true_from_structured_env(self):
        """OHE sets web-client flags in the structured form; that enables it too."""
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        with patch.dict(
            os.environ,
            {'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_ORG_MCP_SERVERS': 'true'},
            clear=True,
        ):
            config = from_env(DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')

        assert config.feature_flags.enable_org_mcp_servers is True

    def test_retired_onboarding_flag_in_structured_env_is_ignored(self):
        """A deployment that still sets the removed onboarding flag keeps its other flags."""
        # Arrange
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        env = {
            'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_ONBOARDING': 'true',
            'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_BILLING': 'true',
        }

        # Act
        with patch.dict(os.environ, env, clear=True):
            config = from_env(DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')

        # Assert
        feature_flags = config.feature_flags.model_dump()
        assert 'enable_onboarding' not in feature_flags
        assert feature_flags['enable_billing'] is True


class TestGetJiraDcServiceAccountConfig:
    """Test cases for Jira DC service-account web-client config helpers."""

    def test_managed_when_email_and_pat_are_set(self):
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_jira_dc_service_account_config_error,
            _get_jira_dc_service_account_email,
            _is_jira_dc_service_account_managed,
        )

        with patch.dict(
            os.environ,
            {
                'JIRA_DC_SERVICE_ACCOUNT_EMAIL': 'service@example.com',
                'JIRA_DC_SERVICE_ACCOUNT_PAT': 'pat',
            },
        ):
            assert _is_jira_dc_service_account_managed() is True
            assert _get_jira_dc_service_account_email() == 'service@example.com'
            assert _get_jira_dc_service_account_config_error() is None

    def test_config_error_when_partially_configured(self):
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_jira_dc_service_account_config_error,
            _get_jira_dc_service_account_email,
            _is_jira_dc_service_account_managed,
        )

        with patch.dict(
            os.environ,
            {
                'JIRA_DC_SERVICE_ACCOUNT_EMAIL': 'service@example.com',
                'JIRA_DC_SERVICE_ACCOUNT_PAT': '',
            },
        ):
            assert _is_jira_dc_service_account_managed() is False
            assert _get_jira_dc_service_account_email() is None
            assert 'partially configured' in (
                _get_jira_dc_service_account_config_error() or ''
            )


class TestGetMaintenanceStartTime:
    """Test cases for _get_maintenance_start_time helper function."""

    def test_returns_datetime_when_valid_iso_timestamp_set(self):
        """When MAINTENANCE_START_TIME is a valid ISO 8601 timestamp, return parsed datetime."""
        from datetime import datetime, timezone

        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_maintenance_start_time,
        )

        with patch.dict(os.environ, {'MAINTENANCE_START_TIME': '2026-03-15T10:00:00Z'}):
            result = _get_maintenance_start_time()
            assert result == datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)

    def test_returns_none_when_env_var_unset(self):
        """When MAINTENANCE_START_TIME is not set, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_maintenance_start_time,
        )

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop('MAINTENANCE_START_TIME', None)
            result = _get_maintenance_start_time()
            assert result is None

    def test_returns_none_when_env_var_empty(self):
        """When MAINTENANCE_START_TIME is empty string, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_maintenance_start_time,
        )

        with patch.dict(os.environ, {'MAINTENANCE_START_TIME': ''}):
            result = _get_maintenance_start_time()
            assert result is None

    def test_returns_none_when_env_var_invalid(self):
        """When MAINTENANCE_START_TIME is invalid format, return None (graceful fallback)."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_maintenance_start_time,
        )

        with patch.dict(
            os.environ, {'MAINTENANCE_START_TIME': 'not-a-valid-timestamp'}
        ):
            result = _get_maintenance_start_time()
            assert result is None

    def test_strips_whitespace_from_env_var(self):
        """When MAINTENANCE_START_TIME has whitespace, strip it before parsing."""
        from datetime import datetime, timezone

        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_maintenance_start_time,
        )

        with patch.dict(
            os.environ, {'MAINTENANCE_START_TIME': '  2026-03-15T10:00:00Z  '}
        ):
            result = _get_maintenance_start_time()
            assert result == datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)


class TestGetProvidersConfigured:
    """Test cases for _get_providers_configured helper function."""

    def test_returns_empty_list_when_no_env_vars_set(self):
        """When no provider env vars are set, return empty list."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {}, clear=True):
            # Remove any existing provider env vars
            for var in [
                'GITHUB_APP_CLIENT_ID',
                'GITLAB_APP_CLIENT_ID',
                'BITBUCKET_APP_CLIENT_ID',
                'BITBUCKET_DATA_CENTER_CLIENT_ID',
                'AZURE_DEVOPS_CLIENT_ID',
                'ENABLE_ENTERPRISE_SSO',
            ]:
                os.environ.pop(var, None)
            result = _get_providers_configured()
            assert result == []

    def test_includes_github_when_client_id_set(self):
        """When GITHUB_APP_CLIENT_ID is set, include GitHub in providers."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'GITHUB_APP_CLIENT_ID': 'some-client-id'}):
            result = _get_providers_configured()
            assert ProviderType.GITHUB in result

    def test_includes_gitlab_when_client_id_set(self):
        """When GITLAB_APP_CLIENT_ID is set, include GitLab in providers."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'GITLAB_APP_CLIENT_ID': 'some-client-id'}):
            result = _get_providers_configured()
            assert ProviderType.GITLAB in result

    def test_includes_bitbucket_when_client_id_set(self):
        """When BITBUCKET_APP_CLIENT_ID is set, include Bitbucket in providers."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'BITBUCKET_APP_CLIENT_ID': 'some-client-id'}):
            result = _get_providers_configured()
            assert ProviderType.BITBUCKET in result

    def test_includes_bitbucket_data_center_when_client_id_set(self):
        """When BITBUCKET_DATA_CENTER_CLIENT_ID is set, include BBDC in providers."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(
            os.environ, {'BITBUCKET_DATA_CENTER_CLIENT_ID': 'some-client-id'}
        ):
            result = _get_providers_configured()
            assert ProviderType.BITBUCKET_DATA_CENTER in result

    def test_includes_azure_devops_when_client_id_set(self):
        """When AZURE_DEVOPS_CLIENT_ID is set, include Azure DevOps in providers."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'AZURE_DEVOPS_CLIENT_ID': 'some-client-id'}):
            result = _get_providers_configured()
            assert ProviderType.AZURE_DEVOPS in result

    def test_includes_enterprise_sso_when_enabled(self):
        """When ENABLE_ENTERPRISE_SSO is set, include Enterprise SSO in providers."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'ENABLE_ENTERPRISE_SSO': 'true'}):
            result = _get_providers_configured()
            assert ProviderType.ENTERPRISE_SSO in result

    def test_excludes_provider_when_env_var_empty(self):
        """When env var is empty string, do not include provider."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'GITHUB_APP_CLIENT_ID': ''}):
            result = _get_providers_configured()
            assert ProviderType.GITHUB not in result

    def test_excludes_provider_when_env_var_only_whitespace(self):
        """When env var is only whitespace, do not include provider."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(os.environ, {'GITHUB_APP_CLIENT_ID': '   '}):
            result = _get_providers_configured()
            assert ProviderType.GITHUB not in result

    def test_includes_multiple_providers(self):
        """Multiple providers can be configured simultaneously."""
        from openhands.app_server.integrations.service_types import ProviderType
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_providers_configured,
        )

        with patch.dict(
            os.environ,
            {
                'GITHUB_APP_CLIENT_ID': 'github-id',
                'GITLAB_APP_CLIENT_ID': 'gitlab-id',
                'BITBUCKET_APP_CLIENT_ID': '',
                'BITBUCKET_DATA_CENTER_CLIENT_ID': 'bbdc-id',
                'AZURE_DEVOPS_CLIENT_ID': 'azure-id',
                'ENABLE_ENTERPRISE_SSO': 'enabled',
            },
        ):
            result = _get_providers_configured()
            assert ProviderType.GITHUB in result
            assert ProviderType.GITLAB in result
            assert ProviderType.BITBUCKET not in result
            assert ProviderType.BITBUCKET_DATA_CENTER in result
            assert ProviderType.AZURE_DEVOPS in result
            assert ProviderType.ENTERPRISE_SSO in result
            assert len(result) == 5


class TestGetGithubAppSlug:
    """Test cases for _get_github_app_slug helper function."""

    def test_returns_env_var_when_set(self):
        """When GITHUB_APP_SLUG is set, return that value."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_github_app_slug,
        )

        with patch.dict(os.environ, {'GITHUB_APP_SLUG': 'openhands-app'}):
            result = _get_github_app_slug()
            assert result == 'openhands-app'

    def test_returns_none_when_env_var_unset(self):
        """When GITHUB_APP_SLUG is not set, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_github_app_slug,
        )

        with patch.dict(os.environ, {}, clear=True):
            os.environ.pop('GITHUB_APP_SLUG', None)
            result = _get_github_app_slug()
            assert result is None

    def test_returns_none_when_env_var_empty(self):
        """When GITHUB_APP_SLUG is empty string, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_github_app_slug,
        )

        with patch.dict(os.environ, {'GITHUB_APP_SLUG': ''}):
            result = _get_github_app_slug()
            assert result is None

    def test_strips_whitespace_from_env_var(self):
        """When GITHUB_APP_SLUG has whitespace, strip it."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_github_app_slug,
        )

        with patch.dict(os.environ, {'GITHUB_APP_SLUG': '  openhands-app  '}):
            result = _get_github_app_slug()
            assert result == 'openhands-app'

    def test_returns_none_when_env_var_only_whitespace(self):
        """When GITHUB_APP_SLUG is only whitespace, return None."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_github_app_slug,
        )

        with patch.dict(os.environ, {'GITHUB_APP_SLUG': '   '}):
            result = _get_github_app_slug()
            assert result is None


class TestIsGitlabEnabled:
    """Test cases for _is_gitlab_enabled helper function."""

    def test_returns_true_when_gitlab_client_id_is_set(self):
        """GitLab is enabled when its OAuth client ID is configured."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _is_gitlab_enabled,
        )

        with patch.dict(os.environ, {'GITLAB_APP_CLIENT_ID': 'gitlab-client-id'}):
            assert _is_gitlab_enabled() is True

    def test_returns_false_when_gitlab_client_id_is_missing(self):
        """GitLab stays disabled when its OAuth client ID is absent."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _is_gitlab_enabled,
        )

        with patch.dict(os.environ, {}, clear=True):
            assert _is_gitlab_enabled() is False

    def test_returns_false_when_gitlab_client_id_is_whitespace(self):
        """GitLab stays disabled when its OAuth client ID is blank."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _is_gitlab_enabled,
        )

        with patch.dict(os.environ, {'GITLAB_APP_CLIENT_ID': '   '}):
            assert _is_gitlab_enabled() is False


class TestGetSlackEnabled:
    """Test cases for _get_slack_enabled helper function."""

    def test_returns_true_when_all_slack_env_vars_are_configured(self):
        """Slack is enabled only when all required env vars are configured."""
        from openhands.app_server.utils.slack_config import (
            is_slack_configured,
        )

        with patch.dict(
            os.environ,
            {
                'SLACK_WEBHOOKS_ENABLED': 'true',
                'SLACK_CLIENT_ID': 'client-id',
                'SLACK_CLIENT_SECRET': 'client-secret',
                'SLACK_SIGNING_SECRET': 'signing-secret',
            },
            clear=True,
        ):
            assert is_slack_configured() is True

    def test_returns_false_when_webhooks_are_disabled(self):
        """Slack stays disabled when the webhook feature flag is off."""
        from openhands.app_server.utils.slack_config import (
            is_slack_configured,
        )

        with patch.dict(
            os.environ,
            {
                'SLACK_WEBHOOKS_ENABLED': 'false',
                'SLACK_CLIENT_ID': 'client-id',
                'SLACK_CLIENT_SECRET': 'client-secret',
                'SLACK_SIGNING_SECRET': 'signing-secret',
            },
            clear=True,
        ):
            assert is_slack_configured() is False

    def test_returns_true_when_webhooks_enabled_is_set_to_1(self):
        """Slack is enabled when SLACK_WEBHOOKS_ENABLED is '1' (older chart format)."""
        from openhands.app_server.utils.slack_config import (
            is_slack_configured,
        )

        with patch.dict(
            os.environ,
            {
                'SLACK_WEBHOOKS_ENABLED': '1',
                'SLACK_CLIENT_ID': 'client-id',
                'SLACK_CLIENT_SECRET': 'client-secret',
                'SLACK_SIGNING_SECRET': 'signing-secret',
            },
            clear=True,
        ):
            assert is_slack_configured() is True

    def test_returns_false_when_a_required_slack_secret_is_missing(self):
        """Slack stays disabled when one of the required credentials is missing."""
        from openhands.app_server.utils.slack_config import (
            is_slack_configured,
        )

        with patch.dict(
            os.environ,
            {
                'SLACK_WEBHOOKS_ENABLED': 'true',
                'SLACK_CLIENT_ID': 'client-id',
                'SLACK_CLIENT_SECRET': '',
                'SLACK_SIGNING_SECRET': 'signing-secret',
            },
            clear=True,
        ):
            assert is_slack_configured() is False


class TestGetEmailEnabled:
    """Test cases for _get_email_enabled helper function."""

    def test_returns_true_when_smtp_is_configured(self):
        """Email is enabled when the SMTP integration is configured."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_email_enabled,
        )

        with (
            patch(
                'server.services.smtp_email_service.SMTPEmailService.is_configured',
                return_value=True,
            ),
            patch(
                'server.services.email_service.EmailService.is_configured',
                return_value=False,
            ),
        ):
            assert _get_email_enabled() is True

    def test_returns_true_when_resend_is_configured(self):
        """Email is enabled when the Resend integration is configured."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_email_enabled,
        )

        with (
            patch(
                'server.services.smtp_email_service.SMTPEmailService.is_configured',
                return_value=False,
            ),
            patch(
                'server.services.email_service.EmailService.is_configured',
                return_value=True,
            ),
        ):
            assert _get_email_enabled() is True

    def test_returns_false_when_email_services_not_configured(self):
        """Email stays disabled when SMTP and Resend are missing."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_email_enabled,
        )

        with (
            patch(
                'server.services.smtp_email_service.SMTPEmailService.is_configured',
                return_value=False,
            ),
            patch(
                'server.services.email_service.EmailService.is_configured',
                return_value=False,
            ),
        ):
            assert _get_email_enabled() is False


class TestEmailChangeEnabled:
    def test_defaults_to_true(self):
        from openhands.app_server.web_client.email_change_config import (
            is_email_change_enabled,
        )

        with patch.dict(os.environ, {}, clear=True):
            assert is_email_change_enabled() is True

    def test_returns_false_when_disabled(self):
        from openhands.app_server.web_client.email_change_config import (
            is_email_change_enabled,
        )

        with patch.dict(os.environ, {'EMAIL_CHANGE_ENABLED': 'false'}):
            assert is_email_change_enabled() is False

    def test_accepts_one_as_enabled(self):
        from openhands.app_server.web_client.email_change_config import (
            is_email_change_enabled,
        )

        with patch.dict(os.environ, {'EMAIL_CHANGE_ENABLED': '1'}):
            assert is_email_change_enabled() is True

    def test_structured_web_client_env_disables_ui(self):
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        with patch.dict(
            os.environ,
            {'OH_WEB_CLIENT_EMAIL_CHANGE_ENABLED': 'false'},
            clear=True,
        ):
            config = from_env(DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')

        assert config.email_change_enabled is False


class TestUserProvisioningEnabled:
    """Tests for user_provisioning_enabled in the web client config."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('route_registered', [True, False])
    async def test_reports_whether_provision_user_route_is_registered(
        self, route_registered
    ):
        """The config mirrors the switch that registers provision-user."""
        # Arrange
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeFeatureFlagService:
            async def resolve(self, key, default=None):
                return False

            async def get_global_flags(self):
                return {}

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        with (
            patch(
                'server.services.feature_flag_service.feature_flag_service',
                _FakeFeatureFlagService(),
            ),
            patch('server.constants.USER_PROVISIONING_ENABLED', route_registered),
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
        ):
            injector = mod.DefaultWebClientConfigInjector()

            # Act
            config = await injector.get_web_client_config()

        # Assert
        assert config.user_provisioning_enabled is route_registered


class TestRequireVerifiedEmails:
    """Tests for require_verified_emails in the web client config."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('required', [True, False])
    async def test_mirrors_require_verified_emails_switch(self, required):
        """The UI only restricts unverified users when the server does."""
        # Arrange
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeFeatureFlagService:
            async def resolve(self, key, default=None):
                return False

            async def get_global_flags(self):
                return {}

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        with (
            patch(
                'server.services.feature_flag_service.feature_flag_service',
                _FakeFeatureFlagService(),
            ),
            patch('server.constants.REQUIRE_VERIFIED_EMAILS', required),
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
        ):
            injector = mod.DefaultWebClientConfigInjector()

            # Act
            config = await injector.get_web_client_config()

        # Assert
        assert config.require_verified_emails is required


class TestGetJiraOauthEnabled:
    """Tests for _get_jira_oauth_enabled."""

    def test_defaults_to_true_when_env_var_unset(self):
        """OAuth linking is the default so SaaS behavior is unchanged."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_jira_oauth_enabled,
        )

        with patch.dict(os.environ, {}, clear=True):
            assert _get_jira_oauth_enabled() is True

    def test_false_when_env_var_disabled(self):
        """JIRA_ENABLE_OAUTH=0 signals email-match mode to the web client."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_jira_oauth_enabled,
        )

        with patch.dict(os.environ, {'JIRA_ENABLE_OAUTH': '0'}):
            assert _get_jira_oauth_enabled() is False


class TestGetDbFeatureFlags:
    """Tests for _get_db_feature_flags.

    The helper must degrade gracefully when the enterprise feature-flag service
    is absent (OSS) or errors, returning an empty map so the unauthenticated
    config endpoint never breaks.
    """

    @pytest.mark.asyncio
    async def test_returns_empty_when_enterprise_service_absent(self):
        """When the enterprise service module cannot be imported, return {}."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        # Force the lazy import to fail by patching __import__ for the module.
        with patch(
            'builtins.__import__',
            side_effect=ImportError('no enterprise package'),
        ):
            result = await mod._get_db_feature_flags()
        assert result == {}

    @pytest.mark.asyncio
    async def test_returns_global_flags_when_available(self):
        """When the enterprise service is present, return its global flags."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def get_global_flags(self):
                return {'new_global_thing': True}

        # Patch the lazy import target that the helper uses.
        import sys
        import types

        fake_module = types.ModuleType('server.services.feature_flag_service')
        fake_module.feature_flag_service = _FakeService()
        with patch.dict(
            sys.modules, {'server.services.feature_flag_service': fake_module}
        ):
            result = await mod._get_db_feature_flags()
        assert result == {'new_global_thing': True}

    @pytest.mark.asyncio
    async def test_returns_empty_on_db_error(self):
        """A runtime error from the service must not break the endpoint."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _BrokenService:
            async def get_global_flags(self):
                raise RuntimeError('db down')

        import sys
        import types

        fake_module = types.ModuleType('server.services.feature_flag_service')
        fake_module.feature_flag_service = _BrokenService()
        with patch.dict(
            sys.modules, {'server.services.feature_flag_service': fake_module}
        ):
            result = await mod._get_db_feature_flags()
        assert result == {}


class TestResolveFlag:
    """Tests for the generic _resolve_flag helper.

    Flags are unified with the DB-backed default-flag pattern: the feature
    flag service's ``resolve`` is authoritative (DB row, falling back to the
    registered default), and imports that fail (OSS installs without the
    enterprise service) degrade to the env value.
    """

    def _fake_service_module(self, service):
        import sys
        import types

        fake_module = types.ModuleType('server.services.feature_flag_service')
        fake_module.feature_flag_service = service
        return patch.dict(
            sys.modules, {'server.services.feature_flag_service': fake_module}
        )

    @pytest.mark.asyncio
    async def test_resolve_true_overrides_env_false(self):
        """The service resolution wins over the env-var fallback."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def resolve(self, key):
                assert key == 'SOME_FLAG'
                return True

        with self._fake_service_module(_FakeService()):
            result = await mod._resolve_flag('SOME_FLAG', env_fallback=False)
        assert result is True

    @pytest.mark.asyncio
    async def test_resolve_false_overrides_env_true(self):
        """The service resolution wins over the env-var fallback."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def resolve(self, key):
                return False

        with self._fake_service_module(_FakeService()):
            result = await mod._resolve_flag('SOME_FLAG', env_fallback=True)
        assert result is False

    @pytest.mark.asyncio
    async def test_falls_back_to_env_when_service_absent(self):
        """OSS installs without the enterprise service use the env value."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        with patch(
            'builtins.__import__',
            side_effect=ImportError('no enterprise package'),
        ):
            assert await mod._resolve_flag('SOME_FLAG', env_fallback=True) is True
            assert await mod._resolve_flag('SOME_FLAG', env_fallback=False) is False

    @pytest.mark.asyncio
    async def test_get_web_client_config_applies_resolved_billing_flag(self):
        """get_web_client_config surfaces the DB-resolved enable_billing."""
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def resolve(self, key, default=None):
                return True

            async def get_global_flags(self):
                return {'ENABLE_BILLING': True}

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        with (
            # Outermost: patch.dict(sys.modules) would otherwise evict the module this caches.
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.dict(os.environ, {'ENABLE_BILLING': 'false'}),
            self._fake_service_module(_FakeService()),
        ):
            injector = mod.DefaultWebClientConfigInjector()
            config = await injector.get_web_client_config()
        assert config.feature_flags.enable_billing is True

    @pytest.mark.asyncio
    async def test_get_web_client_config_forces_byok_when_litellm_off(self):
        """ENABLE_LEGACY_LITELLM off forces allow_user_llm_configuration on, even
        when OH_ALLOW_USER_LLM_CONFIGURATION is false: otherwise an install
        with both off has no LLM source at all."""
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def resolve(self, key, default=None):
                return False

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.dict(
                os.environ,
                {
                    'ENABLE_LEGACY_LITELLM': 'false',
                    'OH_ALLOW_USER_LLM_CONFIGURATION': 'false',
                },
            ),
            self._fake_service_module(_FakeService()),
        ):
            injector = mod.DefaultWebClientConfigInjector()
            config = await injector.get_web_client_config()
        assert config.feature_flags.allow_user_llm_configuration is True

    @pytest.mark.asyncio
    async def test_get_web_client_config_keeps_byok_off_when_litellm_on(self):
        """ENABLE_LEGACY_LITELLM on leaves OH_ALLOW_USER_LLM_CONFIGURATION=false
        unchanged (unchanged behavior)."""
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def resolve(self, key, default=None):
                return False

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.dict(
                os.environ,
                {
                    'ENABLE_LEGACY_LITELLM': 'true',
                    'OH_ALLOW_USER_LLM_CONFIGURATION': 'false',
                },
            ),
            self._fake_service_module(_FakeService()),
        ):
            injector = mod.DefaultWebClientConfigInjector()
            config = await injector.get_web_client_config()
        assert config.feature_flags.allow_user_llm_configuration is False

    @pytest.mark.asyncio
    async def test_get_web_client_config_keeps_byok_off_when_litellm_unset(self):
        """ENABLE_LEGACY_LITELLM unset defaults to enabled, so
        OH_ALLOW_USER_LLM_CONFIGURATION=false stays false (unchanged
        behavior for existing installs)."""
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeService:
            async def resolve(self, key, default=None):
                return False

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        env = {k: v for k, v in os.environ.items() if k != 'ENABLE_LEGACY_LITELLM'}
        env['OH_ALLOW_USER_LLM_CONFIGURATION'] = 'false'
        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.dict(os.environ, env, clear=True),
            self._fake_service_module(_FakeService()),
        ):
            injector = mod.DefaultWebClientConfigInjector()
            config = await injector.get_web_client_config()
        assert config.feature_flags.allow_user_llm_configuration is False

    @pytest.mark.asyncio
    async def test_get_web_client_config_resolves_litellm_from_structured_env(self):
        """A structured OH_WEB_CLIENT_FEATURE_FLAGS_* env var (e.g. the
        Replicated chart) builds feature_flags field-by-field, so an untouched
        enable_litellm field would otherwise fall back to the pydantic
        default (True) and miss plain ENABLE_LEGACY_LITELLM=false. get_web_client_config
        must still see it off, and BYOK must still be forced on."""
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        class _FakeService:
            async def resolve(self, key, default=None):
                return False

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.dict(
                os.environ,
                {
                    'ENABLE_LEGACY_LITELLM': 'false',
                    'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_BILLING': 'false',
                    'OH_WEB_CLIENT_FEATURE_FLAGS_ALLOW_USER_LLM_CONFIGURATION': (
                        'false'
                    ),
                },
            ),
            self._fake_service_module(_FakeService()),
        ):
            injector = from_env(DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')
            config = await injector.get_web_client_config()
        assert config.feature_flags.enable_litellm is False
        assert config.feature_flags.allow_user_llm_configuration is True


@pytest.fixture
def flag_db(async_session_maker):
    """Run the real feature flag service against the test database."""
    from server.services.feature_flag_service import FeatureFlagService

    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()
    with patch('storage.feature_flag_store.a_session_maker', async_session_maker):
        yield
    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()


class TestEnableServiceAccounts:
    """enable_service_accounts resolves from the ENABLE_SERVICE_ACCOUNTS
    database flag first, then from the env var of the same name.

    The feature flag service runs for real against the test database; only
    the global config and the unrelated integrated-IDP lookup are stubbed.
    """

    @pytest.mark.parametrize(
        ('env', 'expected'),
        [
            ({}, False),
            ({'ENABLE_SERVICE_ACCOUNTS': 'true'}, True),
            ({'ENABLE_SERVICE_ACCOUNTS': '1'}, True),
            ({'ENABLE_SERVICE_ACCOUNTS': 'false'}, False),
        ],
    )
    def test_env_fallback(self, env, expected):
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        with patch.dict(os.environ, env):
            if not env:
                os.environ.pop('ENABLE_SERVICE_ACCOUNTS', None)
            assert _get_feature_flags().enable_service_accounts is expected

    async def _config(self, env_value: str | None):
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        env = {} if env_value is None else {'ENABLE_SERVICE_ACCOUNTS': env_value}
        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.object(mod, '_resolve_enable_integrated_idp', return_value=False),
            patch.dict(os.environ, env),
        ):
            if env_value is None:
                os.environ.pop('ENABLE_SERVICE_ACCOUNTS', None)
            injector = mod.DefaultWebClientConfigInjector()
            return await injector.get_web_client_config()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('env_value', 'expected'), [(None, False), ('false', False), ('true', True)]
    )
    async def test_env_var_when_no_row(self, flag_db, env_value, expected):
        config = await self._config(env_value)
        assert config.feature_flags.enable_service_accounts is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('row_enabled', 'env_value'), [(True, 'false'), (True, None), (False, 'true')]
    )
    async def test_database_row_wins(self, flag_db, row_enabled, env_value):
        from storage.feature_flag_store import FeatureFlagStore

        await FeatureFlagStore.create_flag(
            key='ENABLE_SERVICE_ACCOUNTS', enabled=row_enabled
        )
        config = await self._config(env_value)
        assert config.feature_flags.enable_service_accounts is row_enabled

    @pytest.mark.asyncio
    async def test_toggle_takes_effect_without_restart(self, flag_db):
        """A row change shows up on the same injector after invalidation."""
        from server.services.feature_flag_service import feature_flag_service
        from storage.feature_flag_store import FeatureFlagStore

        assert (await self._config(None)).feature_flags.enable_service_accounts is False
        await FeatureFlagStore.create_flag(key='ENABLE_SERVICE_ACCOUNTS', enabled=True)
        feature_flag_service.invalidate('ENABLE_SERVICE_ACCOUNTS')
        assert (await self._config(None)).feature_flags.enable_service_accounts is True
        await FeatureFlagStore.update_flag(key='ENABLE_SERVICE_ACCOUNTS', enabled=False)
        feature_flag_service.invalidate('ENABLE_SERVICE_ACCOUNTS')
        assert (await self._config(None)).feature_flags.enable_service_accounts is False


class TestGithubScopeRepoSearchToInstallations:
    """github_scope_repo_search_to_installations resolves from the
    GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS database flag first, then from
    the env var of the same name.

    The flag store is stubbed with a row or no row; the flag service runs for
    real. The service-accounts tests above cover it against the test database.
    """

    _KEY = 'GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS'

    @pytest.mark.parametrize(
        ('env_value', 'expected'),
        [(None, False), ('false', False), ('0', False), ('true', True), ('1', True)],
    )
    def test_env_fallback(self, env_value, expected):
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_feature_flags,
        )

        env = {} if env_value is None else {self._KEY: env_value}
        with patch.dict(os.environ, env):
            if env_value is None:
                os.environ.pop(self._KEY, None)
            flags = _get_feature_flags()

        assert flags.github_scope_repo_search_to_installations is expected

    async def _scope_flag(self, env_value: str | None, row_enabled: bool | None):
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )
        from server.services.feature_flag_service import FeatureFlagService
        from storage.feature_flag import FeatureFlag

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        row = (
            None
            if row_enabled is None
            else FeatureFlag(key=self._KEY, enabled=row_enabled, description=None)
        )
        FeatureFlagService._cache.clear()
        FeatureFlagService._global_cache.clear()
        env = {} if env_value is None else {self._KEY: env_value}
        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.object(mod, '_resolve_enable_integrated_idp', return_value=False),
            patch.object(mod, '_get_db_feature_flags', return_value={}),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.get_flag',
                new_callable=AsyncMock,
                return_value=row,
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch.dict(os.environ, env),
        ):
            if env_value is None:
                os.environ.pop(self._KEY, None)
            injector = mod.DefaultWebClientConfigInjector()
            config = await injector.get_web_client_config()
        FeatureFlagService._cache.clear()
        FeatureFlagService._global_cache.clear()
        return config.feature_flags.github_scope_repo_search_to_installations

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('env_value', 'expected'), [(None, False), ('false', False), ('true', True)]
    )
    async def test_env_var_when_no_row(self, env_value, expected):
        assert await self._scope_flag(env_value, None) is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('row_enabled', 'env_value'), [(True, 'false'), (True, None), (False, 'true')]
    )
    async def test_database_row_wins(self, row_enabled, env_value):
        assert await self._scope_flag(env_value, row_enabled) is row_enabled


_AGENT_PROFILES_FLAGS = (
    'enable_agent_profiles_page',
    'enable_agent_context_page',
    'enable_org_agent_profiles',
)
_ORG_MCP_SERVERS_FLAGS = ('enable_org_mcp_servers',)
_SWITCH_FLAGS = _AGENT_PROFILES_FLAGS + _ORG_MCP_SERVERS_FLAGS
_FACTORIES_FLAGS = ('enable_factories',)
_CANVAS_APPS_FLAGS = ('enable_canvas_apps',)
_ORG_SANDBOX_SPECS_FLAGS = ('enable_org_sandbox_specs',)
_AUDIT_LOG_FLAGS = ('enable_audit_log',)
_ALL_FLAGS = (
    _SWITCH_FLAGS
    + _FACTORIES_FLAGS
    + _CANVAS_APPS_FLAGS
    + _ORG_SANDBOX_SPECS_FLAGS
    + _AUDIT_LOG_FLAGS
)


def _structured_switch_env(value: str) -> dict[str, str]:
    """The env form the Replicated admin console options set."""
    return {
        f'OH_WEB_CLIENT_FEATURE_FLAGS_{flag.upper()}': value for flag in _SWITCH_FLAGS
    }


class TestInstanceFeatureSwitches:
    """The Agent Profiles and Organization MCP Servers flags resolve from the
    ENABLE_AGENT_PROFILES and ENABLE_ORG_MCP_SERVERS database flags first, then
    from the value the environment gave each web-client flag. Factories,
    Agent Canvas Apps, org-managed Sandbox Specs and the Audit Log resolve from
    the ENABLE_FACTORIES, ENABLE_CANVAS_APPS, ENABLE_ORG_SANDBOX_SPECS and
    ENABLE_AUDIT_LOG database flags only.

    The feature flag service runs for real against the test database; only
    the global config and the unrelated integrated-IDP lookup are stubbed.
    """

    async def _flags(self, env: dict[str, str]) -> dict[str, bool]:
        """The switch flags as the config endpoint reports them under ``env``."""
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        bare_names = {flag.upper() for flag in _ALL_FLAGS}
        clean_env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith('OH_WEB_CLIENT_') and name not in bare_names
        }
        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.object(mod, '_resolve_enable_integrated_idp', return_value=False),
            patch.dict(os.environ, {**clean_env, **env}, clear=True),
        ):
            injector = from_env(mod.DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')
            config = await injector.get_web_client_config()
        return config.feature_flags.model_dump(include=set(_ALL_FLAGS))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('env', 'expected_on'),
        [
            ({}, ()),
            (_structured_switch_env('true'), _SWITCH_FLAGS),
            ({flag.upper(): 'true' for flag in _SWITCH_FLAGS}, _SWITCH_FLAGS),
            ({'ENABLE_AGENT_CONTEXT_PAGE': 'true'}, ('enable_agent_context_page',)),
            (
                {
                    'ENABLE_FACTORIES': 'true',
                    'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_FACTORIES': 'true',
                },
                (),
            ),
            (
                {
                    'ENABLE_CANVAS_APPS': 'true',
                    'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_CANVAS_APPS': 'true',
                },
                (),
            ),
            (
                {
                    'ENABLE_ORG_SANDBOX_SPECS': 'true',
                    'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_ORG_SANDBOX_SPECS': 'true',
                },
                (),
            ),
            (
                {
                    'ENABLE_AUDIT_LOG': 'true',
                    'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AUDIT_LOG': 'true',
                },
                (),
            ),
        ],
        ids=[
            'unset',
            'structured-env-on',
            'bare-env-on',
            'one-bare-flag-on',
            'factories-env-ignored',
            'canvas-apps-env-ignored',
            'org-sandbox-specs-env-ignored',
            'audit-log-env-ignored',
        ],
    )
    async def test_env_value_when_no_row(self, flag_db, env, expected_on):
        # Act
        flags = await self._flags(env)

        # Assert
        assert flags == {flag: flag in expected_on for flag in _ALL_FLAGS}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('row_enabled', 'env_value'), [(True, 'false'), (False, 'true')]
    )
    async def test_database_row_wins(self, flag_db, row_enabled, env_value):
        # Arrange
        from storage.feature_flag_store import FeatureFlagStore

        await FeatureFlagStore.create_flag(
            key='ENABLE_AGENT_PROFILES', enabled=row_enabled
        )
        await FeatureFlagStore.create_flag(
            key='ENABLE_ORG_MCP_SERVERS', enabled=row_enabled
        )
        await FeatureFlagStore.create_flag(key='ENABLE_FACTORIES', enabled=row_enabled)
        await FeatureFlagStore.create_flag(
            key='ENABLE_CANVAS_APPS', enabled=row_enabled
        )
        await FeatureFlagStore.create_flag(
            key='ENABLE_ORG_SANDBOX_SPECS', enabled=row_enabled
        )
        await FeatureFlagStore.create_flag(key='ENABLE_AUDIT_LOG', enabled=row_enabled)

        # Act
        flags = await self._flags(
            {
                **_structured_switch_env(env_value),
                'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_FACTORIES': env_value,
                'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_CANVAS_APPS': env_value,
                'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_ORG_SANDBOX_SPECS': env_value,
                'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AUDIT_LOG': env_value,
            }
        )

        # Assert
        assert flags == dict.fromkeys(_ALL_FLAGS, row_enabled)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('key', 'switched_on'),
        [
            ('ENABLE_AGENT_PROFILES', _AGENT_PROFILES_FLAGS),
            ('ENABLE_ORG_MCP_SERVERS', _ORG_MCP_SERVERS_FLAGS),
            ('ENABLE_FACTORIES', _FACTORIES_FLAGS),
            ('ENABLE_CANVAS_APPS', _CANVAS_APPS_FLAGS),
            ('ENABLE_ORG_SANDBOX_SPECS', _ORG_SANDBOX_SPECS_FLAGS),
            ('ENABLE_AUDIT_LOG', _AUDIT_LOG_FLAGS),
        ],
    )
    async def test_switch_turns_on_only_its_own_flags(self, flag_db, key, switched_on):
        # Arrange
        from storage.feature_flag_store import FeatureFlagStore

        await FeatureFlagStore.create_flag(key=key, enabled=True)

        # Act
        flags = await self._flags({})

        # Assert
        assert flags == {flag: flag in switched_on for flag in _ALL_FLAGS}

    @pytest.mark.asyncio
    @pytest.mark.parametrize('env_value', [True, False])
    async def test_env_value_when_service_absent(self, env_value):
        """OSS installs without the enterprise service keep the env value."""
        # Arrange
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        # Act
        with patch(
            'builtins.__import__',
            side_effect=ImportError('no enterprise package'),
        ):
            result = await mod._resolve_flag_or_env('SOME_FLAG', env_value)

        # Assert
        assert result is env_value


class TestSecretProxyFlag:
    """``enable_secret_proxy`` is the Super Admin Instance switch of the
    ENABLE_SECRET_PROXY database flag only, like ``enable_factories``: no env
    input, and the org allowlist rules do not turn it off.
    ``secret_proxy_transport_configured`` follows the operator's env."""

    async def _flags(self, monkeypatch, env):
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        monkeypatch.delenv('SECRET_PROXY_ENABLED', raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.object(mod, '_resolve_enable_integrated_idp', return_value=False),
        ):
            config = await mod.DefaultWebClientConfigInjector().get_web_client_config()
        return config.feature_flags

    @pytest.mark.asyncio
    async def test_off_by_default_even_with_the_transport(self, flag_db, monkeypatch):
        # Act
        flags = await self._flags(monkeypatch, _SECRET_PROXY_TRANSPORT_ENV)

        # Assert
        assert flags.enable_secret_proxy is False
        assert flags.secret_proxy_transport_configured is True

    @pytest.mark.asyncio
    async def test_instance_switch_with_an_allowlist_rule_reads_on(
        self, flag_db, monkeypatch
    ):
        # Arrange
        from storage.feature_flag import FeatureFlagRuleEffect
        from storage.feature_flag_store import FeatureFlagStore

        await FeatureFlagStore.create_flag(key='ENABLE_SECRET_PROXY', enabled=True)
        await FeatureFlagStore.create_rule(
            'ENABLE_SECRET_PROXY',
            FeatureFlagRuleEffect.INCLUDE,
            org_id=str(uuid.uuid4()),
        )

        # Act
        flags = await self._flags(monkeypatch, {})

        # Assert
        assert flags.enable_secret_proxy is True
        assert flags.secret_proxy_transport_configured is False


_SECRET_PROXY_TRANSPORT_ENV = {
    'SECRET_PROXY_ENABLED': 'true',
    'SECRET_PROXY_CONTROL_TOKEN': 'test-control-token',
}


class TestResolveEnableIntegratedIdp:
    """Tests for _resolve_enable_integrated_idp and its wiring into feature_flags.

    enable_integrated_idp lives on WebClientFeatureFlags (not as a top-level
    WebClientConfig field) so it behaves like the other feature flags the
    frontend reads from ``config.feature_flags``.

    Like ``TestResolveFlag`` above, a lightweight fake module is injected into
    ``sys.modules`` instead of importing the real ``server.routes.idp``:
    that module pulls in the full SaaS DB-model graph, which is unnecessary
    here and can collide with other tests' SQLAlchemy metadata when this file
    is run in isolation.
    """

    def _fake_idp_module(self, is_idp_available):
        import sys
        import types

        fake_module = types.ModuleType('server.routes.idp')
        fake_module.is_idp_available = is_idp_available
        return patch.dict(sys.modules, {'server.routes.idp': fake_module})

    def _fake_feature_flag_service_module(self):
        """Stub out server.services.feature_flag_service too.

        get_web_client_config also calls _get_db_feature_flags, which
        imports this module for real unless faked. A real import here pulls
        in the SaaS storage/DB-model graph, which is unnecessary for this
        test and can collide with SQLAlchemy declarative registration done
        elsewhere in the test session.
        """
        import sys
        import types

        class _FakeService:
            async def get_global_flags(self):
                return {}

            async def resolve(self, key, default=None):
                # Mirrors the env-var fallback _resolve_flag would otherwise
                # use; irrelevant to this test, which only asserts on
                # enable_integrated_idp.
                return False

        fake_module = types.ModuleType('server.services.feature_flag_service')
        fake_module.feature_flag_service = _FakeService()
        return patch.dict(
            sys.modules, {'server.services.feature_flag_service': fake_module}
        )

    @pytest.mark.asyncio
    async def test_delegates_to_is_idp_available(self):
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        async def _available():
            return True

        with self._fake_idp_module(_available):
            assert await mod._resolve_enable_integrated_idp() is True

    @pytest.mark.asyncio
    async def test_returns_false_on_import_error(self):
        """OSS installs without the enterprise dev-idp module default to False."""
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        with patch(
            'builtins.__import__',
            side_effect=ImportError('no enterprise package'),
        ):
            assert await mod._resolve_enable_integrated_idp() is False

    @pytest.mark.asyncio
    async def test_get_web_client_config_surfaces_flag_under_feature_flags(self):
        """The resolved value lands on feature_flags.enable_integrated_idp,
        not on a top-level WebClientConfig field."""
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        async def _available():
            return True

        with (
            self._fake_idp_module(_available),
            self._fake_feature_flag_service_module(),
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
        ):
            injector = mod.DefaultWebClientConfigInjector()
            config = await injector.get_web_client_config()
        assert config.feature_flags.enable_integrated_idp is True
        assert not hasattr(config, 'integrated_idp_enabled')


class TestSurfacedACPProviders:
    """The web-client config emits exactly the harnesses Cloud offers.

    The SDK registry widens with every harness it adds upstream; a bump must
    not change what Settings -> Agent renders.
    """

    def test_config_emits_exactly_the_declared_set(self):
        from openhands.app_server.acp_providers import SURFACED_ACP_PROVIDERS
        from openhands.app_server.web_client.default_web_client_config_injector import (
            DefaultWebClientConfigInjector,
        )

        injector = DefaultWebClientConfigInjector()

        assert [p.key for p in injector.acp_providers] == list(SURFACED_ACP_PROVIDERS)

    def test_declared_set_is_a_subset_of_the_sdk_registry(self):
        """An upstream rename or removal breaks loudly; an addition is a no-op."""
        from openhands.app_server.acp_providers import SURFACED_ACP_PROVIDERS
        from openhands.sdk.settings import ACP_PROVIDERS

        assert set(SURFACED_ACP_PROVIDERS) <= set(ACP_PROVIDERS)

    def test_config_carries_no_curated_model_lists(self):
        """The SDK registry dropped its model lists in 1.59.0; the agent's
        session reports models instead (``AppConversation.acp_available_models``)."""
        from openhands.app_server.web_client.web_client_models import (
            ACPProviderConfig,
        )

        assert {'default_model', 'available_models'}.isdisjoint(
            ACPProviderConfig.model_fields
        )


class TestGetProviderDefaultHosts:
    """Test cases for _get_provider_default_hosts helper function."""

    def test_includes_bitbucket_data_center_host_when_env_var_set(self):
        """The Bitbucket Data Center host comes from BITBUCKET_DATA_CENTER_HOST."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_provider_default_hosts,
        )

        with patch.dict(
            os.environ, {'BITBUCKET_DATA_CENTER_HOST': ' bitbucket.acme.dev '}
        ):
            result = _get_provider_default_hosts()

        assert result['bitbucket_data_center'] == 'bitbucket.acme.dev'

    def test_omits_bitbucket_data_center_when_env_var_unset(self):
        """Without BITBUCKET_DATA_CENTER_HOST there is no Bitbucket Data Center host."""
        from openhands.app_server.web_client.default_web_client_config_injector import (
            _get_provider_default_hosts,
        )

        with patch.dict(os.environ, {}, clear=True):
            result = _get_provider_default_hosts()

        assert 'bitbucket_data_center' not in result


async def _config_with_flag_row(
    key: str,
    row_enabled: bool | None,
    env: dict[str, str],
    unset: tuple[str, ...] = (),
    read_error: Exception | None = None,
):
    """Build the web-client config with ``key``'s database row stubbed.

    ``row_enabled`` None means the Super Admin never saved the switch (no
    row). Every other flag has no row. ``read_error`` makes reading ``key``
    fail. The feature flag service runs for real.
    """
    from openhands.app_server.types import AppMode
    from openhands.app_server.web_client import (
        default_web_client_config_injector as mod,
    )
    from server.services.feature_flag_service import FeatureFlagService
    from storage.feature_flag import FeatureFlag

    class _FakeGlobalConfig:
        app_mode = AppMode.SAAS

    async def _get_flag(flag_key, session=None):
        if flag_key == key and read_error is not None:
            raise read_error
        if flag_key != key or row_enabled is None:
            return None
        return FeatureFlag(key=key, enabled=row_enabled, description=None)

    FeatureFlagService._cache.clear()
    FeatureFlagService._global_cache.clear()
    try:
        with (
            patch(
                'openhands.app_server.config.get_global_config',
                return_value=_FakeGlobalConfig(),
            ),
            patch.object(mod, '_resolve_enable_integrated_idp', return_value=False),
            patch.object(mod, '_get_db_feature_flags', return_value={}),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.get_flag',
                side_effect=_get_flag,
            ),
            patch(
                'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch.dict(os.environ, env),
        ):
            for name in unset:
                os.environ.pop(name, None)
            injector = mod.DefaultWebClientConfigInjector()
            return await injector.get_web_client_config()
    finally:
        FeatureFlagService._cache.clear()
        FeatureFlagService._global_cache.clear()


class TestAllowSelfServiceOrgCreation:
    """allow_self_service_org_creation follows the OPEN_ORG_CREATION_ENABLED
    database flag (the Super Admin switch) once saved, and the env var of the
    same name before that. POST /api/organizations reads the same value.
    """

    _KEY = 'OPEN_ORG_CREATION_ENABLED'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('env_value', 'expected'),
        [(None, False), ('false', False), ('0', False), ('true', True), ('1', True)],
    )
    async def test_env_var_when_no_row(self, env_value, expected):
        env = {} if env_value is None else {self._KEY: env_value}
        config = await _config_with_flag_row(
            self._KEY, None, env, unset=(self._KEY,) if env_value is None else ()
        )
        assert config.feature_flags.allow_self_service_org_creation is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('row_enabled', 'env_value'),
        [(True, 'false'), (True, None), (False, 'true'), (False, None)],
    )
    async def test_database_row_wins(self, row_enabled, env_value):
        env = {} if env_value is None else {self._KEY: env_value}
        config = await _config_with_flag_row(
            self._KEY,
            row_enabled,
            env,
            unset=(self._KEY,) if env_value is None else (),
        )
        assert config.feature_flags.allow_self_service_org_creation is row_enabled

    @pytest.mark.asyncio
    @pytest.mark.parametrize('env_value', [None, 'true'])
    async def test_database_error_is_off(self, env_value):
        """Matches POST /api/organizations, which fails closed: a read error
        never shows the env value, which a saved false may have replaced."""
        env = {} if env_value is None else {self._KEY: env_value}
        config = await _config_with_flag_row(
            self._KEY,
            None,
            env,
            unset=(self._KEY,) if env_value is None else (),
            read_error=RuntimeError('database unavailable'),
        )
        assert config.feature_flags.allow_self_service_org_creation is False


class TestAllowUserLlmConfigurationSwitch:
    """allow_user_llm_configuration follows the ALLOW_USER_LLM_CONFIGURATION
    database flag (the Super Admin switch) once saved, and
    OH_ALLOW_USER_LLM_CONFIGURATION (default true) before that. LiteLLM off
    still forces it on.
    """

    _KEY = 'ALLOW_USER_LLM_CONFIGURATION'
    _ENV = 'OH_ALLOW_USER_LLM_CONFIGURATION'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('env_value', 'expected'), [(None, True), ('true', True), ('false', False)]
    )
    async def test_env_var_when_no_row(self, env_value, expected):
        env = {'ENABLE_LEGACY_LITELLM': 'true'}
        if env_value is not None:
            env[self._ENV] = env_value
        config = await _config_with_flag_row(
            self._KEY, None, env, unset=(self._ENV,) if env_value is None else ()
        )
        assert config.feature_flags.allow_user_llm_configuration is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('row_enabled', 'env_value'),
        [(True, 'false'), (False, 'true'), (False, None)],
    )
    async def test_database_row_wins(self, row_enabled, env_value):
        env = {'ENABLE_LEGACY_LITELLM': 'true'}
        if env_value is not None:
            env[self._ENV] = env_value
        config = await _config_with_flag_row(
            self._KEY,
            row_enabled,
            env,
            unset=(self._ENV,) if env_value is None else (),
        )
        assert config.feature_flags.allow_user_llm_configuration is row_enabled

    @pytest.mark.asyncio
    async def test_database_row_wins_over_structured_env(self):
        """The saved switch also overrides the OH_WEB_CLIENT_FEATURE_FLAGS_*
        form of the env var."""
        from openhands.agent_server.env_parser import from_env
        from openhands.app_server.types import AppMode
        from openhands.app_server.web_client import (
            default_web_client_config_injector as mod,
        )
        from server.services.feature_flag_service import FeatureFlagService
        from storage.feature_flag import FeatureFlag

        class _FakeGlobalConfig:
            app_mode = AppMode.SAAS

        async def _get_flag(flag_key, session=None):
            if flag_key != self._KEY:
                return None
            return FeatureFlag(key=self._KEY, enabled=False, description=None)

        FeatureFlagService._cache.clear()
        FeatureFlagService._global_cache.clear()
        try:
            with (
                patch(
                    'openhands.app_server.config.get_global_config',
                    return_value=_FakeGlobalConfig(),
                ),
                patch.object(mod, '_resolve_enable_integrated_idp', return_value=False),
                patch.object(mod, '_get_db_feature_flags', return_value={}),
                patch(
                    'server.services.feature_flag_service.FeatureFlagStore.get_flag',
                    side_effect=_get_flag,
                ),
                patch(
                    'server.services.feature_flag_service.FeatureFlagStore.list_rules',
                    new_callable=AsyncMock,
                    return_value=[],
                ),
                patch.dict(
                    os.environ,
                    {
                        'ENABLE_LEGACY_LITELLM': 'true',
                        'OH_WEB_CLIENT_FEATURE_FLAGS_ALLOW_USER_LLM_CONFIGURATION': (
                            'true'
                        ),
                    },
                ),
            ):
                injector = from_env(mod.DefaultWebClientConfigInjector, 'OH_WEB_CLIENT')
                config = await injector.get_web_client_config()
        finally:
            FeatureFlagService._cache.clear()
            FeatureFlagService._global_cache.clear()
        assert config.feature_flags.allow_user_llm_configuration is False

    @pytest.mark.asyncio
    async def test_litellm_off_still_forces_on(self):
        """A saved false does not remove the only LLM source."""
        config = await _config_with_flag_row(
            self._KEY, False, {'ENABLE_LEGACY_LITELLM': 'false'}
        )
        assert config.feature_flags.allow_user_llm_configuration is True
