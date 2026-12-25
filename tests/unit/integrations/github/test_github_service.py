from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from pydantic import SecretStr

from openhands.app_server.integrations.github.github_service import GitHubService
from openhands.app_server.integrations.service_types import (
    AuthenticationError,
    OwnerType,
    ProviderType,
    Repository,
    UnknownException,
    User,
)
from openhands.app_server.types import AppMode


@pytest.mark.asyncio
async def test_github_service_token_handling():
    # Test initialization with SecretStr token
    token = SecretStr('test-token')
    service = GitHubService(user_id=None, token=token)
    assert service.token == token
    assert service.token.get_secret_value() == 'test-token'

    # Test headers contain the token correctly
    headers = await service._get_headers()
    assert headers['Authorization'] == 'Bearer test-token'
    assert headers['Accept'] == 'application/vnd.github.v3+json'

    # Test initialization without token
    service = GitHubService(user_id='test-user')
    assert service.token == SecretStr('')


@pytest.mark.asyncio
async def test_github_service_token_refresh():
    # Test that token refresh is only attempted when refresh=True
    token = SecretStr('test-token')
    service = GitHubService(user_id=None, token=token)
    assert not service.refresh

    # Test token expiry detection
    assert service._has_token_expired(401)
    assert not service._has_token_expired(200)
    assert not service._has_token_expired(404)

    # Test get_latest_token returns a copy of the current token
    latest_token = await service.get_latest_token()
    assert isinstance(latest_token, SecretStr)
    assert latest_token.get_secret_value() == 'test-token'  # Compare with known value


@pytest.mark.asyncio
async def test_github_service_fetch_data():
    # Mock httpx.AsyncClient for testing API calls
    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {'login': 'test-user'}
    mock_response.raise_for_status = Mock()

    mock_client = AsyncMock()
    mock_client.get.return_value = mock_response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with patch('httpx.AsyncClient', return_value=mock_client):
        service = GitHubService(user_id=None, token=SecretStr('test-token'))
        _ = await service._make_request('https://api.github.com/user')

        # Verify the request was made with correct headers
        mock_client.get.assert_called_once()
        call_args = mock_client.get.call_args
        headers = call_args[1]['headers']
        assert headers['Authorization'] == 'Bearer test-token'

        # Test error handling with 401 status code
        mock_response.status_code = 401
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            message='401 Unauthorized', request=Mock(), response=mock_response
        )

        # Reset the mock to test error handling
        mock_client.get.reset_mock()
        mock_client.get.return_value = mock_response

        with pytest.raises(AuthenticationError):
            _ = await service._make_request('https://api.github.com/user')


@pytest.mark.asyncio
async def test_github_get_repositories_with_user_owner_type():
    """Test that get_repositories correctly sets owner_type field for user repositories."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    # Mock repository data for user repositories
    mock_repo_data = [
        {
            'id': 123,
            'full_name': 'test-user/test-repo',
            'private': False,
            'stargazers_count': 10,
            'owner': {'type': 'User'},  # User repository
        },
        {
            'id': 456,
            'full_name': 'test-user/another-repo',
            'private': True,
            'stargazers_count': 5,
            'owner': {'type': 'User'},  # User repository
        },
    ]

    with (
        patch.object(service, '_fetch_paginated_repos', return_value=mock_repo_data),
        patch.object(service, 'get_installations', return_value=[123]),
    ):
        repositories = await service.get_all_repositories('pushed', AppMode.SAAS)

        # Verify we got the expected number of repositories
        assert len(repositories) == 2

        # Verify owner_type is correctly set for user repositories
        for repo in repositories:
            assert repo.owner_type == OwnerType.USER
            assert isinstance(repo, Repository)
            assert repo.git_provider == ProviderType.GITHUB


@pytest.mark.asyncio
async def test_github_get_repositories_with_organization_owner_type():
    """Test that get_repositories correctly sets owner_type field for organization repositories."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    # Mock repository data for organization repositories
    mock_repo_data = [
        {
            'id': 789,
            'full_name': 'test-org/org-repo',
            'private': False,
            'stargazers_count': 25,
            'owner': {'type': 'Organization'},  # Organization repository
        },
        {
            'id': 101,
            'full_name': 'test-org/another-org-repo',
            'private': True,
            'stargazers_count': 15,
            'owner': {'type': 'Organization'},  # Organization repository
        },
    ]

    with (
        patch.object(service, '_fetch_paginated_repos', return_value=mock_repo_data),
        patch.object(service, 'get_installations', return_value=[123]),
    ):
        repositories = await service.get_all_repositories('pushed', AppMode.SAAS)

        # Verify we got the expected number of repositories
        assert len(repositories) == 2

        # Verify owner_type is correctly set for organization repositories
        for repo in repositories:
            assert repo.owner_type == OwnerType.ORGANIZATION
            assert isinstance(repo, Repository)
            assert repo.git_provider == ProviderType.GITHUB


@pytest.mark.asyncio
async def test_github_get_repositories_mixed_owner_types():
    """Test that get_repositories correctly handles mixed user and organization repositories."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    # Mock repository data with mixed owner types
    mock_repo_data = [
        {
            'id': 123,
            'full_name': 'test-user/user-repo',
            'private': False,
            'stargazers_count': 10,
            'owner': {'type': 'User'},  # User repository
        },
        {
            'id': 456,
            'full_name': 'test-org/org-repo',
            'private': True,
            'stargazers_count': 25,
            'owner': {'type': 'Organization'},  # Organization repository
        },
    ]

    with (
        patch.object(service, '_fetch_paginated_repos', return_value=mock_repo_data),
        patch.object(service, 'get_installations', return_value=[123]),
    ):
        repositories = await service.get_all_repositories('pushed', AppMode.SAAS)

        # Verify we got the expected number of repositories
        assert len(repositories) == 2

        # Verify owner_type is correctly set for each repository
        user_repo = next(repo for repo in repositories if 'user-repo' in repo.full_name)
        org_repo = next(repo for repo in repositories if 'org-repo' in repo.full_name)

        assert user_repo.owner_type == OwnerType.USER
        assert org_repo.owner_type == OwnerType.ORGANIZATION


@pytest.mark.asyncio
async def test_github_get_repositories_owner_type_fallback():
    """Test that owner_type defaults to USER when owner type is not 'Organization'."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    # Mock repository data with missing or unexpected owner type
    mock_repo_data = [
        {
            'id': 123,
            'full_name': 'test-user/test-repo',
            'private': False,
            'stargazers_count': 10,
            'owner': {'type': 'User'},  # Explicitly User
        },
        {
            'id': 456,
            'full_name': 'test-user/another-repo',
            'private': True,
            'stargazers_count': 5,
            'owner': {'type': 'Bot'},  # Unexpected type
        },
        {
            'id': 789,
            'full_name': 'test-user/third-repo',
            'private': False,
            'stargazers_count': 15,
            'owner': {},  # Missing type
        },
    ]

    with (
        patch.object(service, '_fetch_paginated_repos', return_value=mock_repo_data),
        patch.object(service, 'get_installations', return_value=[123]),
    ):
        repositories = await service.get_all_repositories('pushed', AppMode.SAAS)

        # Verify all repositories default to USER owner_type
        for repo in repositories:
            assert repo.owner_type == OwnerType.USER


@pytest.mark.asyncio
async def test_github_search_repositories_with_organizations():
    """Test that search_repositories includes the user account when the app is installed on it."""
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))

    # Mock user data
    mock_user = User(
        id='123', login='testuser', avatar_url='https://example.com/avatar.jpg'
    )

    # Mock search response
    mock_search_response = {
        'items': [
            {
                'id': 1,
                'name': 'OpenHands',
                'full_name': 'All-Hands-AI/OpenHands',
                'private': False,
                'html_url': 'https://github.com/All-Hands-AI/OpenHands',
                'clone_url': 'https://github.com/All-Hands-AI/OpenHands.git',
                'pushed_at': '2023-01-01T00:00:00Z',
                'owner': {'login': 'All-Hands-AI', 'type': 'Organization'},
            }
        ]
    }

    with (
        patch.object(service, 'get_user', return_value=mock_user),
        patch.object(
            service,
            'get_installation_accounts',
            return_value=[
                {'login': 'testuser', 'type': 'User'},
                {'login': 'All-Hands-AI', 'type': 'Organization'},
                {'login': 'example-org', 'type': 'Organization'},
            ],
        ),
        patch.object(
            service, '_make_request', return_value=(mock_search_response, {})
        ) as mock_request,
    ):
        repositories = await service.search_repositories(
            query='openhands',
            per_page=10,
            sort='stars',
            order='desc',
            public=False,
            app_mode=AppMode.SAAS,
        )

        # Verify that separate requests were made for user and each organization
        assert mock_request.call_count == 3

        # Check the calls made
        calls = mock_request.call_args_list

        # First call should be for user repositories
        user_call = calls[0]
        user_params = user_call[0][1]  # Second argument is params
        assert user_params['q'] == 'in:name openhands user:testuser'

        # Second call should be for first organization
        org1_call = calls[1]
        org1_params = org1_call[0][1]
        assert org1_params['q'] == 'openhands org:All-Hands-AI'

        # Third call should be for second organization
        org2_call = calls[2]
        org2_params = org2_call[0][1]
        assert org2_params['q'] == 'openhands org:example-org'

        # Verify repositories are returned (3 copies since each call returns the same mock response)
        assert len(repositories) == 3
        assert all(repo.full_name == 'All-Hands-AI/OpenHands' for repo in repositories)


_ORG_ONLY_ACCOUNTS = [
    {'login': 'All-Hands-AI', 'type': 'Organization'},
    {'login': 'someone-else', 'type': 'User'},
]
_SCOPE_FLAG = 'GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS'


@pytest.fixture(autouse=True)
def _clean_scope_flag(monkeypatch):
    """No env value, no flag row and an empty flag cache unless a test sets them."""
    from server.services.feature_flag_service import FeatureFlagService

    monkeypatch.delenv(_SCOPE_FLAG, raising=False)
    FeatureFlagService._cache.clear()
    with (
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.list_rules',
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        yield
    FeatureFlagService._cache.clear()


async def _saas_search_queries(
    accounts: list[dict], db_flag: bool | None = None
) -> list[str]:
    """Run a SaaS search; ``db_flag`` is the flag's database row, or None for no row."""
    from storage.feature_flag import FeatureFlag

    flag = (
        None
        if db_flag is None
        else FeatureFlag(key=_SCOPE_FLAG, enabled=db_flag, description=None)
    )
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))
    mock_user = User(
        id='123', login='testuser', avatar_url='https://example.com/avatar.jpg'
    )
    with (
        patch.object(service, 'get_user', return_value=mock_user),
        patch.object(service, 'get_installation_accounts', return_value=accounts),
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.get_flag',
            new_callable=AsyncMock,
            return_value=flag,
        ),
        patch(
            'server.services.feature_flag_service.FeatureFlagStore.list_rules',
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch.object(
            service, '_make_request', return_value=({'items': []}, {})
        ) as mock_request,
    ):
        await service.search_repositories(
            query='openhands',
            per_page=10,
            sort='stars',
            order='desc',
            public=False,
            app_mode=AppMode.SAAS,
        )
    return [c[0][1]['q'] for c in mock_request.call_args_list]


_UNSCOPED_QUERIES = [
    'in:name openhands user:testuser',
    'openhands org:All-Hands-AI',
]
_SCOPED_QUERIES = ['openhands org:All-Hands-AI']


@pytest.mark.asyncio
async def test_github_search_repositories_saas_scoped_by_database_flag():
    queries = await _saas_search_queries(_ORG_ONLY_ACCOUNTS, db_flag=True)

    assert queries == _SCOPED_QUERIES


@pytest.mark.asyncio
async def test_github_search_repositories_saas_database_flag_overrides_env(
    monkeypatch,
):
    monkeypatch.setenv(_SCOPE_FLAG, 'true')

    queries = await _saas_search_queries(_ORG_ONLY_ACCOUNTS, db_flag=False)

    assert queries == _UNSCOPED_QUERIES


@pytest.mark.asyncio
@pytest.mark.parametrize('env_value', ['true', '1', 'TRUE'])
async def test_github_search_repositories_saas_scoped_by_env_without_database_row(
    monkeypatch, env_value
):
    monkeypatch.setenv(_SCOPE_FLAG, env_value)

    queries = await _saas_search_queries(_ORG_ONLY_ACCOUNTS)

    assert queries == _SCOPED_QUERIES


@pytest.mark.asyncio
@pytest.mark.parametrize('env_value', [None, 'false', '0'])
async def test_github_search_repositories_saas_unscoped_by_default(
    monkeypatch, env_value
):
    if env_value is not None:
        monkeypatch.setenv(_SCOPE_FLAG, env_value)

    queries = await _saas_search_queries(_ORG_ONLY_ACCOUNTS)

    assert queries == _UNSCOPED_QUERIES


@pytest.mark.asyncio
async def test_github_search_repositories_saas_scoped_skips_user_even_with_user_installation():
    queries = await _saas_search_queries(
        [{'login': 'testuser', 'type': 'User'}, *_ORG_ONLY_ACCOUNTS], db_flag=True
    )

    assert queries == _SCOPED_QUERIES


@pytest.mark.asyncio
async def test_github_search_repositories_non_saas_searches_user_repos():
    """Outside SaaS mode, the user's own repos are always searched."""
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))
    mock_user = User(
        id='123', login='testuser', avatar_url='https://example.com/avatar.jpg'
    )

    with (
        patch.object(service, 'get_user', return_value=mock_user),
        patch.object(service, 'get_user_organizations', return_value=[]),
        patch.object(
            service, '_make_request', return_value=({'items': []}, {})
        ) as mock_request,
    ):
        await service.search_repositories(
            query='openhands',
            per_page=10,
            sort='stars',
            order='desc',
            public=False,
            app_mode=AppMode.OPENHANDS,
        )

    queries = [c[0][1]['q'] for c in mock_request.call_args_list]
    assert queries == ['in:name openhands user:testuser']


def _search_response(status_code: int, items: list | None = None) -> httpx.Response:
    request = httpx.Request('GET', 'https://api.github.com/search/repositories')
    return httpx.Response(status_code, json={'items': items or []}, request=request)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'public, query',
    [
        (False, 'missing-org/repo'),
        (True, 'https://github.com/missing-org/repo'),
    ],
    ids=['private_org_query', 'public_url_query'],
)
async def test_github_search_repositories_unknown_org_returns_no_results(public, query):
    """GitHub answers 422 for an org it cannot find or the token cannot see."""
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))

    with patch.object(
        service,
        'execute_request',
        new=AsyncMock(return_value=_search_response(422)),
    ):
        repositories = await service.search_repositories(
            query=query,
            per_page=10,
            sort='stars',
            order='desc',
            public=public,
            app_mode=AppMode.OPENHANDS,
        )

    assert repositories == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'mock_kwargs',
    [
        {'return_value': _search_response(500)},
        {'side_effect': httpx.ConnectError('connection refused')},
    ],
    ids=['http_500', 'connection_error'],
)
async def test_github_search_repositories_other_errors_still_raise(mock_kwargs):
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))

    with patch.object(service, 'execute_request', new=AsyncMock(**mock_kwargs)):
        with pytest.raises(UnknownException):
            await service.search_repositories(
                query='some-org/repo',
                per_page=10,
                sort='stars',
                order='desc',
                public=False,
                app_mode=AppMode.OPENHANDS,
            )


@pytest.mark.asyncio
async def test_github_get_user_organizations():
    """Test that get_user_organizations fetches user's organizations."""
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))

    mock_orgs_response = [
        {'login': 'All-Hands-AI', 'id': 1},
        {'login': 'example-org', 'id': 2},
    ]

    with patch.object(service, '_make_request', return_value=(mock_orgs_response, {})):
        orgs = await service.get_user_organizations()

        assert orgs == ['All-Hands-AI', 'example-org']


@pytest.mark.asyncio
async def test_github_get_user_organizations_error_handling():
    """Test that get_user_organizations handles errors gracefully."""
    service = GitHubService(user_id='test-user', token=SecretStr('test-token'))

    with patch.object(service, '_make_request', side_effect=Exception('API Error')):
        orgs = await service.get_user_organizations()

        # Should return empty list on error
        assert orgs == []


@pytest.mark.asyncio
async def test_github_service_base_url_configuration():
    """Test that BASE_URL is correctly configured based on base_domain."""
    # Test default GitHub.com configuration
    service = GitHubService(user_id=None, token=SecretStr('test-token'))
    assert service.BASE_URL == 'https://api.github.com'

    # Test GitHub Enterprise Server configuration
    service = GitHubService(
        user_id=None, token=SecretStr('test-token'), base_domain='github.enterprise.com'
    )
    assert service.BASE_URL == 'https://github.enterprise.com/api/v3'

    # Test that github.com base_domain doesn't change the URL
    service = GitHubService(
        user_id=None, token=SecretStr('test-token'), base_domain='github.com'
    )
    assert service.BASE_URL == 'https://api.github.com'


@pytest.mark.parametrize(
    ('base_domain', 'rest', 'graphql'),
    [
        (None, 'https://api.github.com', 'https://api.github.com/graphql'),
        ('github.com', 'https://api.github.com', 'https://api.github.com/graphql'),
        # GitHub Enterprise Cloud with data residency: api.TENANT.ghe.com.
        (
            'octo-tenant.ghe.com',
            'https://api.octo-tenant.ghe.com',
            'https://api.octo-tenant.ghe.com/graphql',
        ),
        # A linked account's host is as the admin typed it, in any case.
        (
            'Octo-Tenant.GHE.com',
            'https://api.octo-tenant.ghe.com',
            'https://api.octo-tenant.ghe.com/graphql',
        ),
        # GitHub Enterprise Server keeps /api/v3 and /api/graphql, including
        # hosts that merely contain ghe.com and are not a single tenant label.
        (
            'github.enterprise.com',
            'https://github.enterprise.com/api/v3',
            'https://github.enterprise.com/api/graphql',
        ),
        (
            'GitHub.Enterprise.com',
            'https://GitHub.Enterprise.com/api/v3',
            'https://GitHub.Enterprise.com/api/graphql',
        ),
        (
            'ghe.com.example.com',
            'https://ghe.com.example.com/api/v3',
            'https://ghe.com.example.com/api/graphql',
        ),
        (
            'git.octo.ghe.com.example.net',
            'https://git.octo.ghe.com.example.net/api/v3',
            'https://git.octo.ghe.com.example.net/api/graphql',
        ),
    ],
)
def test_github_service_api_urls_by_host(base_domain, rest, graphql):
    service = GitHubService(
        user_id=None, token=SecretStr('test-token'), base_domain=base_domain
    )
    assert (service.BASE_URL, service.GRAPHQL_URL) == (rest, graphql)


@pytest.mark.asyncio
async def test_github_service_graphql_url_enterprise_server():
    """Test that GraphQL URL is correctly constructed for GitHub Enterprise Server."""
    # Mock httpx.AsyncClient for testing GraphQL calls
    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {'data': {'viewer': {'login': 'test-user'}}}
    mock_response.raise_for_status = Mock()

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with patch('httpx.AsyncClient', return_value=mock_client):
        # Test GitHub Enterprise Server
        service = GitHubService(
            user_id=None,
            token=SecretStr('test-token'),
            base_domain='github.enterprise.com',
        )

        query = 'query { viewer { login } }'
        variables = {}

        await service.execute_graphql_query(query, variables)

        # Verify the GraphQL request was made to the CORRECT URL
        # For GitHub Enterprise Server, it should be /api/graphql, not /api/v3/graphql
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args
        actual_url = call_args[0][0]  # First positional argument is the URL

        # After the fix, GraphQL URL should be correctly constructed for GitHub Enterprise Server
        # The URL should be /api/graphql, not /api/v3/graphql
        assert actual_url == 'https://github.enterprise.com/api/graphql'


@pytest.mark.asyncio
async def test_resolve_primary_email_selects_primary_verified():
    """_resolve_primary_email returns the email marked primary and verified."""
    from openhands.app_server.integrations.github.service.base import GitHubMixinBase

    emails = [
        {'email': 'secondary@example.com', 'primary': False, 'verified': True},
        {'email': 'primary@example.com', 'primary': True, 'verified': True},
        {'email': 'unverified@example.com', 'primary': False, 'verified': False},
    ]
    result = GitHubMixinBase._resolve_primary_email(emails)
    assert result == 'primary@example.com'


@pytest.mark.asyncio
async def test_resolve_primary_email_returns_none_when_no_primary():
    """_resolve_primary_email returns None when no email is marked primary."""
    from openhands.app_server.integrations.github.service.base import GitHubMixinBase

    emails = [
        {'email': 'a@example.com', 'primary': False, 'verified': True},
        {'email': 'b@example.com', 'primary': False, 'verified': True},
    ]
    result = GitHubMixinBase._resolve_primary_email(emails)
    assert result is None


@pytest.mark.asyncio
async def test_resolve_primary_email_returns_none_when_primary_not_verified():
    """_resolve_primary_email returns None when primary email is not verified."""
    from openhands.app_server.integrations.github.service.base import GitHubMixinBase

    emails = [
        {'email': 'primary@example.com', 'primary': True, 'verified': False},
        {'email': 'other@example.com', 'primary': False, 'verified': True},
    ]
    result = GitHubMixinBase._resolve_primary_email(emails)
    assert result is None


@pytest.mark.asyncio
async def test_resolve_primary_email_returns_none_for_empty_list():
    """_resolve_primary_email returns None for an empty list."""
    from openhands.app_server.integrations.github.service.base import GitHubMixinBase

    result = GitHubMixinBase._resolve_primary_email([])
    assert result is None


@pytest.mark.asyncio
async def test_get_user_emails():
    """get_user_emails calls /user/emails and returns the response."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    mock_emails = [
        {'email': 'primary@example.com', 'primary': True, 'verified': True},
        {'email': 'secondary@example.com', 'primary': False, 'verified': True},
    ]

    with patch.object(service, '_make_request', return_value=(mock_emails, {})):
        emails = await service.get_user_emails()

        assert emails == mock_emails


@pytest.mark.asyncio
async def test_get_user_uses_email_from_user_endpoint():
    """get_user does NOT call /user/emails when /user returns an email."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    mock_user_response = {
        'id': 123,
        'login': 'testuser',
        'avatar_url': 'https://example.com/avatar.jpg',
        'company': 'TestCo',
        'name': 'Test User',
        'email': 'user@example.com',
    }

    with patch.object(
        service, '_make_request', return_value=(mock_user_response, {})
    ) as mock_request:
        user = await service.get_user()

        assert user.email == 'user@example.com'
        # Only one call to _make_request (/user), no /user/emails call
        mock_request.assert_called_once()


@pytest.mark.asyncio
async def test_get_user_falls_back_to_user_emails():
    """get_user calls /user/emails when /user returns null email."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    mock_user_response = {
        'id': 123,
        'login': 'testuser',
        'avatar_url': 'https://example.com/avatar.jpg',
        'company': 'TestCo',
        'name': 'Test User',
        'email': None,
    }

    mock_emails = [
        {'email': 'secondary@example.com', 'primary': False, 'verified': True},
        {'email': 'primary@example.com', 'primary': True, 'verified': True},
    ]

    with (
        patch.object(service, '_make_request', return_value=(mock_user_response, {})),
        patch.object(service, 'get_user_emails', return_value=mock_emails),
    ):
        user = await service.get_user()

        assert user.email == 'primary@example.com'


@pytest.mark.asyncio
async def test_get_user_handles_user_emails_api_failure():
    """get_user handles /user/emails failure gracefully — email stays None."""
    service = GitHubService(user_id=None, token=SecretStr('test-token'))

    mock_user_response = {
        'id': 123,
        'login': 'testuser',
        'avatar_url': 'https://example.com/avatar.jpg',
        'company': None,
        'name': 'Test User',
        'email': None,
    }

    with (
        patch.object(service, '_make_request', return_value=(mock_user_response, {})),
        patch.object(
            service,
            'get_user_emails',
            side_effect=Exception('API Error'),
        ),
    ):
        user = await service.get_user()

        # Email should remain None — no crash
        assert user.email is None
        assert user.login == 'testuser'
        assert user.name == 'Test User'


@pytest.mark.asyncio
async def test_github_service_graphql_url_github_com():
    """Test that GraphQL URL is correctly constructed for GitHub.com."""
    # Mock httpx.AsyncClient for testing GraphQL calls
    mock_response = Mock()
    mock_response.status_code = 200
    mock_response.json.return_value = {'data': {'viewer': {'login': 'test-user'}}}
    mock_response.raise_for_status = Mock()

    mock_client = AsyncMock()
    mock_client.post.return_value = mock_response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None

    with patch('httpx.AsyncClient', return_value=mock_client):
        # Test GitHub.com (should work correctly)
        service = GitHubService(user_id=None, token=SecretStr('test-token'))

        query = 'query { viewer { login } }'
        variables = {}

        await service.execute_graphql_query(query, variables)

        # Verify the GraphQL request was made to the correct URL for GitHub.com
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args
        actual_url = call_args[0][0]  # First positional argument is the URL

        # This should be correct for GitHub.com
        assert actual_url == 'https://api.github.com/graphql'
