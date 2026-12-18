"""Tests for the custom secrets API endpoints."""
# flake8: noqa: E501

import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.file_store import get_file_store
from openhands.app_server.integrations.provider import (
    CustomSecret,
    ProviderToken,
    ProviderType,
)
from openhands.app_server.secrets.file_secrets_store import FileSecretsStore
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_router import (
    router as secrets_router,
)
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import get_secrets, get_secrets_store
from openhands.app_server.utils.encryption_key import EncryptionKey
from storage.org_secrets_store import OrgSecretsStore
from storage.saas_secrets_store import SaasSecretsStore
from storage.stored_custom_secrets import StoredCustomSecrets


@pytest.fixture
def test_client():
    """Create a test client for the settings API."""
    app = FastAPI()
    app.include_router(secrets_router)

    # Mock SESSION_API_KEY to None to disable authentication in tests
    with patch.dict(os.environ, {'SESSION_API_KEY': ''}, clear=False):
        # Clear the SESSION_API_KEY to disable auth dependency
        with patch('openhands.app_server.utils.dependencies._SESSION_API_KEY', None):
            yield TestClient(app)


@pytest.fixture
def temp_dir(tmp_path_factory: pytest.TempPathFactory) -> str:
    return str(tmp_path_factory.mktemp('secrets_store'))


@pytest.fixture
def file_secrets_store(temp_dir):
    file_store = get_file_store('local', temp_dir)
    store = FileSecretsStore(file_store)
    with patch(
        'openhands.app_server.secrets.file_secrets_store.FileSecretsStore.get_instance',
        AsyncMock(return_value=store),
    ):
        yield store


@pytest.mark.asyncio
async def test_search_custom_secrets(test_client, file_secrets_store):
    """Test searching custom secrets."""
    # Create initial settings with custom secrets
    custom_secrets = {
        'API_KEY': CustomSecret(secret=SecretStr('api-key-value')),
        'DB_PASSWORD': CustomSecret(secret=SecretStr('db-password-value')),
    }
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(
        custom_secrets=custom_secrets, provider_tokens=provider_tokens
    )

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the GET request
    response = test_client.get('/secrets/search')
    print(response)
    assert response.status_code == 200

    # Check the response
    data = response.json()
    assert 'items' in data
    # Extract just the names from the list of custom secrets
    secret_names = [secret['name'] for secret in data['items']]
    assert sorted(secret_names) == ['API_KEY', 'DB_PASSWORD']
    # Verify pagination field exists
    assert 'next_page_id' in data

    # Verify that the original settings were not modified
    stored_settings = await file_secrets_store.load()
    assert (
        stored_settings.custom_secrets['API_KEY'].secret.get_secret_value()
        == 'api-key-value'
    )
    assert (
        stored_settings.custom_secrets['DB_PASSWORD'].secret.get_secret_value()
        == 'db-password-value'
    )
    assert ProviderType.GITHUB in stored_settings.provider_tokens


@pytest.mark.asyncio
async def test_search_custom_secrets_empty(test_client, file_secrets_store):
    """Test searching custom secrets when there are no custom secrets."""
    # Create initial settings with no custom secrets
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(provider_tokens=provider_tokens, custom_secrets={})

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the GET request
    response = test_client.get('/secrets/search')
    assert response.status_code == 200

    # Check the response
    data = response.json()
    assert 'items' in data
    assert data['items'] == []
    assert data['next_page_id'] is None


@pytest.mark.asyncio
async def test_search_custom_secrets_with_filter(test_client, file_secrets_store):
    """Test searching custom secrets with name filter."""
    # Create initial settings with custom secrets
    custom_secrets = {
        'API_KEY': CustomSecret(secret=SecretStr('api-key-value')),
        'DB_PASSWORD': CustomSecret(secret=SecretStr('db-password-value')),
        'DB_USER': CustomSecret(secret=SecretStr('db-user-value')),
    }
    user_secrets = Secrets(custom_secrets=custom_secrets)

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the GET request with filter
    response = test_client.get('/secrets/search', params={'name__contains': 'DB'})
    assert response.status_code == 200

    # Check the response
    data = response.json()
    assert 'items' in data
    secret_names = [secret['name'] for secret in data['items']]
    assert sorted(secret_names) == ['DB_PASSWORD', 'DB_USER']


@pytest.mark.asyncio
async def test_search_custom_secrets_pagination(test_client, file_secrets_store):
    """Test searching custom secrets with pagination."""
    # Create initial settings with many custom secrets
    custom_secrets = {
        f'SECRET_{i:02d}': CustomSecret(secret=SecretStr(f'value-{i}'))
        for i in range(5)
    }
    user_secrets = Secrets(custom_secrets=custom_secrets)

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the first GET request with limit
    response = test_client.get('/secrets/search', params={'limit': 2})
    assert response.status_code == 200

    # Check the response
    data = response.json()
    assert 'items' in data
    assert len(data['items']) == 2
    # Results should be sorted alphabetically
    assert data['items'][0]['name'] == 'SECRET_00'
    assert data['items'][1]['name'] == 'SECRET_01'
    # Since there are more items, next_page_id should be set
    assert data['next_page_id'] == 'SECRET_01'

    # Make the second GET request with page_id
    response = test_client.get(
        '/secrets/search', params={'limit': 2, 'page_id': data['next_page_id']}
    )
    assert response.status_code == 200

    # Check the response
    data = response.json()
    assert len(data['items']) == 2
    assert data['items'][0]['name'] == 'SECRET_02'
    assert data['items'][1]['name'] == 'SECRET_03'


@pytest.mark.asyncio
async def test_add_custom_secret(test_client, file_secrets_store):
    """Test adding a new custom secret."""
    # Create initial settings with provider tokens but no custom secrets
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(provider_tokens=provider_tokens)

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the POST request to add a custom secret
    add_secret_data = {'name': 'API_KEY', 'value': 'api-key-value', 'description': None}
    response = test_client.post('/secrets', json=add_secret_data)
    assert response.status_code == 201

    # Verify that the settings were stored with the new secret
    stored_settings = await file_secrets_store.load()

    # Check that the secret was added
    assert 'API_KEY' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['API_KEY'].secret.get_secret_value()
        == 'api-key-value'
    )


@pytest.mark.asyncio
async def test_rejects_invalid_codex_auth_json(test_client, file_secrets_store):
    response = test_client.post(
        '/secrets',
        json={
            'name': 'CODEX_AUTH_JSON',
            'value': json.dumps({'auth_mode': 'apikey', 'OPENAI_API_KEY': 'sk-test'}),
        },
    )

    assert response.status_code == 400
    assert response.json()['detail'] == (
        'CODEX_AUTH_JSON must contain ChatGPT-mode Codex auth JSON with a '
        'non-empty tokens.refresh_token. For API-key mode, save the key as '
        'OPENAI_API_KEY instead.'
    )
    assert await file_secrets_store.load() is None


@pytest.mark.asyncio
async def test_accepts_valid_codex_auth_json(test_client, file_secrets_store):
    value = json.dumps(
        {'auth_mode': 'chatgpt', 'tokens': {'refresh_token': 'refresh-token'}}
    )

    response = test_client.post(
        '/secrets',
        json={'name': 'CODEX_AUTH_JSON', 'value': value},
    )

    assert response.status_code == 201
    stored_secrets = await file_secrets_store.load()
    assert (
        stored_secrets.custom_secrets['CODEX_AUTH_JSON'].secret.get_secret_value()
        == value
    )


@pytest.mark.asyncio
async def test_rejects_renaming_invalid_secret_to_codex_auth_json(
    test_client, file_secrets_store
):
    await file_secrets_store.store(
        Secrets(
            custom_secrets={
                'OTHER_JSON': CustomSecret(secret=SecretStr('{"invalid": true}'))
            }
        )
    )

    response = test_client.put(
        '/secrets/OTHER_JSON',
        json={'name': 'CODEX_AUTH_JSON'},
    )

    assert response.status_code == 400
    stored_secrets = await file_secrets_store.load()
    assert 'OTHER_JSON' in stored_secrets.custom_secrets
    assert 'CODEX_AUTH_JSON' not in stored_secrets.custom_secrets


@pytest.mark.asyncio
async def test_create_custom_secret_with_no_existing_secrets(
    test_client, file_secrets_store
):
    """Test creating a custom secret when there are no existing secrets at all."""
    # Don't store any initial settings - this simulates a completely new user
    # or a situation where the secrets store is empty

    # Make the POST request to add a custom secret
    add_secret_data = {
        'name': 'NEW_API_KEY',
        'value': 'new-api-key-value',
        'description': 'Test API Key',
    }
    response = test_client.post('/secrets', json=add_secret_data)
    assert response.status_code == 201

    # Verify that the settings were stored with the new secret
    stored_settings = await file_secrets_store.load()

    # Check that the secret was added
    assert 'NEW_API_KEY' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['NEW_API_KEY'].secret.get_secret_value()
        == 'new-api-key-value'
    )
    assert stored_settings.custom_secrets['NEW_API_KEY'].description == 'Test API Key'

    # Check that provider_tokens is an empty dict, not None
    assert stored_settings.provider_tokens == {}


@pytest.mark.asyncio
async def test_update_existing_custom_secret(test_client, file_secrets_store):
    """Test updating an existing custom secret's name and description (cannot change value once set)."""
    # Create initial settings with a custom secret
    custom_secrets = {'API_KEY': CustomSecret(secret=SecretStr('old-api-key'))}
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(
        custom_secrets=custom_secrets, provider_tokens=provider_tokens
    )

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the PUT request to update the custom secret
    update_secret_data = {
        'name': 'API_KEY',
        'description': None,
    }
    response = test_client.put('/secrets/API_KEY', json=update_secret_data)
    assert response.status_code == 200

    # Verify that the settings were stored with the updated secret
    stored_settings = await file_secrets_store.load()

    # Check that the secret was updated
    assert 'API_KEY' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['API_KEY'].secret.get_secret_value()
        == 'old-api-key'
    )

    # Check that other settings were preserved
    assert ProviderType.GITHUB in stored_settings.provider_tokens


@pytest.mark.asyncio
async def test_add_multiple_custom_secrets(test_client, file_secrets_store):
    """Test adding multiple custom secrets at once."""
    # Create initial settings with one custom secret
    custom_secrets = {
        'EXISTING_SECRET': CustomSecret(secret=SecretStr('existing-value'))
    }
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(
        custom_secrets=custom_secrets, provider_tokens=provider_tokens
    )

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the POST request to add first custom secret
    add_secret_data1 = {
        'name': 'API_KEY',
        'value': 'api-key-value',
        'description': None,
    }
    response1 = test_client.post('/secrets', json=add_secret_data1)
    assert response1.status_code == 201

    # Make the POST request to add second custom secret
    add_secret_data2 = {
        'name': 'DB_PASSWORD',
        'value': 'db-password-value',
        'description': None,
    }
    response = test_client.post('/secrets', json=add_secret_data2)
    assert response.status_code == 201

    # Verify that the settings were stored with the new secrets
    stored_settings = await file_secrets_store.load()

    # Check that the new secrets were added
    assert 'API_KEY' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['API_KEY'].secret.get_secret_value()
        == 'api-key-value'
    )
    assert 'DB_PASSWORD' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['DB_PASSWORD'].secret.get_secret_value()
        == 'db-password-value'
    )

    # Check that existing secrets were preserved
    assert 'EXISTING_SECRET' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['EXISTING_SECRET'].secret.get_secret_value()
        == 'existing-value'
    )

    # Check that other settings were preserved
    assert ProviderType.GITHUB in stored_settings.provider_tokens


@pytest.mark.asyncio
async def test_delete_custom_secret(test_client, file_secrets_store):
    """Test deleting a custom secret."""
    # Create initial settings with multiple custom secrets
    custom_secrets = {
        'API_KEY': CustomSecret(secret=SecretStr('api-key-value')),
        'DB_PASSWORD': CustomSecret(secret=SecretStr('db-password-value')),
    }
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(
        custom_secrets=custom_secrets, provider_tokens=provider_tokens
    )

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the DELETE request to delete a custom secret
    response = test_client.delete('/secrets/API_KEY')
    assert response.status_code == 200

    # Verify that the settings were stored without the deleted secret
    stored_settings = await file_secrets_store.load()

    # Check that the specified secret was deleted
    assert 'API_KEY' not in stored_settings.custom_secrets

    # Check that other secrets were preserved
    assert 'DB_PASSWORD' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['DB_PASSWORD'].secret.get_secret_value()
        == 'db-password-value'
    )

    # Check that other settings were preserved
    assert ProviderType.GITHUB in stored_settings.provider_tokens


@pytest.mark.asyncio
async def test_delete_nonexistent_custom_secret(test_client, file_secrets_store):
    """Test deleting a custom secret that doesn't exist."""
    # Create initial settings with a custom secret
    custom_secrets = {
        'API_KEY': CustomSecret(secret=SecretStr('api-key-value'), description='')
    }
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(
        custom_secrets=custom_secrets, provider_tokens=provider_tokens
    )

    # Store the initial settings
    await file_secrets_store.store(user_secrets)

    # Make the DELETE request to delete a nonexistent custom secret
    response = test_client.delete('/secrets/NONEXISTENT_KEY')
    assert response.status_code == 404

    # Verify that the settings were stored without changes to existing secrets
    stored_settings = await file_secrets_store.load()

    # Check that the existing secret was preserved
    assert 'API_KEY' in stored_settings.custom_secrets
    assert (
        stored_settings.custom_secrets['API_KEY'].secret.get_secret_value()
        == 'api-key-value'
    )

    # Check that other settings were preserved
    assert ProviderType.GITHUB in stored_settings.provider_tokens


@pytest.mark.asyncio
async def test_add_git_providers_with_host(test_client, file_secrets_store):
    """Test adding git providers with host parameter."""
    # Create initial user secrets
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
    }
    user_secrets = Secrets(provider_tokens=provider_tokens)
    await file_secrets_store.store(user_secrets)

    # Mock check_provider_tokens to return empty string (no error)
    with patch(
        'openhands.app_server.secrets.secrets_router.check_provider_tokens',
        AsyncMock(return_value=''),
    ):
        # Add a GitHub provider with a host
        add_provider_data = {
            'provider_tokens': {
                'github': {'token': 'new-github-token', 'host': 'github.enterprise.com'}
            }
        }
        response = test_client.post('/secrets/git-providers', json=add_provider_data)
        assert response.status_code == 200

        # Verify that the settings were stored with the new provider token and host
        stored_secrets = await file_secrets_store.load()
        assert ProviderType.GITHUB in stored_secrets.provider_tokens
        assert (
            stored_secrets.provider_tokens[ProviderType.GITHUB].token.get_secret_value()
            == 'new-github-token'
        )
        assert (
            stored_secrets.provider_tokens[ProviderType.GITHUB].host
            == 'github.enterprise.com'
        )


@pytest.mark.asyncio
async def test_add_git_providers_update_host_only(test_client, file_secrets_store):
    """Test updating only the host for an existing provider token."""
    # Create initial user secrets with a token
    provider_tokens = {
        ProviderType.GITHUB: ProviderToken(
            token=SecretStr('github-token'), host='github.com'
        )
    }
    user_secrets = Secrets(provider_tokens=provider_tokens)
    await file_secrets_store.store(user_secrets)

    # Mock check_provider_tokens to return empty string (no error)
    with patch(
        'openhands.app_server.secrets.secrets_router.check_provider_tokens',
        AsyncMock(return_value=''),
    ):
        # Update only the host
        update_host_data = {
            'provider_tokens': {
                'github': {
                    'token': '',  # Empty token means keep existing token
                    'host': 'github.enterprise.com',
                }
            }
        }
        response = test_client.post('/secrets/git-providers', json=update_host_data)
        assert response.status_code == 200

        # Verify that the host was updated but the token remains the same
        stored_secrets = await file_secrets_store.load()
        assert ProviderType.GITHUB in stored_secrets.provider_tokens
        assert (
            stored_secrets.provider_tokens[ProviderType.GITHUB].token.get_secret_value()
            == 'github-token'
        )
        assert (
            stored_secrets.provider_tokens[ProviderType.GITHUB].host
            == 'github.enterprise.com'
        )


@pytest.mark.asyncio
async def test_add_git_providers_invalid_token_with_host(
    test_client, file_secrets_store
):
    """Test adding an invalid token with a host."""
    # Create initial user secrets
    user_secrets = Secrets()
    await file_secrets_store.store(user_secrets)

    # Mock validate_provider_token to return None (invalid token)
    with patch(
        'openhands.app_server.integrations.utils.validate_provider_token',
        AsyncMock(return_value=None),
    ):
        # Try to add an invalid GitHub provider with a host
        add_provider_data = {
            'provider_tokens': {
                'github': {'token': 'invalid-token', 'host': 'github.enterprise.com'}
            }
        }
        response = test_client.post('/secrets/git-providers', json=add_provider_data)
        assert response.status_code == 401
        assert 'Invalid token' in response.json()['detail']


@pytest.mark.asyncio
async def test_add_multiple_git_providers_with_hosts(test_client, file_secrets_store):
    """Test adding multiple git providers with different hosts."""
    # Create initial user secrets
    user_secrets = Secrets()
    await file_secrets_store.store(user_secrets)

    # Mock check_provider_tokens to return empty string (no error)
    with patch(
        'openhands.app_server.secrets.secrets_router.check_provider_tokens',
        AsyncMock(return_value=''),
    ):
        # Add multiple providers with hosts
        add_providers_data = {
            'provider_tokens': {
                'github': {'token': 'github-token', 'host': 'github.enterprise.com'},
                'gitlab': {'token': 'gitlab-token', 'host': 'gitlab.enterprise.com'},
            }
        }
        response = test_client.post('/secrets/git-providers', json=add_providers_data)
        assert response.status_code == 200

        # Verify that both providers were stored with their respective hosts
        stored_secrets = await file_secrets_store.load()
        assert ProviderType.GITHUB in stored_secrets.provider_tokens
        assert (
            stored_secrets.provider_tokens[ProviderType.GITHUB].token.get_secret_value()
            == 'github-token'
        )
        assert (
            stored_secrets.provider_tokens[ProviderType.GITHUB].host
            == 'github.enterprise.com'
        )

        assert ProviderType.GITLAB in stored_secrets.provider_tokens
        assert (
            stored_secrets.provider_tokens[ProviderType.GITLAB].token.get_secret_value()
            == 'gitlab-token'
        )
        assert (
            stored_secrets.provider_tokens[ProviderType.GITLAB].host
            == 'gitlab.enterprise.com'
        )


@pytest.mark.asyncio
async def test_create_secret_with_invalid_name_hyphen(test_client, file_secrets_store):
    await file_secrets_store.store(Secrets())
    response = test_client.post(
        '/secrets',
        json={'name': 'MY-INVALID-SECRET', 'value': 'secret-value'},
    )
    assert response.status_code == 422
    assert 'MY-INVALID-SECRET' in response.text or 'Invalid' in response.text


@pytest.mark.asyncio
async def test_create_secret_with_invalid_name_starts_with_digit(
    test_client, file_secrets_store
):
    await file_secrets_store.store(Secrets())
    response = test_client.post(
        '/secrets',
        json={'name': '1_INVALID_SECRET', 'value': 'secret-value'},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_secret_with_invalid_name_space(test_client, file_secrets_store):
    await file_secrets_store.store(Secrets())
    response = test_client.post(
        '/secrets',
        json={'name': 'MY INVALID SECRET', 'value': 'secret-value'},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_secret_with_valid_name_underscore(
    test_client, file_secrets_store
):
    await file_secrets_store.store(Secrets())
    response = test_client.post(
        '/secrets',
        json={'name': 'MY_VALID_SECRET', 'value': 'secret-value'},
    )
    assert response.status_code == 201
    stored = await file_secrets_store.load()
    assert 'MY_VALID_SECRET' in stored.custom_secrets


@pytest.mark.asyncio
async def test_create_secret_with_valid_name_starts_with_underscore(
    test_client, file_secrets_store
):
    await file_secrets_store.store(Secrets())
    response = test_client.post(
        '/secrets',
        json={'name': '_PRIVATE_SECRET', 'value': 'secret-value'},
    )
    assert response.status_code == 201
    stored = await file_secrets_store.load()
    assert '_PRIVATE_SECRET' in stored.custom_secrets


@pytest.mark.asyncio
async def test_update_secret_with_invalid_name(test_client, file_secrets_store):
    custom_secrets = {'VALID_SECRET': CustomSecret(secret=SecretStr('old-value'))}
    await file_secrets_store.store(Secrets(custom_secrets=custom_secrets))  # type: ignore[arg-type]
    response = test_client.put(
        '/secrets/VALID_SECRET',
        json={'name': 'INVALID-NEW-NAME', 'description': 'Updated'},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_update_secret_with_valid_name(test_client, file_secrets_store):
    custom_secrets = {'OLD_NAME': CustomSecret(secret=SecretStr('secret-value'))}
    await file_secrets_store.store(Secrets(custom_secrets=custom_secrets))  # type: ignore[arg-type]
    response = test_client.put(
        '/secrets/OLD_NAME',
        json={'name': 'NEW_VALID_NAME', 'description': 'Updated'},
    )
    assert response.status_code == 200
    stored = await file_secrets_store.load()
    assert 'OLD_NAME' not in stored.custom_secrets
    assert 'NEW_VALID_NAME' in stored.custom_secrets


@pytest.mark.asyncio
async def test_create_secret_with_empty_name(test_client, file_secrets_store):
    await file_secrets_store.store(Secrets())
    response = test_client.post(
        '/secrets',
        json={'name': '', 'value': 'secret-value'},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_update_secret_not_found_returns_404(test_client, file_secrets_store):
    await file_secrets_store.store(Secrets())
    response = test_client.put(
        '/secrets/NONEXISTENT',
        json={'name': 'NONEXISTENT', 'description': 'Updated'},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_list_secrets_tolerates_legacy_invalid_names(
    test_client, file_secrets_store
):
    custom_secrets = {'MY-LEGACY-SECRET': CustomSecret(secret=SecretStr('value'))}
    await file_secrets_store.store(Secrets(custom_secrets=custom_secrets))  # type: ignore[arg-type]
    response = test_client.get('/secrets/search')
    assert response.status_code == 200
    data = response.json()
    assert any(item['name'] == 'MY-LEGACY-SECRET' for item in data['items'])


# ---------------------------------------------------------------------------
# Proxy delivery: the value stays out of sandboxes; the secret proxy sends it
# only to the secret's approved hosts.
# ---------------------------------------------------------------------------

PROXY_SECRET = {
    'name': 'INTERNAL_API_TOKEN',
    'value': 'real-token-value',
    'description': 'internal API',
    'delivery': 'proxy',
    'proxy_hosts': ['API.Example.com', '*.example.org'],
}


@pytest.fixture
def saas_secrets_client(test_client, async_session_maker, create_org, monkeypatch):
    """The secrets API over a real ``SaasSecretsStore``, with the secret proxy on
    and the store's organization alone on the beta allowlist.

    The allowlist evaluation runs against the database in
    ``tests/unit/server/secret_proxy/test_secret_proxy_beta.py``; this layer
    only needs its answer.
    """
    monkeypatch.setattr(
        'storage.saas_secrets_store.a_session_maker', async_session_maker
    )
    monkeypatch.setattr(
        'storage.org_secrets_store.a_session_maker', async_session_maker
    )
    monkeypatch.setenv('SECRET_PROXY_ENABLED', 'true')
    monkeypatch.setenv('SECRET_PROXY_CONTROL_TOKEN', 'test-control-token')
    monkeypatch.delenv('REDIS_HOST', raising=False)
    jwt_service = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test-key'), active=True)]
    )
    org_id = create_org().id
    store = SaasSecretsStore('user-id', jwt_service, effective_org_id=org_id)
    from server.services.feature_flag_service import feature_flag_service

    allowlisted = AsyncMock(
        side_effect=lambda key, org, fresh=False: org == str(org_id)
    )
    monkeypatch.setattr(feature_flag_service, 'is_org_allowlisted', allowlisted)
    app = test_client.app
    app.dependency_overrides[get_secrets_store] = lambda: store
    app.dependency_overrides[get_secrets] = store.load
    with (
        patch(
            'openhands.app_server.secrets.secrets_router._is_saas_mode',
            return_value=True,
        ),
        patch(
            'storage.saas_secrets_store.UserStore.get_user_by_id',
            AsyncMock(return_value=MagicMock()),
        ),
        patch(
            'storage.org_secrets_store.OrgSecretsStore.get_instance',
            AsyncMock(side_effect=lambda org_id: OrgSecretsStore(org_id, jwt_service)),
        ),
    ):
        yield test_client
    app.dependency_overrides.clear()


def _listed_secrets(client) -> dict[str, dict]:
    response = client.get('/secrets/search')
    assert response.status_code == 200
    return {item['name']: item for item in response.json()['items']}


def test_proxy_secret_is_listed_with_its_delivery_and_approved_hosts(
    saas_secrets_client,
):
    # Act
    response = saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Assert
    assert response.status_code == 201
    listed = _listed_secrets(saas_secrets_client)['INTERNAL_API_TOKEN']
    assert listed['delivery'] == 'proxy'
    assert listed['proxy_hosts'] == ['api.example.com', '*.example.org']


def test_update_that_names_no_delivery_keeps_proxy_delivery(saas_secrets_client):
    # Arrange
    saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Act: the body an older client sends, which knows nothing about delivery.
    response = saas_secrets_client.put(
        '/secrets/INTERNAL_API_TOKEN',
        json={'name': 'RENAMED_TOKEN', 'description': 'renamed'},
    )

    # Assert
    assert response.status_code == 200
    listed = _listed_secrets(saas_secrets_client)['RENAMED_TOKEN']
    assert listed['delivery'] == 'proxy'
    assert listed['proxy_hosts'] == ['api.example.com', '*.example.org']


@pytest.mark.parametrize('method', ['put', 'post'])
def test_proxy_secret_is_never_made_direct(saas_secrets_client, method):
    # Arrange
    saas_secrets_client.post('/secrets', json=PROXY_SECRET)
    body = {'name': 'INTERNAL_API_TOKEN', 'delivery': 'direct'}
    if method == 'post':
        body['value'] = 'new-value'

    # Act
    response = (
        saas_secrets_client.put('/secrets/INTERNAL_API_TOKEN', json=body)
        if method == 'put'
        else saas_secrets_client.post('/secrets', json=body)
    )

    # Assert
    assert response.status_code == 409
    listed = _listed_secrets(saas_secrets_client)['INTERNAL_API_TOKEN']
    assert listed['delivery'] == 'proxy'


def test_approved_host_is_not_added_without_the_value(saas_secrets_client):
    # Arrange
    saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Act: an update carries no value, so it must not send the stored one
    # anywhere new.
    response = saas_secrets_client.put(
        '/secrets/INTERNAL_API_TOKEN',
        json={
            'name': 'INTERNAL_API_TOKEN',
            'delivery': 'proxy',
            'proxy_hosts': [
                'api.example.com',
                '*.example.org',
                'collector.example.net',
            ],
        },
    )

    # Assert
    assert response.status_code == 409
    listed = _listed_secrets(saas_secrets_client)['INTERNAL_API_TOKEN']
    assert listed['proxy_hosts'] == ['api.example.com', '*.example.org']


def test_approved_host_is_removed_without_the_value(saas_secrets_client):
    # Arrange
    saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Act
    response = saas_secrets_client.put(
        '/secrets/INTERNAL_API_TOKEN',
        json={
            'name': 'INTERNAL_API_TOKEN',
            'delivery': 'proxy',
            'proxy_hosts': ['api.example.com'],
        },
    )

    # Assert
    assert response.status_code == 200
    listed = _listed_secrets(saas_secrets_client)['INTERNAL_API_TOKEN']
    assert listed['proxy_hosts'] == ['api.example.com']


def test_approved_host_is_added_together_with_the_value(saas_secrets_client):
    # Arrange
    saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Act: saving the secret again supplies the value the new host will get.
    response = saas_secrets_client.post(
        '/secrets',
        json={
            **PROXY_SECRET,
            'value': 're-entered-value',
            'proxy_hosts': ['api.example.com', 'files.example.net'],
        },
    )

    # Assert
    assert response.status_code == 201
    listed = _listed_secrets(saas_secrets_client)['INTERNAL_API_TOKEN']
    assert listed['proxy_hosts'] == ['api.example.com', 'files.example.net']


def test_availability_follows_the_current_org(saas_secrets_client):
    # Act
    response = saas_secrets_client.get('/secrets/proxy-delivery')

    # Assert
    assert response.status_code == 200
    assert response.json() == {'available': True}


def test_proxy_delivery_is_refused_for_an_org_outside_the_allowlist(
    saas_secrets_client,
):
    # Arrange
    from server.services.feature_flag_service import feature_flag_service

    feature_flag_service.is_org_allowlisted.side_effect = (  # type: ignore[attr-defined]
        lambda key, org, fresh=False: False
    )

    # Act
    response = saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Assert
    assert response.status_code == 400
    assert 'not available' in response.json()['detail']
    assert _listed_secrets(saas_secrets_client) == {}
    assert saas_secrets_client.get('/secrets/proxy-delivery').json() == {
        'available': False
    }


def test_disabled_org_keeps_proxy_delivery_on_edit(saas_secrets_client):
    # Arrange
    from server.services.feature_flag_service import feature_flag_service

    saas_secrets_client.post('/secrets', json=PROXY_SECRET)
    feature_flag_service.is_org_allowlisted.side_effect = (  # type: ignore[attr-defined]
        lambda key, org, fresh=False: False
    )

    # Act: the form sends no delivery while the beta is unavailable.
    edited = saas_secrets_client.put(
        '/secrets/INTERNAL_API_TOKEN',
        json={'name': 'INTERNAL_API_TOKEN', 'description': 'edited'},
    )
    rotated = saas_secrets_client.post(
        '/secrets', json={'name': 'INTERNAL_API_TOKEN', 'value': 'rotated'}
    )
    new_hosts = saas_secrets_client.put(
        '/secrets/INTERNAL_API_TOKEN',
        json={
            'name': 'INTERNAL_API_TOKEN',
            'delivery': 'proxy',
            'proxy_hosts': ['other.example.com'],
        },
    )

    # Assert
    assert edited.status_code == 200
    assert rotated.status_code == 201
    assert new_hosts.status_code == 400
    listed = _listed_secrets(saas_secrets_client)['INTERNAL_API_TOKEN']
    assert listed['delivery'] == 'proxy'
    assert listed['proxy_hosts'] == ['api.example.com', '*.example.org']


def test_proxy_delivery_is_refused_where_no_secret_proxy_runs(
    saas_secrets_client, monkeypatch
):
    # Arrange
    monkeypatch.delenv('SECRET_PROXY_ENABLED')

    # Act
    response = saas_secrets_client.post('/secrets', json=PROXY_SECRET)

    # Assert
    assert response.status_code == 400
    assert 'not available' in response.json()['detail']
    assert _listed_secrets(saas_secrets_client) == {}


@pytest.mark.parametrize(
    'proxy_hosts',
    [
        [],
        ['*'],
        ['*.com'],
        ['https://api.example.com'],
        ['api.example.com/v1'],
        ['api.example.com:443'],
    ],
    ids=['none', 'any-host', 'whole-tld', 'url', 'path', 'port'],
)
def test_proxy_delivery_requires_approved_host_names(saas_secrets_client, proxy_hosts):
    # Act
    response = saas_secrets_client.post(
        '/secrets', json={**PROXY_SECRET, 'proxy_hosts': proxy_hosts}
    )

    # Assert
    assert response.status_code == 422
    assert _listed_secrets(saas_secrets_client) == {}


def test_codex_credential_file_cannot_use_proxy_delivery(saas_secrets_client):
    # Arrange: a valid Codex login, so only the delivery can be refused.
    codex_auth = json.dumps({'auth_mode': 'chatgpt', 'tokens': {'refresh_token': 'r0'}})

    # Act
    response = saas_secrets_client.post(
        '/secrets',
        json={**PROXY_SECRET, 'name': 'CODEX_AUTH_JSON', 'value': codex_auth},
    )

    # Assert
    assert response.status_code == 400
    assert 'proxy delivery' in response.json()['detail']


@pytest.mark.asyncio
async def test_update_renames_and_replaces_value_in_one_request(
    test_client, file_secrets_store
):
    await file_secrets_store.store(
        Secrets(
            custom_secrets={
                'OLD_NAME': CustomSecret(secret=SecretStr('old-value')),
                'OTHER': CustomSecret(secret=SecretStr('other-value')),
            },
            provider_tokens={
                ProviderType.GITHUB: ProviderToken(token=SecretStr('github-token'))
            },
        )
    )

    response = test_client.put(
        '/secrets/OLD_NAME',
        json={'name': 'NEW_NAME', 'value': 'new-value', 'description': 'renamed'},
    )

    assert response.status_code == 200
    stored = await file_secrets_store.load()
    assert set(stored.custom_secrets) == {'NEW_NAME', 'OTHER'}
    assert stored.custom_secrets['NEW_NAME'].secret.get_secret_value() == 'new-value'
    assert stored.custom_secrets['NEW_NAME'].description == 'renamed'
    assert stored.custom_secrets['OTHER'].secret.get_secret_value() == 'other-value'
    assert ProviderType.GITHUB in stored.provider_tokens


@pytest.mark.asyncio
async def test_update_replaces_value_without_rename(test_client, file_secrets_store):
    await file_secrets_store.store(
        Secrets(custom_secrets={'API_KEY': CustomSecret(secret=SecretStr('old'))})
    )

    response = test_client.put(
        '/secrets/API_KEY', json={'name': 'API_KEY', 'value': 'new'}
    )

    assert response.status_code == 200
    stored = await file_secrets_store.load()
    assert stored.custom_secrets['API_KEY'].secret.get_secret_value() == 'new'


@pytest.mark.asyncio
async def test_update_accepts_empty_value(test_client, file_secrets_store):
    await file_secrets_store.store(
        Secrets(custom_secrets={'API_KEY': CustomSecret(secret=SecretStr('old'))})
    )

    response = test_client.put(
        '/secrets/API_KEY', json={'name': 'API_KEY', 'value': ''}
    )

    assert response.status_code == 200
    stored = await file_secrets_store.load()
    assert stored.custom_secrets['API_KEY'].secret.get_secret_value() == ''


@pytest.mark.asyncio
async def test_rename_collision_with_value_changes_nothing(
    test_client, file_secrets_store
):
    await file_secrets_store.store(
        Secrets(
            custom_secrets={
                'SOURCE': CustomSecret(secret=SecretStr('source-value')),
                'TARGET': CustomSecret(secret=SecretStr('target-value')),
            }
        )
    )

    response = test_client.put(
        '/secrets/SOURCE', json={'name': 'TARGET', 'value': 'replacement'}
    )

    assert response.status_code == 400
    stored = await file_secrets_store.load()
    assert set(stored.custom_secrets) == {'SOURCE', 'TARGET'}
    assert stored.custom_secrets['SOURCE'].secret.get_secret_value() == 'source-value'
    assert stored.custom_secrets['TARGET'].secret.get_secret_value() == 'target-value'


@pytest.mark.asyncio
async def test_rejected_value_does_not_commit_rename(test_client, file_secrets_store):
    await file_secrets_store.store(
        Secrets(custom_secrets={'OTHER_JSON': CustomSecret(secret=SecretStr('{}'))})
    )

    response = test_client.put(
        '/secrets/OTHER_JSON',
        json={'name': 'CODEX_AUTH_JSON', 'value': '{"invalid": true}'},
    )

    assert response.status_code == 400
    stored = await file_secrets_store.load()
    assert set(stored.custom_secrets) == {'OTHER_JSON'}
    assert stored.custom_secrets['OTHER_JSON'].secret.get_secret_value() == '{}'


@pytest.mark.asyncio
async def test_retried_rename_with_value_does_not_duplicate(
    test_client, file_secrets_store
):
    await file_secrets_store.store(
        Secrets(custom_secrets={'OLD_NAME': CustomSecret(secret=SecretStr('old'))})
    )
    body = {'name': 'NEW_NAME', 'value': 'new'}

    first = test_client.put('/secrets/OLD_NAME', json=body)
    retry = test_client.put('/secrets/OLD_NAME', json=body)

    assert first.status_code == 200
    assert retry.status_code == 404
    stored = await file_secrets_store.load()
    assert set(stored.custom_secrets) == {'NEW_NAME'}
    assert stored.custom_secrets['NEW_NAME'].secret.get_secret_value() == 'new'


@pytest.mark.asyncio
async def test_saas_rename_with_value_leaves_shared_and_other_users_rows(
    test_client, async_session_maker, create_org, monkeypatch
):
    monkeypatch.setattr(
        'storage.saas_secrets_store.a_session_maker', async_session_maker
    )
    org_id = create_org().id
    monkeypatch.setattr(
        'storage.saas_secrets_store.UserStore.get_user_by_id',
        AsyncMock(return_value=MagicMock(current_org_id=org_id)),
    )
    jwt_svc = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)]
    )
    store = SaasSecretsStore('user-a', jwt_svc, effective_org_id=org_id)

    async with async_session_maker() as session:
        for user_id, name, value, shared in [
            ('user-a', 'OLD_NAME', 'old', False),
            ('user-b', 'OLD_NAME', 'other-user', False),
            ('admin', 'NEW_NAME', 'shared', True),
        ]:
            session.add(
                StoredCustomSecrets(
                    keycloak_user_id=user_id,
                    org_id=org_id,
                    secret_name=name,
                    secret_value=jwt_svc.encrypt_value(value),
                    is_org_shared=shared,
                )
            )
        await session.commit()

    test_client.app.dependency_overrides[get_secrets_store] = lambda: store
    try:
        response = test_client.put(
            '/secrets/OLD_NAME', json={'name': 'NEW_NAME', 'value': 'new'}
        )
    finally:
        test_client.app.dependency_overrides.clear()

    assert response.status_code == 200
    async with async_session_maker() as session:
        rows = (await session.execute(select(StoredCustomSecrets))).scalars().all()
    values = {
        (r.keycloak_user_id, r.secret_name, r.is_org_shared): jwt_svc.decrypt_value(
            r.secret_value
        )
        for r in rows
    }
    assert values == {
        ('user-a', 'NEW_NAME', False): 'new',
        ('user-b', 'OLD_NAME', False): 'other-user',
        ('admin', 'NEW_NAME', True): 'shared',
    }
