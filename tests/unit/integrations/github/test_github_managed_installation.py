"""Repository listing and search for a service account's GitHub App
installation token (``ProviderToken.managed``), on github.com and on a
GitHub Enterprise Cloud tenant, next to the unchanged linked-user paths."""

from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr

from openhands.app_server.integrations.provider import ProviderHandler, ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.types import AppMode

TENANT = 'octo-tenant.ghe.com'


def _repo(full_name: str, **extra) -> dict:
    owner, name = full_name.split('/')
    return {
        'id': abs(hash(full_name)) % 10**9,
        'full_name': full_name,
        'name': name,
        'owner': {'login': owner, 'type': 'Organization'},
        'private': True,
        'stargazers_count': extra.pop('stars', 0),
        'forks_count': extra.pop('forks', 0),
        'updated_at': extra.pop('updated_at', '2026-01-01T00:00:00Z'),
        'pushed_at': extra.pop('pushed_at', '2026-01-01T00:00:00Z'),
        **extra,
    }


# The installation can reach these; anything else is outside it.
INSTALLED = [
    _repo('acme/smoke-test', stars=1, pushed_at='2026-03-01T00:00:00Z'),
    _repo('acme/widgets', stars=9, pushed_at='2026-05-01T00:00:00Z'),
    _repo('acme/widgets-docs', stars=4, pushed_at='2026-04-01T00:00:00Z'),
]


def _handler(host: str | None = None, managed: bool = True, installation_id=456):
    token = ProviderToken(
        token=SecretStr('ghs-installation' if managed else 'gho-user'),
        host=host,
        managed=managed,
        github_installation_id=installation_id if managed else None,
    )
    return ProviderHandler(
        provider_tokens=MappingProxyType({ProviderType.GITHUB: token})
    )


class _GitHub:
    """Records requests; serves the installation's repositories in pages."""

    def __init__(
        self,
        repos: list[dict] = INSTALLED,
        page_size: int | None = None,
        total_count: int | None = None,
    ):
        self.repos = repos
        self.page_size = page_size
        self.total_count = len(repos) if total_count is None else total_count
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, url, params=None, method=None):
        params = dict(params or {})
        self.calls.append((url, params))
        if url.endswith('/installation/repositories'):
            per_page = self.page_size or int(params.get('per_page', 30))
            page = int(params.get('page', 1))
            chunk = self.repos[(page - 1) * per_page : page * per_page]
            more = page * per_page < len(self.repos)
            headers = {'Link': '<next>; rel="next"'} if more else {}
            return {'total_count': self.total_count, 'repositories': chunk}, headers
        if url.endswith('/user/repos'):
            return [_repo('someone/personal')], {}
        raise AssertionError(f'unexpected request {url}')

    @property
    def urls(self) -> list[str]:
        return [url for url, _ in self.calls]


def _service(handler: ProviderHandler, github: _GitHub):
    service = handler.get_service(ProviderType.GITHUB)
    # The bound async method, not the instance: AsyncMock awaits a side_effect
    # only when it is a coroutine function, and an instance with an async
    # __call__ is not one, so its coroutine would be returned unawaited.
    service._make_request = AsyncMock(side_effect=github.__call__)  # type: ignore[method-assign]
    return service


@pytest.mark.parametrize(
    ('host', 'api'),
    [(None, 'https://api.github.com'), (TENANT, f'https://api.{TENANT}')],
)
def test_only_a_managed_github_token_uses_the_installation(host, api):
    managed = _handler(host).get_service(ProviderType.GITHUB)
    assert managed.managed_installation is True
    assert managed.managed_installation_id == 456
    # Never refreshed through a user's linked-account token stores.
    assert managed.refresh is False
    assert managed.BASE_URL == api

    linked = _handler(host, managed=False).get_service(ProviderType.GITHUB)
    assert linked.managed_installation is False
    assert linked.managed_installation_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('host', 'api'),
    [(None, 'https://api.github.com'), (TENANT, f'https://api.{TENANT}')],
)
async def test_listing_pages_through_the_installation_repositories(host, api):
    github = _GitHub(page_size=2)
    handler = _handler(host)
    service = _service(handler, github)

    with patch.object(handler, 'get_service', return_value=service):
        first = await handler.get_repositories(
            sort='pushed',
            app_mode=AppMode.SAAS,
            selected_provider=ProviderType.GITHUB,
            page=1,
            per_page=2,
            installation_id=None,
        )
        second = await handler.get_repositories(
            sort='pushed',
            app_mode=AppMode.SAAS,
            selected_provider=ProviderType.GITHUB,
            page=2,
            per_page=2,
            installation_id=None,
        )

    assert [r.full_name for r in first] == ['acme/smoke-test', 'acme/widgets']
    assert [r.full_name for r in second] == ['acme/widgets-docs']
    assert github.calls == [
        (f'{api}/installation/repositories', {'page': '1', 'per_page': '2'}),
        (f'{api}/installation/repositories', {'page': '2', 'per_page': '2'}),
    ]


@pytest.mark.asyncio
async def test_listing_honors_only_the_tokens_own_installation_id():
    github = _GitHub()
    service = _service(_handler(), github)

    own = await service.get_paginated_repos(1, 100, 'pushed', '456')
    other = await service.get_paginated_repos(1, 100, 'pushed', '999')

    assert [r.full_name for r in own] == [r['full_name'] for r in INSTALLED]
    assert other == []
    assert len(github.calls) == 1


@pytest.mark.asyncio
async def test_installations_of_a_managed_token_are_its_own_installation():
    github = _GitHub()
    handler = _handler(TENANT)
    service = _service(handler, github)
    with patch.object(handler, 'get_service', return_value=service):
        assert await handler.get_github_installations() == ['456']
    assert github.calls == []


@pytest.mark.asyncio
async def test_all_repositories_read_every_installation_page_newest_push_first():
    github = _GitHub(page_size=1)
    service = _service(_handler(TENANT), github)

    repos = await service.get_all_repositories('pushed', AppMode.SAAS)

    assert [r.full_name for r in repos] == [
        'acme/widgets',
        'acme/widgets-docs',
        'acme/smoke-test',
    ]
    assert github.urls == [f'https://api.{TENANT}/installation/repositories'] * 3
    assert all('/user' not in url for url in github.urls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('query', 'public', 'expected'),
    [
        ('widgets', False, ['acme/widgets', 'acme/widgets-docs']),
        ('ACME/WIDG', False, ['acme/widgets', 'acme/widgets-docs']),
        ('smoke', False, ['acme/smoke-test']),
        ('other/widgets', False, []),
        (f'https://{TENANT}/acme/smoke-test', True, ['acme/smoke-test']),
        (f'https://{TENANT}/acme/smoke-test.git', True, ['acme/smoke-test']),
        # A repository outside the installation, even one the token's search
        # could see, is never returned.
        (f'https://{TENANT}/acme/excluded-private', True, []),
        ('excluded-private', False, []),
    ],
)
async def test_search_matches_only_installation_repositories(query, public, expected):
    github = _GitHub()
    service = _service(_handler(TENANT), github)

    repos = await service.search_repositories(
        query, 100, 'stars', 'desc', public, AppMode.SAAS
    )

    assert [r.full_name for r in repos] == expected
    assert github.urls == [f'https://api.{TENANT}/installation/repositories']


@pytest.mark.asyncio
async def test_search_through_the_handler_sorts_and_caps_to_per_page():
    github = _GitHub()
    handler = _handler()
    service = _service(handler, github)

    with patch.object(handler, 'get_service', return_value=service):
        by_stars_asc = await handler.search_repositories(
            selected_provider=ProviderType.GITHUB,
            query='acme',
            per_page=2,
            sort='stars',
            order='asc',
            app_mode=AppMode.SAAS,
        )

    assert [r.full_name for r in by_stars_asc] == [
        'acme/smoke-test',
        'acme/widgets-docs',
    ]
    assert all(
        url == 'https://api.github.com/installation/repositories' for url in github.urls
    )


@pytest.mark.asyncio
async def test_linked_user_listing_keeps_the_user_endpoints():
    github = _GitHub()
    service = _service(_handler(managed=False), github)

    repos = await service.get_paginated_repos(1, 30, 'pushed', None)

    assert [r.full_name for r in repos] == ['someone/personal']
    assert github.calls == [
        (
            'https://api.github.com/user/repos',
            {'page': '1', 'per_page': '30', 'sort': 'pushed'},
        )
    ]


@pytest.mark.asyncio
async def test_linked_user_search_keeps_github_search():
    service = _handler(managed=False).get_service(ProviderType.GITHUB)
    calls: list[str] = []

    async def github(url, params=None, method=None):
        calls.append(url)
        return {'items': [_repo('someone/widgets')]}, {}

    service._make_request = AsyncMock(side_effect=github)  # type: ignore[method-assign]
    repos = await service.search_repositories(
        'someone/widg', 30, 'stars', 'desc', False, AppMode.SAAS
    )

    assert [r.full_name for r in repos] == ['someone/widgets']
    assert calls == ['https://api.github.com/search/repositories']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('host', 'query', 'expected'),
    [
        # The query and fragment, and any path after the name, are ignored.
        (
            TENANT,
            f'https://{TENANT}/acme/smoke-test?tab=readme-ov-file#readme',
            ['acme/smoke-test'],
        ),
        (
            TENANT,
            f'https://{TENANT.upper()}/acme/smoke-test/tree/main',
            ['acme/smoke-test'],
        ),
        (None, 'https://github.com/acme/smoke-test.git#readme', ['acme/smoke-test']),
        # Not in the installation: nothing, and no global search.
        (None, 'https://github.com/acme/excluded-private', []),
    ],
)
async def test_pasted_url_on_the_connections_web_host_finds_the_repository(
    host, query, expected
):
    github = _GitHub()
    handler = _handler(host)
    service = _service(handler, github)

    with patch.object(handler, 'get_service', return_value=service):
        repos = await handler.search_repositories(
            selected_provider=ProviderType.GITHUB,
            query=query,
            per_page=100,
            sort='stars',
            order='desc',
            app_mode=AppMode.SAAS,
        )

    assert [r.full_name for r in repos] == expected
    assert all(url.endswith('/installation/repositories') for url in github.urls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('host', 'query'),
    [
        # Same owner and name on another GitHub is another repository.
        (TENANT, 'https://github.com/acme/smoke-test'),
        (None, f'https://{TENANT}/acme/smoke-test'),
        (TENANT, f'http://{TENANT}/acme/smoke-test'),
        (TENANT, f'https://{TENANT}.attacker.example/acme/smoke-test'),
        (TENANT, f'https://{TENANT}@attacker.example/acme/smoke-test'),
        (None, 'https://github.com:8443/acme/smoke-test'),
        (TENANT, f'https://{TENANT}/acme'),
        # A malformed authority makes urlsplit itself raise.
        (TENANT, f'https://[{TENANT}/acme/smoke-test'),
    ],
)
async def test_pasted_url_on_another_host_is_refused_before_any_lookup(host, query):
    github = _GitHub()
    handler = _handler(host)
    service = _service(handler, github)

    with patch.object(handler, 'get_service', return_value=service):
        repos = await handler.search_repositories(
            selected_provider=ProviderType.GITHUB,
            query=query,
            per_page=100,
            sort='stars',
            order='desc',
            app_mode=AppMode.SAAS,
        )

    assert repos == []
    assert github.calls == []


@pytest.mark.asyncio
async def test_search_warns_when_the_installation_exceeds_the_search_cap():
    github = _GitHub(total_count=1500)
    service = _service(_handler(TENANT), github)

    with patch(
        'openhands.app_server.integrations.github.service.repos.logger'
    ) as logger:
        repos = await service.search_repositories(
            'smoke', 100, 'stars', 'desc', False, AppMode.SAAS
        )

    assert [r.full_name for r in repos] == ['acme/smoke-test']
    logger.warning.assert_called_once()
    (event,) = logger.warning.call_args.args
    extra = logger.warning.call_args.kwargs['extra']
    assert event == 'github_managed_installation_repositories_truncated'
    assert extra['github_host'] == TENANT
    assert extra['installation_id'] == 456
    assert extra['total_count'] == 1500
    assert extra['max_repos'] == 1000
    assert 'Limit the installation to the repositories' in extra['remedy']
    # Neither the token nor any repository name is logged.
    logged = repr(logger.warning.call_args)
    assert 'ghs-installation' not in logged
    assert 'smoke-test' not in logged


@pytest.mark.asyncio
async def test_search_within_the_cap_does_not_warn():
    github = _GitHub()
    service = _service(_handler(TENANT), github)

    with patch(
        'openhands.app_server.integrations.github.service.repos.logger'
    ) as logger:
        await service.search_repositories(
            'smoke', 100, 'stars', 'desc', False, AppMode.SAAS
        )

    logger.warning.assert_not_called()
