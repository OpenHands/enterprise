import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.app import app
from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.file_store.memory import InMemoryFileStore
from openhands.app_server.integrations.provider import ProviderToken, ProviderType
from openhands.app_server.integrations.service_types import UserGitInfo
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_store import SecretsStore
from openhands.app_server.settings.file_settings_store import FileSettingsStore
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.settings_store import SettingsStore
from openhands.app_server.settings.verification_requirement import (
    MEMBER_VERIFICATION_REQUIRED_MESSAGE,
    VerificationRequirementError,
)
from openhands.app_server.user_auth.user_auth import UserAuth
from openhands.sdk.llm import LLM
from openhands.sdk.settings import (
    ConversationSettings,
    OpenHandsAgentSettings,
    VerificationSettings,
)

_EXPOSE = {'expose_secrets': True}


def _dump(settings: Settings) -> dict:
    """Dump settings to a JSON-compatible dict with secrets exposed."""
    return settings.model_dump(mode='json', context=_EXPOSE, exclude_unset=True)


def _dump_update(settings: Settings) -> dict:
    """Dump a settings update payload using diff-only nested keys."""
    payload = _dump(settings)
    if 'agent_settings' in payload:
        payload['agent_settings_diff'] = payload.pop('agent_settings')
    if 'conversation_settings' in payload:
        payload['conversation_settings_diff'] = payload.pop('conversation_settings')
    return payload


class MockUserAuth(UserAuth):
    """Mock implementation of UserAuth for testing."""

    def __init__(self):
        self._settings = None
        self._settings_store = MagicMock()
        self._settings_store.load = AsyncMock(return_value=None)
        self._settings_store.store = AsyncMock()

    async def get_user_id(self) -> str | None:
        return 'test-user'

    async def get_user_email(self) -> str | None:
        return 'test-email@whatever.com'

    async def get_access_token(self) -> SecretStr | None:
        return SecretStr('test-token')

    async def get_provider_tokens(
        self,
    ) -> dict[ProviderType, ProviderToken] | None:  # noqa: E501
        return None

    async def get_user_settings_store(self) -> SettingsStore | None:
        return self._settings_store

    async def get_secrets_store(self) -> SecretsStore | None:
        return None

    async def get_secrets(self) -> Secrets | None:
        return None

    async def get_mcp_api_key(self) -> str | None:
        return None

    async def get_user_git_info(self) -> UserGitInfo | None:
        return None

    @classmethod
    async def get_instance(cls, request: Request) -> UserAuth:
        return MockUserAuth()

    @classmethod
    async def get_for_user(cls, user_id: str) -> UserAuth:
        return MockUserAuth()


@pytest.fixture
def test_client():
    # Create a test client
    with (
        patch.dict(
            os.environ,
            {'SESSION_API_KEY': '', 'ALLOW_SHORT_CONTEXT_WINDOWS': 'true'},
            clear=False,
        ),
        patch('openhands.app_server.utils.dependencies._SESSION_API_KEY', None),
        patch(
            'openhands.app_server.user_auth.user_auth.UserAuth.get_instance',
            return_value=MockUserAuth(),
        ),
        patch(
            'openhands.app_server.settings.file_settings_store.FileSettingsStore.get_instance',
            AsyncMock(return_value=FileSettingsStore(InMemoryFileStore())),
        ),
    ):
        client = TestClient(app)
        yield client


def test_settings_do_not_hydrate_the_server_public_catalog(test_client):
    skill = {'name': 'explicit-skill', 'content': 'Use the workspace guide.'}
    preferences = {'load_public_skills': True, 'skills': [skill]}
    with patch(
        'openhands.sdk.context.agent_context.load_available_skills',
        return_value={},
    ) as loader:
        response = test_client.post(
            '/api/v1/settings',
            json={'agent_settings_diff': {'agent_context': preferences}},
        )
        assert response.status_code == 200
        response = test_client.get('/api/v1/settings')
        assert response.status_code == 200
        context = response.json()['agent_settings']['agent_context']
        assert context['load_public_skills'] is False
        assert [skill['name'] for skill in context['skills']] == ['explicit-skill']

        legacy = Settings(agent_settings={'agent_context': preferences})
        assert legacy.agent_settings.agent_context is not None
        assert not legacy.agent_settings.agent_context.load_public_skills
        assert [skill.name for skill in legacy.agent_settings.agent_context.skills] == [
            'explicit-skill'
        ]
    loader.assert_not_called()


def test_get_agent_settings_schema_includes_critic_verification_fields(test_client):
    response = test_client.get('/api/v1/settings/agent-schema')

    assert response.status_code == 200
    schema = response.json()
    section_keys = [s['key'] for s in schema['sections']]
    general_section = next(s for s in schema['sections'] if s['key'] == 'general')
    general_field_keys = [f['key'] for f in general_section['fields']]
    assert 'enable_sub_agents' not in general_field_keys
    assert 'enable_switch_llm_tool' not in general_field_keys
    assert 'tools' in general_field_keys
    assert 'verification' in section_keys
    section = next(s for s in schema['sections'] if s['key'] == 'verification')
    field_keys = [f['key'] for f in section['fields']]
    assert 'verification.critic_enabled' in field_keys
    assert 'verification.enable_iterative_refinement' in field_keys
    assert 'confirmation_mode' not in field_keys
    assert 'security_analyzer' not in field_keys


def test_get_conversation_settings_schema_endpoint(test_client):
    response = test_client.get('/api/v1/settings/conversation-schema')

    assert response.status_code == 200
    schema = response.json()
    assert schema['model_name'] == 'ConversationSettings'
    section_keys = [s['key'] for s in schema['sections']]
    assert section_keys == ['general', 'verification', 'runtime']
    verification_section = next(
        s for s in schema['sections'] if s['key'] == 'verification'
    )
    field_keys = [f['key'] for f in verification_section['fields']]
    assert 'confirmation_mode' in field_keys
    assert 'security_analyzer' in field_keys


@pytest.mark.asyncio
async def test_settings_api_endpoints(test_client):
    """Test that the settings API endpoints work with the new auth system."""
    settings = Settings(
        language='en',
        remote_runtime_resource_factor=2,
        agent_settings=OpenHandsAgentSettings(
            agent='test-agent',
            llm=LLM(
                model='test-model',
                api_key=SecretStr('test-key'),
                base_url='https://test.com',
                timeout=123,
                litellm_extra_body={'metadata': {'tier': 'pro'}},
            ),
            verification=VerificationSettings(
                critic_enabled=True,
                critic_mode='all_actions',
                enable_iterative_refinement=True,
                critic_threshold=0.7,
                max_refinement_iterations=4,
            ),
        ),
        conversation_settings=ConversationSettings(
            max_iterations=100,
            confirmation_mode=True,
            security_analyzer='llm',
        ),
    )

    # Make the POST request to store settings (V1 endpoint)
    response = test_client.post('/api/v1/settings', json=_dump_update(settings))

    # We're not checking the exact response, just that it doesn't error
    assert response.status_code == 200

    # Test the GET settings endpoint (V1 endpoint)
    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    response_data = response.json()
    assert 'agent_settings_schema' not in response_data
    vals = response_data['agent_settings']
    assert vals['llm']['model'] == 'test-model'
    assert vals['llm']['timeout'] == 123
    assert vals['llm']['litellm_extra_body'] == {'metadata': {'tier': 'pro'}}
    assert vals['verification']['critic_enabled'] is True
    assert vals['verification']['critic_mode'] == 'all_actions'
    assert vals['verification']['enable_iterative_refinement'] is True
    assert vals['verification']['critic_threshold'] == 0.7
    assert vals['verification']['max_refinement_iterations'] == 4
    cs = response_data['conversation_settings']
    assert cs['confirmation_mode'] is True
    assert cs['security_analyzer'] == 'llm'
    assert cs['max_iterations'] == 100
    # V1 API sets api_key to None for security and uses llm_api_key_set flag instead
    assert vals['llm']['api_key'] is None
    assert response_data['llm_api_key_set'] is True
    # Verify marketplace fields are present in response
    assert 'inherited_marketplaces' in response_data
    assert 'registered_marketplaces' in response_data
    # Both should be lists (may be empty)
    assert isinstance(response_data['inherited_marketplaces'], list)
    assert isinstance(response_data['registered_marketplaces'], list)

    # Test updating with partial settings — legacy flat fields should preserve existing
    partial_settings = {
        'language': 'fr',
        'llm_model': None,
        'llm_api_key': None,
    }

    response = test_client.post('/api/v1/settings', json=partial_settings)
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    assert response.json()['agent_settings']['llm']['timeout'] == 123


@pytest.mark.asyncio
async def test_store_settings_rejects_cloud_analytics_consent_override(test_client):
    with patch(
        'openhands.app_server.settings.settings_router.server_config.app_mode',
        AppMode.SAAS,
    ):
        response = test_client.post(
            '/api/v1/settings', json={'user_consents_to_analytics': False}
        )

    assert response.status_code == 422
    assert response.json() == {
        'error': 'Analytics consent is controlled by TOS in cloud mode.'
    }


@pytest.mark.asyncio
async def test_store_settings_ignores_cloud_analytics_consent_true(test_client):
    with patch(
        'openhands.app_server.settings.settings_router.server_config.app_mode',
        AppMode.SAAS,
    ):
        response = test_client.post(
            '/api/v1/settings',
            json={'language': 'fr', 'user_consents_to_analytics': True},
        )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_store_settings_rejects_legacy_nested_payload_keys(test_client):
    response = test_client.post(
        '/api/v1/settings',
        json={
            'agent_settings': {'llm': {'model': 'legacy-model'}},
            'conversation_settings': {'max_iterations': 5},
        },
    )

    assert response.status_code == 422
    assert response.json() == {
        'error': 'Use *_diff nested settings payloads instead of legacy keys',
        'keys': ['agent_settings', 'conversation_settings'],
    }


@pytest.mark.parametrize(
    'payload',
    [
        {'agent_settings_diff': {'llm': {'api_key': 'sk-oh-abc'}}},
        {'llm_api_key': 'sk-oh-abc'},
    ],
)
def test_store_settings_rejects_openhands_api_key_as_llm_key(test_client, payload):
    response = test_client.post('/api/v1/settings', json=payload)

    assert response.status_code == 400
    assert 'starts with' in response.json()['error']
    assert 'sk-oh-' in response.json()['error']


def test_store_settings_accepts_llm_key(test_client):
    response = test_client.post(
        '/api/v1/settings',
        json={'agent_settings_diff': {'llm': {'api_key': 'sk-abc123'}}},
    )

    assert response.status_code == 200


def test_store_settings_verification_refusal_returns_static_public_error(
    test_client,
):
    """A member save below the org's Require-confirmation floor is a 403 with
    the stable code and fixed public copy; the exception text never leaks."""
    internal_detail = 'internal: org 7f3c member diff {"confirmation_mode": false}'
    with patch.object(
        FileSettingsStore,
        'store',
        AsyncMock(side_effect=VerificationRequirementError(internal_detail)),
    ):
        response = test_client.post(
            '/api/v1/settings',
            json={'conversation_settings_diff': {'confirmation_mode': False}},
        )

    assert response.status_code == 403
    assert response.json() == {
        'error': MEMBER_VERIFICATION_REQUIRED_MESSAGE,
        'code': 'org_verification_required',
    }
    assert 'internal' not in response.text


@pytest.mark.asyncio
async def test_saving_settings_with_frozen_secrets_store(test_client):
    """Regression: POSTing settings must not fail with `secrets_store`.

    See https://github.com/OpenHands/OpenHands/issues/13306.
    """
    payload = _dump_update(
        Settings(
            language='en',
            agent_settings=OpenHandsAgentSettings(llm=LLM(model='gpt-4')),
        )
    )
    # Inject an extra key the API should ignore gracefully
    payload['secrets_store'] = {'provider_tokens': {}}
    response = test_client.post('/api/v1/settings', json=payload)
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_search_api_key_explicit_clear(test_client):
    """Explicit empty search_api_key payloads should clear the stored secret."""
    response = test_client.post(
        '/api/v1/settings',
        json=_dump_update(
            Settings(
                search_api_key='initial-secret-key',
                agent_settings=OpenHandsAgentSettings(llm=LLM(model='gpt-4')),
            )
        ),
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    assert response.json()['search_api_key_set'] is True

    response = test_client.post(
        '/api/v1/settings',
        json=_dump_update(
            Settings(
                search_api_key='',
                agent_settings=OpenHandsAgentSettings(llm=LLM(model='claude-3-opus')),
            )
        ),
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    assert response.json()['search_api_key_set'] is False
    assert response.json()['agent_settings']['llm']['model'] == 'claude-3-opus'


@pytest.mark.asyncio
async def test_settings_round_trip_for_acp_agent(test_client):
    """ACP settings save and load: they have no LLM, so none is returned."""
    response = test_client.post(
        '/api/v1/settings',
        json={
            'agent_settings_diff': {'agent_kind': 'acp', 'acp_server': 'claude-code'}
        },
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    body = response.json()
    assert body['agent_settings']['agent_kind'] == 'acp'
    assert 'llm' not in body['agent_settings']
    assert body['llm_api_key_set'] is False


@pytest.mark.asyncio
async def test_retired_sub_agents_switch_is_folded_into_tools(test_client):
    """Clients that still send ``enable_sub_agents`` keep working.

    ``True`` selects the task tool set. An older settings page always sends
    ``False`` with its other fields, which must not turn sub-agents off.
    """

    def tool_names():
        response = test_client.get('/api/v1/settings')
        assert response.status_code == 200
        tools = response.json()['agent_settings']['tools'] or []
        return {tool['name'] for tool in tools}

    response = test_client.post(
        '/api/v1/settings', json={'agent_settings_diff': {'enable_sub_agents': True}}
    )
    assert response.status_code == 200
    assert 'task_tool_set' in tool_names()

    response = test_client.post(
        '/api/v1/settings',
        json={
            'agent_settings_diff': {
                'enable_sub_agents': False,
                'tool_concurrency_limit': 3,
            }
        },
    )
    assert response.status_code == 200
    assert 'task_tool_set' in tool_names()
    response = test_client.get('/api/v1/settings')
    assert response.json()['agent_settings']['tool_concurrency_limit'] == 3


@pytest.mark.asyncio
async def test_disabled_skills_persistence(test_client):
    """Test that disabled_skills can be saved and retrieved via the settings API."""
    response = test_client.post(
        '/api/v1/settings',
        json=_dump_update(
            Settings(
                disabled_skills=['skill_a', 'skill_b'],
                agent_settings=OpenHandsAgentSettings(llm=LLM(model='test-model')),
            )
        ),
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    data = response.json()
    assert data['disabled_skills'] == ['skill_a', 'skill_b']

    response = test_client.post(
        '/api/v1/settings',
        json=_dump(Settings(disabled_skills=['skill_c'])),
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    data = response.json()
    assert data['disabled_skills'] == ['skill_c']

    response = test_client.post(
        '/api/v1/settings',
        json=_dump(Settings(disabled_skills=[])),
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')
    assert response.status_code == 200
    data = response.json()
    assert data['disabled_skills'] == []


def test_store_settings_rejects_duplicate_personal_marketplace_names(test_client):
    """Saving personal marketplaces with duplicate names is rejected (400)."""
    # Arrange / Act
    response = test_client.post(
        '/api/v1/settings',
        json={
            'registered_marketplaces': [
                {'name': 'dup', 'source': 'github:o/a'},
                {'name': 'dup', 'source': 'github:o/b'},
            ]
        },
    )

    # Assert
    assert response.status_code == 400
    assert 'dup' in response.json()['error']


@pytest.mark.asyncio
async def test_delete_mcp_server_with_null_entry(test_client):
    """``mcp_config.<key>: null`` deletes that server and keeps its siblings."""
    # Arrange: one server without auth next to one with a stored credential
    response = test_client.post(
        '/api/v1/settings',
        json={
            'agent_settings_diff': {
                'mcp_config': {
                    'plain': {'url': 'https://plain.example.com/mcp', 'enabled': False},
                    'secured': {
                        'url': 'https://secured.example.com/mcp',
                        'auth': {'strategy': 'bearer', 'value': 'real-key'},
                    },
                }
            }
        },
    )
    assert response.status_code == 200
    stored = test_client.get('/api/v1/settings').json()['agent_settings']
    assert set(stored['mcp_config']) == {'plain', 'secured'}

    # Act
    response = test_client.post(
        '/api/v1/settings',
        json={'agent_settings_diff': {'mcp_config': {'plain': None}}},
    )

    # Assert
    assert response.status_code == 200
    stored = test_client.get('/api/v1/settings').json()['agent_settings']
    assert set(stored['mcp_config']) == {'secured'}
    assert stored['mcp_config']['secured']['url'] == 'https://secured.example.com/mcp'
    # The credential survives: GET masks the value rather than dropping the slot.
    assert stored['mcp_config']['secured']['auth'] == {
        'strategy': 'bearer',
        'value': '**********',
    }


@pytest.fixture
def compose_install(monkeypatch):
    """Stock self-hosted Compose install: no gateway and no install default."""
    from openhands.app_server.settings import settings_router
    from server import constants

    monkeypatch.setattr(settings_router.server_config, 'app_mode', AppMode.SAAS)
    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
    monkeypatch.setattr(constants, 'ENABLE_LEGACY_LITELLM', False)
    monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', None)


@pytest.mark.parametrize(
    ('agent_settings_diff', 'expected'),
    [
        ({}, True),
        ({'llm': {'model': 'openai/gpt-5.6', 'api_key': 'sk-own'}}, False),
        ({'agent_kind': 'acp', 'acp_server': 'claude-code'}, False),
    ],
    ids=['unset-placeholder', 'saved-model', 'acp'],
)
def test_get_settings_reports_no_default_model_like_the_launch_guard(
    test_client, compose_install, agent_settings_diff, expected
):
    response = test_client.post(
        '/api/v1/settings',
        json={'language': 'en', 'agent_settings_diff': agent_settings_diff},
    )
    assert response.status_code == 200

    response = test_client.get('/api/v1/settings')

    assert response.status_code == 200
    assert response.json()['no_default_model'] is expected


def test_get_settings_no_default_model_is_false_with_install_default(
    test_client, compose_install, monkeypatch
):
    from server import constants

    monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', 'direct')
    monkeypatch.setattr(constants, 'OPENHANDS_DEFAULT_LLM_MODEL', 'openai/gpt-5.6')
    test_client.post('/api/v1/settings', json={'language': 'en'})

    response = test_client.get('/api/v1/settings')

    assert response.json()['no_default_model'] is False


def test_get_settings_no_default_model_is_false_on_the_oss_server(
    test_client, compose_install, monkeypatch
):
    from openhands.app_server.settings import settings_router

    monkeypatch.setattr(settings_router.server_config, 'app_mode', AppMode.OPENHANDS)
    test_client.post('/api/v1/settings', json={'language': 'en'})

    response = test_client.get('/api/v1/settings')

    assert response.json()['no_default_model'] is False
