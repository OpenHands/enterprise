"""The marketplace check's visibility signal, provider by provider.

Each case runs the real ``check_marketplace``: the real source parser, host
routing, authenticated-URL resolution and provider service classes. Only the
provider's HTTP replies and the bounded file fetch are faked, so no
provider, network or credential is touched.

``visibility`` drives the settings warning for an organization marketplace:
``'private'`` (not public) is shown only when the provider itself says so;
anything the provider does not establish is ``None`` and shows no warning.
"""

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from pydantic import SecretStr

from openhands.app_server.integrations.azure_devops.azure_devops_service import (
    AzureDevOpsService,
)
from openhands.app_server.integrations.bitbucket.service.base import (
    BitBucketMixinBase,
)
from openhands.app_server.integrations.bitbucket_data_center.service.base import (
    BitbucketDCMixinBase,
)
from openhands.app_server.integrations.forgejo.service.base import ForgejoMixinBase
from openhands.app_server.integrations.github.service.base import GitHubMixinBase
from openhands.app_server.integrations.gitlab.service.base import GitLabMixinBase
from openhands.app_server.integrations.provider import (
    ProviderHandler,
    ProviderToken,
    ProviderType,
)
from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.user.skills_router import check_marketplace
from openhands.app_server.utils.bounded_git import GitError, GitTimeoutError

_ROUTER = 'openhands.app_server.user.skills_router'

# Synthetic credentials only. The Data Center form names its git user so the
# service does not probe the server for one.
_TOKEN = 'synthetic-token-not-real'
_DC_TOKEN = 'svc-reader:synthetic-token-not-real'

_SERVICE_BASES = {
    ProviderType.GITHUB: GitHubMixinBase,
    ProviderType.GITLAB: GitLabMixinBase,
    ProviderType.BITBUCKET: BitBucketMixinBase,
    ProviderType.BITBUCKET_DATA_CENTER: BitbucketDCMixinBase,
    ProviderType.FORGEJO: ForgejoMixinBase,
    ProviderType.AZURE_DEVOPS: AzureDevOpsService,
}


def _github(private: bool) -> dict:
    return {
        'id': 1,
        'full_name': 'acme/skills',
        'private': private,
        'owner': {'type': 'Organization'},
        'default_branch': 'main',
    }


def _gitlab(visibility: str) -> dict:
    return {
        'id': 1,
        'path_with_namespace': 'acme/skills',
        'visibility': visibility,
        'namespace': {'kind': 'group'},
        'default_branch': 'main',
    }


def _bitbucket(private: bool) -> dict:
    return {
        'uuid': '{1}',
        'slug': 'skills',
        'workspace': {'slug': 'acme'},
        'is_private': private,
        'mainbranch': {'name': 'main'},
    }


def _bitbucket_dc(public: bool) -> dict:
    return {'id': 1, 'slug': 'skills', 'project': {'key': 'ACME'}, 'public': public}


def _forgejo(private: bool) -> dict:
    return {
        'id': 1,
        'full_name': 'acme/skills',
        'private': private,
        'owner': {'type': 'organization'},
        'default_branch': 'main',
    }


def _azure_devops() -> dict:
    # The repository API carries no visibility; the project's is elsewhere.
    return {'id': 'r1', 'name': 'skills', 'defaultBranch': 'refs/heads/main'}


@dataclass
class ProviderCase:
    """One supported marketplace source form for a provider."""

    id: str
    provider: ProviderType
    source: str
    # The host the user's token is for (None: the provider's cloud default).
    token_host: str | None
    # The host the provider API is called on, and git clones from.
    api_host: str
    clone_host: str
    private_reply: dict
    public_reply: dict | None
    # What each provider response establishes for marketplace access.
    private_visibility: str | None = 'private'
    public_visibility: str | None = 'public'


CASES = [
    ProviderCase(
        'github-cloud-url',
        ProviderType.GITHUB,
        'https://github.com/acme/skills',
        None,
        'api.github.com',
        'github.com',
        _github(True),
        _github(False),
    ),
    ProviderCase(
        'github-cloud-prefix',
        ProviderType.GITHUB,
        'github:acme/skills',
        None,
        'api.github.com',
        'github.com',
        _github(True),
        _github(False),
    ),
    ProviderCase(
        'github-cloud-ssh',
        ProviderType.GITHUB,
        'git@github.com:acme/skills.git',
        None,
        'api.github.com',
        'github.com',
        _github(True),
        _github(False),
    ),
    ProviderCase(
        'github-enterprise-server',
        ProviderType.GITHUB,
        'https://ghe.example.com/acme/skills.git',
        'ghe.example.com',
        'ghe.example.com',
        'ghe.example.com',
        _github(True),
        _github(False),
    ),
    ProviderCase(
        'gitlab-com',
        ProviderType.GITLAB,
        'https://gitlab.com/acme/skills',
        None,
        'gitlab.com',
        'gitlab.com',
        _gitlab('private'),
        _gitlab('public'),
    ),
    ProviderCase(
        'gitlab-internal',
        ProviderType.GITLAB,
        'https://gitlab.com/acme/skills',
        None,
        'gitlab.com',
        'gitlab.com',
        _gitlab('internal'),
        None,
    ),
    ProviderCase(
        'gitlab-self-managed',
        ProviderType.GITLAB,
        'https://gitlab.example.com/acme/skills.git',
        'gitlab.example.com',
        'gitlab.example.com',
        'gitlab.example.com',
        _gitlab('private'),
        _gitlab('public'),
    ),
    ProviderCase(
        'bitbucket-cloud',
        ProviderType.BITBUCKET,
        'https://bitbucket.org/acme/skills.git',
        None,
        'api.bitbucket.org',
        'bitbucket.org',
        _bitbucket(True),
        _bitbucket(False),
    ),
    ProviderCase(
        'bitbucket-data-center',
        ProviderType.BITBUCKET_DATA_CENTER,
        'https://bitbucket.example.com/scm/acme/skills.git',
        'bitbucket.example.com',
        'bitbucket.example.com',
        'bitbucket.example.com',
        _bitbucket_dc(False),
        _bitbucket_dc(True),
    ),
    ProviderCase(
        'forgejo-connected-host',
        ProviderType.FORGEJO,
        'https://forgejo.example.com/acme/skills.git',
        'forgejo.example.com',
        'forgejo.example.com',
        'forgejo.example.com',
        _forgejo(True),
        _forgejo(False),
        private_visibility=None,
        public_visibility=None,
    ),
    ProviderCase(
        'azure-devops',
        ProviderType.AZURE_DEVOPS,
        'https://dev.azure.com/acme/Platform/_git/skills',
        None,
        'dev.azure.com',
        'dev.azure.com',
        _azure_devops(),
        None,
        private_visibility=None,
    ),
]


def _token(case: ProviderCase) -> ProviderToken:
    secret = (
        _DC_TOKEN if case.provider == ProviderType.BITBUCKET_DATA_CENTER else _TOKEN
    )
    return ProviderToken(token=SecretStr(secret), host=case.token_host)


def _user_context(tokens: dict[ProviderType, ProviderToken]) -> MagicMock:
    """A user whose provider tokens are exactly ``tokens`` (synthetic)."""
    provider_tokens = MappingProxyType(tokens)
    user_context = MagicMock()
    user_context.get_provider_tokens = AsyncMock(return_value=provider_tokens)
    user_context.get_user_id = AsyncMock(return_value='user-1')
    user_context.get_latest_token = AsyncMock(return_value=None)

    async def handler():
        return ProviderHandler(
            provider_tokens=provider_tokens, external_auth_id='user-1'
        )

    user_context.get_provider_handler = AsyncMock(side_effect=handler)

    async def authenticated_url(repo, is_optional=False):
        return await (await handler()).get_authenticated_git_url(
            repo, is_optional=is_optional
        )

    user_context.get_authenticated_git_url = AsyncMock(side_effect=authenticated_url)
    return user_context


class FakeProvider:
    """Synthetic provider API: one reply for the repository, or an error."""

    def __init__(self, reply: dict | None, error: Exception | None = None):
        self.reply = reply
        self.error = error
        self.hosts: list[str] = []

    async def make_request(self, service: Any, url: str, *args, **kwargs):
        self.hosts.append(urlparse(url).hostname or '')
        if self.error is not None:
            raise self.error
        if url.endswith('/default-branch'):
            return {'displayId': 'main'}, {}
        return self.reply, {}


class FakeGit:
    """A bounded file fetch that writes one skill or fails like git."""

    def __init__(self, succeed: bool = True):
        self.succeed = succeed
        self.clone_hosts: list[str] = []

    async def fetch(self, *, clone_url: str, dest: Path, **kwargs):
        self.clone_hosts.append(urlparse(clone_url).hostname or '')
        if not self.succeed:
            raise GitError("fatal: repository 'x' not found")
        skill = dest / 'skills' / 'triage'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text(
            '---\nname: triage\ndescription: Synthetic skill\n---\nBody\n'
        )


async def _run_check(
    case: ProviderCase,
    provider: FakeProvider,
    git: FakeGit,
    tokens: dict[ProviderType, ProviderToken] | None = None,
):
    marketplace = MarketplaceRegistration(name='acme', source=case.source)
    user_context = _user_context(
        tokens if tokens is not None else {case.provider: _token(case)}
    )
    with (
        patch.object(
            _SERVICE_BASES[case.provider],
            '_make_request',
            new=lambda self, url, *a, **kw: provider.make_request(self, url, *a, **kw),
        ),
        patch(f'{_ROUTER}._fetch_marketplace_files', side_effect=git.fetch),
        patch(f'{_ROUTER}._load_global_skills', return_value=[]),
    ):
        return await check_marketplace(marketplace, user_context=user_context)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=lambda c: c.id)
async def test_private_source_is_reported_only_when_the_provider_says(case):
    provider, git = FakeProvider(case.private_reply), FakeGit()

    result = await _run_check(case, provider, git)

    assert result.status == 'ok'
    assert result.visibility == case.private_visibility
    # Routed to the provider and host the source names, never another one.
    assert set(provider.hosts) == {case.api_host}
    assert git.clone_hosts == [case.clone_host]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'case', [c for c in CASES if c.public_reply is not None], ids=lambda c: c.id
)
async def test_reported_public_source_uses_reliable_visibility(case):
    provider, git = FakeProvider(case.public_reply), FakeGit()

    result = await _run_check(case, provider, git)

    assert (result.status, result.visibility) == ('ok', case.public_visibility)


@pytest.mark.asyncio
async def test_forgejo_internal_repository_visibility_is_unknown():
    case = next(case for case in CASES if case.provider == ProviderType.FORGEJO)
    provider = FakeProvider({**_forgejo(False), 'internal': True})
    git = FakeGit()

    result = await _run_check(case, provider, git)

    assert (result.status, result.visibility) == ('ok', None)
    assert git.clone_hosts == [case.clone_host]


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=lambda c: c.id)
async def test_provider_api_failure_is_unknown_not_private(case):
    """Clone works but the provider API fails (rate limit, outage, 404)."""
    provider = FakeProvider(None, error=RuntimeError('503 synthetic'))
    git = FakeGit()

    result = await _run_check(case, provider, git)

    # A public cloud host falls back to an anonymous clone and passes; a host
    # only a connected provider serves needs that provider's API to build its
    # credentialed URL, so the existing check reports it not found. Either
    # way, nothing is claimed about visibility.
    assert (result.status, result.reason) in {('ok', None), ('error', 'not_found')}
    assert result.visibility is None


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=lambda c: c.id)
async def test_unreadable_source_is_not_found_with_no_visibility_claim(case):
    """git reports a private repo it can't read exactly like a missing one."""
    provider, git = FakeProvider(case.private_reply), FakeGit(succeed=False)

    result = await _run_check(case, provider, git)

    assert result.status == 'error'
    assert result.reason == 'not_found'
    assert result.visibility is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('source', 'provider_type', 'self_hosted'),
    [
        ('https://github.com/acme/skills', ProviderType.GITHUB, 'ghe.example.com'),
        ('https://gitlab.com/acme/skills', ProviderType.GITLAB, 'gitlab.example.com'),
        (
            'https://bitbucket.org/acme/skills',
            ProviderType.BITBUCKET,
            'bitbucket.example.com',
        ),
    ],
)
async def test_public_host_url_resolved_on_a_self_hosted_server_claims_nothing(
    source, provider_type, self_hosted
):
    """A token for a self-hosted server says nothing about a cloud repository.

    The existing clone routing resolves a public-host URL with the provider's
    only token, which here belongs to a self-hosted server, so the
    same-named repository there is what is fetched. That repository is not
    the one the URL names, so no visibility is reported for it.
    """
    case = next(c for c in CASES if c.provider == provider_type)
    provider = FakeProvider(case.private_reply)
    git = FakeGit()
    tokens = {provider_type: ProviderToken(token=SecretStr(_TOKEN), host=self_hosted)}

    result = await _run_check(
        ProviderCase('mismatch', provider_type, source, self_hosted, '', '', {}, None),
        provider,
        git,
        tokens=tokens,
    )

    assert (result.status, result.visibility) == ('ok', None)
    # Only the self-hosted server was asked, and it is what git fetched.
    assert provider.hosts and all(h.endswith(self_hosted) for h in provider.hosts)
    assert git.clone_hosts == [self_hosted]
    assert urlparse(source).hostname not in provider.hosts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'source',
    [
        'https://github.com/acme/skills',
        'https://gitlab.com/acme/skills',
        'https://bitbucket.org/acme/skills',
    ],
)
async def test_public_cloud_source_without_a_token_claims_nothing(source):
    """Personal or public use with no provider connected: clone, no claim."""
    git = FakeGit()
    marketplace = MarketplaceRegistration(name='acme', source=source)
    with (
        patch(f'{_ROUTER}._fetch_marketplace_files', side_effect=git.fetch),
        patch(f'{_ROUTER}._load_global_skills', return_value=[]),
    ):
        result = await check_marketplace(marketplace, user_context=_user_context({}))

    assert (result.status, result.visibility) == ('ok', None)
    assert git.clone_hosts == [urlparse(source).hostname]


@pytest.mark.asyncio
async def test_unconnected_self_hosted_host_is_not_checked():
    """A host no connected provider serves is refused before any clone."""
    git = FakeGit()
    marketplace = MarketplaceRegistration(
        name='acme', source='https://git.example.net/acme/skills.git'
    )
    with (
        patch(f'{_ROUTER}._fetch_marketplace_files', side_effect=git.fetch),
        patch(f'{_ROUTER}._load_global_skills', return_value=[]),
    ):
        result = await check_marketplace(marketplace, user_context=_user_context({}))

    assert (result.status, result.reason, result.visibility) == (
        'unchecked',
        'unknown_host',
        None,
    )
    assert git.clone_hosts == []


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=lambda c: c.id)
async def test_check_result_never_carries_the_token(case):
    provider, git = FakeProvider(case.private_reply), FakeGit()

    result = await _run_check(case, provider, git)

    dumped = result.model_dump_json()
    assert _TOKEN not in dumped
    assert 'svc-reader' not in dumped


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES, ids=lambda c: c.id)
async def test_provider_error_text_never_reaches_logs_or_the_result(case, caplog):
    """A provider client's error can echo the request: log only its class."""
    leaky = RuntimeError(
        f'401 for https://x-token-auth:{_TOKEN}@{case.api_host}/acme/skills '
        f'headers={{"Authorization": "Bearer {_TOKEN}"}}'
    )
    provider, git = FakeProvider(None, error=leaky), FakeGit()
    caplog.set_level('DEBUG', logger='openhands')

    result = await _run_check(case, provider, git)

    assert result.visibility is None
    # Every record: the clone path logs the provider and the exception class.
    logged = '\n'.join(r.getMessage() for r in caplog.records)
    assert (
        'Failed to get an authenticated marketplace URL '
        f'(provider={case.provider.value}, error=RuntimeError)'
    ) in logged
    for leaked in (_TOKEN, 'Authorization', 'Bearer', 'x-token-auth'):
        assert leaked not in logged
        assert leaked not in result.model_dump_json()


def _two_provider_check(source: str, github: FakeProvider, gitlab: FakeProvider):
    """Run the check for a user with both a GitHub and a GitLab.com token."""
    git = FakeGit()
    tokens = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr(_TOKEN)),
        ProviderType.GITLAB: ProviderToken(token=SecretStr(_TOKEN)),
    }
    marketplace = MarketplaceRegistration(name='acme', source=source)

    async def run():
        with (
            patch.object(
                GitHubMixinBase,
                '_make_request',
                new=lambda self, url, *a, **kw: github.make_request(
                    self, url, *a, **kw
                ),
            ),
            patch.object(
                GitLabMixinBase,
                '_make_request',
                new=lambda self, url, *a, **kw: gitlab.make_request(
                    self, url, *a, **kw
                ),
            ),
            patch(f'{_ROUTER}._fetch_marketplace_files', side_effect=git.fetch),
            patch(f'{_ROUTER}._load_global_skills', return_value=[]),
        ):
            return await check_marketplace(
                marketplace, user_context=_user_context(tokens)
            )

    return run(), git


@pytest.mark.asyncio
async def test_same_named_repository_on_another_provider_is_not_reported():
    """GitHub can't resolve the repo; GitLab has a private one with its name.

    The URL names github.com, so the check clones the public GitHub source
    anonymously and must not borrow GitLab's answer about its namesake.
    """
    github = FakeProvider(None, error=RuntimeError('503 synthetic'))
    gitlab = FakeProvider(_gitlab('private'))
    run, git = _two_provider_check('https://github.com/acme/skills', github, gitlab)

    result = await run

    assert (result.status, result.visibility) == ('ok', None)
    assert git.clone_hosts == ['github.com']
    assert gitlab.hosts == []


@pytest.mark.asyncio
async def test_bare_source_reports_the_provider_that_was_cloned():
    """A bare owner/repo goes to the first provider that has it, and only
    that provider's answer is reported, even when another has a namesake."""
    github = FakeProvider(_github(False))
    gitlab = FakeProvider(_gitlab('private'))
    run, git = _two_provider_check('acme/skills', github, gitlab)

    result = await run

    assert (result.status, result.visibility) == ('ok', 'public')
    assert git.clone_hosts == ['github.com']


@pytest.mark.asyncio
async def test_bare_source_falls_through_to_the_provider_that_has_it():
    github = FakeProvider(None, error=RuntimeError('404 synthetic'))
    gitlab = FakeProvider(_gitlab('private'))
    run, git = _two_provider_check('acme/skills', github, gitlab)

    result = await run

    assert (result.status, result.visibility) == ('ok', 'private')
    assert git.clone_hosts == ['gitlab.com']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'source', ['github:acme/skills', 'https://github.com/acme/skills']
)
async def test_named_source_that_falls_back_to_a_public_clone_claims_nothing(
    source,
):
    """The provider lookup fails, so the source is cloned anonymously from
    the public host: that clone says nothing about who else can read it."""
    case = next(c for c in CASES if c.id == 'github-cloud-url')
    provider = FakeProvider(None, error=RuntimeError('503 synthetic'))
    git = FakeGit()

    result = await _run_check(
        ProviderCase('fallback', case.provider, source, None, '', '', {}, None),
        provider,
        git,
    )

    assert (result.status, result.visibility) == ('ok', None)
    assert set(provider.hosts) == {'api.github.com'}
    assert git.clone_hosts == ['github.com']


@pytest.mark.asyncio
async def test_network_failure_during_clone_reports_unchecked_without_visibility():
    """git times out after the provider confirmed the repo: unchecked, no claim."""
    case = next(c for c in CASES if c.id == 'github-cloud-url')
    provider = FakeProvider(case.private_reply)

    async def timeout(**kwargs):
        raise GitTimeoutError('git timed out')

    marketplace = MarketplaceRegistration(name='acme', source=case.source)
    with (
        patch.object(
            GitHubMixinBase,
            '_make_request',
            new=lambda self, url, *a, **kw: provider.make_request(self, url, *a, **kw),
        ),
        patch(f'{_ROUTER}._fetch_marketplace_files', side_effect=timeout),
        patch(f'{_ROUTER}._load_global_skills', return_value=[]),
    ):
        result = await check_marketplace(
            marketplace,
            user_context=_user_context({case.provider: _token(case)}),
        )

    assert (result.status, result.reason, result.visibility) == (
        'unchecked',
        'failed',
        None,
    )
