import json
import os
import subprocess
from pathlib import Path
from types import MappingProxyType
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.app import app
from openhands.app_server.file_store.memory import InMemoryFileStore
from openhands.app_server.integrations.provider import (
    ProviderHandler,
    ProviderToken,
    ProviderType,
)
from openhands.app_server.integrations.service_types import Repository, UserGitInfo
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.secrets.secrets_store import SecretsStore
from openhands.app_server.settings.file_settings_store import FileSettingsStore
from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.settings.settings_store import SettingsStore
from openhands.app_server.user.skills_router import (
    MarketplacePluginPreview,
    MarketplaceSkillsPreviewResponse,
    _bearer_auth_git_env,
    _clone_marketplace_repo,
    check_marketplace,
    get_marketplace_skills,
)
from openhands.app_server.user_auth.user_auth import UserAuth
from openhands.sdk.context import AgentContext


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
    ) -> dict[ProviderType, ProviderToken] | None:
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
    with (
        patch.dict(os.environ, {'SESSION_API_KEY': ''}, clear=False),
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


def _write_skill_file(
    dir_path: Path,
    name: str,
    skill_type: str = 'knowledge',
    triggers: list[str] | None = None,
    description: str | None = None,
) -> None:
    """Write a mock skill markdown file with frontmatter."""
    dir_path.mkdir(parents=True, exist_ok=True)
    lines = [
        '---',
        f'name: {name}',
        f'type: {skill_type}',
    ]
    if description:
        lines.append(f'description: {description}')
    if triggers:
        lines.append('triggers:')
        for t in triggers:
            lines.append(f'- {t}')
    lines.append('---')
    lines.append(f'{name} content')
    (dir_path / f'{name}.md').write_text('\n'.join(lines))


_ROUTER = 'openhands.app_server.user.skills_router'


@pytest.fixture(autouse=True)
def extensions_dir(tmp_path, monkeypatch) -> Path:
    """A local copy of OpenHands/extensions, read instead of cloning it.

    ``EXTENSIONS_PATH`` is the SDK's own switch for this, so tests run the real
    public-skills loader without network access.
    """
    path = tmp_path / 'extensions'
    path.mkdir()
    monkeypatch.setenv('EXTENSIONS_PATH', str(path))
    return path


def _write_public_skill(
    extensions_dir: Path,
    name: str,
    description: str | None = None,
    triggers: list[str] | None = None,
    inputs: bool = False,
    listed: bool = True,
) -> None:
    """Write skills/<name>/SKILL.md and list it in marketplaces/default.json."""
    skill_dir = extensions_dir / 'skills' / name
    skill_dir.mkdir(parents=True)
    lines = ['---', f'name: {name}']
    if description:
        lines.append(f'description: {description}')
    if triggers:
        lines.append('triggers:')
        lines.extend(f'- {t}' for t in triggers)
    if inputs:
        lines += ['inputs:', '- name: TARGET', '  description: what to work on']
    lines += ['---', f'{name} content']
    (skill_dir / 'SKILL.md').write_text('\n'.join(lines))

    manifest_file = extensions_dir / 'marketplaces' / 'default.json'
    manifest_file.parent.mkdir(exist_ok=True)
    manifest = (
        json.loads(manifest_file.read_text())
        if manifest_file.exists()
        else {'name': 'default', 'owner': {'name': 'OpenHands'}, 'plugins': []}
    )
    if listed:
        manifest['plugins'].append({'name': name, 'source': f'./skills/{name}'})
    manifest_file.write_text(json.dumps(manifest))


def _search(test_client, user_dir: Path, **params) -> dict:
    with patch(f'{_ROUTER}.USER_SKILLS_DIR', user_dir):
        response = test_client.get('/api/v1/skills/search', params=params)
    assert response.status_code == 200
    return response.json()


def test_skills_search_lists_public_skills_from_extensions(
    test_client, tmp_path, extensions_dir
):
    _write_public_skill(
        extensions_dir, 'github', description='Work with GitHub.', triggers=['github']
    )
    _write_public_skill(extensions_dir, 'fix-test', triggers=['/fix'], inputs=True)
    _write_public_skill(extensions_dir, 'always-on')
    _write_public_skill(extensions_dir, 'not-in-marketplace', listed=False)

    data = _search(test_client, tmp_path / 'no-user-skills')

    items = {s['name']: s for s in data['items']}
    assert items == {
        'always-on': {
            'name': 'always-on',
            'type': 'knowledge',
            'source': 'global',
            'triggers': None,
            'description': None,
        },
        'fix-test': {
            'name': 'fix-test',
            'type': 'task',
            'source': 'global',
            'triggers': ['/fix', '/fix-test'],
            'description': None,
        },
        'github': {
            'name': 'github',
            'type': 'knowledge',
            'source': 'global',
            'triggers': ['github'],
            'description': 'Work with GitHub.',
        },
    }
    assert data['next_page_id'] is None


def test_skills_search_matches_the_skills_a_conversation_loads(
    test_client, tmp_path, extensions_dir
):
    """The listed names are the ones the agent loads, so disabling one works."""
    _write_public_skill(extensions_dir, 'github', description='Work with GitHub.')
    _write_public_skill(extensions_dir, 'ssh', description='Use SSH.', triggers=['ssh'])
    _write_public_skill(extensions_dir, 'unlisted', listed=False)

    data = _search(test_client, tmp_path / 'no-user-skills')
    conversation = AgentContext(load_public_skills=True)

    assert [(s['name'], s['description']) for s in data['items']] == sorted(
        (s.name, s.description) for s in conversation.skills
    )
    disabled = AgentContext(load_public_skills=True, disabled_skills=['ssh'])
    assert [s.name for s in disabled.skills] == ['github']


def test_skills_search_without_extensions_still_lists_user_skills(
    test_client, tmp_path, monkeypatch
):
    monkeypatch.setenv('EXTENSIONS_PATH', str(tmp_path / 'missing'))
    user_dir = tmp_path / 'user'
    _write_skill_file(user_dir, 'mine', skill_type='repo')

    data = _search(test_client, user_dir)

    assert [(s['name'], s['source']) for s in data['items']] == [('mine', 'user')]


def test_skills_search_survives_a_public_skills_loader_error(test_client, tmp_path):
    # Mocked: load_public_skills catches its own errors, so a raise can only be
    # produced by replacing it.
    user_dir = tmp_path / 'user'
    _write_skill_file(user_dir, 'mine', skill_type='repo')

    with patch(f'{_ROUTER}.load_public_skills', side_effect=RuntimeError('boom')):
        data = _search(test_client, user_dir)

    assert [s['name'] for s in data['items']] == ['mine']


def test_skills_search_sorted_by_source_then_name(
    test_client, tmp_path, extensions_dir
):
    _write_public_skill(extensions_dir, 'z-global')
    _write_public_skill(extensions_dir, 'a-global')
    user_dir = tmp_path / 'user'
    _write_skill_file(user_dir, 'b_user', skill_type='repo')

    data = _search(test_client, user_dir)

    assert [(s['name'], s['source']) for s in data['items']] == [
        ('a-global', 'global'),
        ('z-global', 'global'),
        ('b_user', 'user'),
    ]


def test_skills_search_pagination(test_client, tmp_path, extensions_dir):
    for name in ('skill-a', 'skill-b', 'skill-c'):
        _write_public_skill(extensions_dir, name)
    user_dir = tmp_path / 'no-user-skills'

    first = _search(test_client, user_dir, limit=2)
    second = _search(test_client, user_dir, limit=2, page_id=first['next_page_id'])

    assert [s['name'] for s in first['items']] == ['skill-a', 'skill-b']
    assert first['next_page_id'] == 'skill-b'
    assert [s['name'] for s in second['items']] == ['skill-c']
    assert second['next_page_id'] is None


# Tests for marketplace-skills endpoint git clone failures


def _clone_url(mock_run: MagicMock) -> str:
    """Return the URL passed to the first ``git clone`` call."""
    argv = mock_run.call_args_list[0][0][0]
    return argv[argv.index('--') + 1]


class TestMarketplaceSkillsCloneFailures:
    """Tests for git clone failure scenarios in marketplace-skills endpoint."""

    @pytest.mark.asyncio
    async def test_clone_invalid_repo_path(self):
        """Test that invalid repository path returns appropriate error."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')

        marketplace = MarketplaceRegistration(
            name='test-marketplace',
            source='github:owner/valid-repo',
        )

        # Mock _parse_marketplace_source to return invalid path (empty = parse failure)
        with patch(
            'openhands.app_server.user.skills_router._parse_marketplace_source',
            return_value=('github', ''),
        ):
            result = await _clone_marketplace_repo(marketplace, mock_user_context)

        assert result[0] is None
        assert 'Invalid repository path' in result[1]

    @pytest.mark.asyncio
    async def test_clone_network_timeout(self):
        """Test that network timeout returns appropriate error."""

        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')

        marketplace = MarketplaceRegistration(
            name='test-marketplace',
            source='github:owner/nonexistent-repo-12345',
        )

        # Mock subprocess.run to raise TimeoutExpired
        with patch(
            'openhands.app_server.user.skills_router.subprocess.run'
        ) as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(
                cmd='git clone', timeout=120
            )
            result = await _clone_marketplace_repo(marketplace, mock_user_context)

        assert result[0] is None
        assert 'timed out' in result[1]

    @pytest.mark.asyncio
    async def test_clone_git_failure_returns_error(self):
        """Test that git clone failure returns error message."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')

        marketplace = MarketplaceRegistration(
            name='test-marketplace',
            source='github:owner/nonexistent-repo-xyz',
        )

        # Mock subprocess.run to return error
        mock_result = MagicMock()
        mock_result.returncode = 128
        mock_result.stderr = 'Repository not found'

        with patch(
            'openhands.app_server.user.skills_router.subprocess.run'
        ) as mock_run:
            mock_run.return_value = mock_result
            result = await _clone_marketplace_repo(marketplace, mock_user_context)

        assert result[0] is None
        assert 'Git clone failed' in result[1]
        assert 'not found' in result[1].lower()

    @pytest.mark.asyncio
    async def test_clone_with_ref_checkout_failure(self):
        """Test that checkout ref failure returns appropriate error."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')

        marketplace = MarketplaceRegistration(
            name='test-marketplace',
            source='github:owner/valid-repo',
            ref='0123456789abcdef0123456789abcdef01234567',
        )

        # Mock subprocess.run for clone success, checkout failure
        mock_clone_result = MagicMock()
        mock_clone_result.returncode = 0

        mock_checkout_result = MagicMock()
        mock_checkout_result.returncode = 128
        mock_checkout_result.stderr = ' reference is not a tree'

        def run_side_effect(cmd, *args, **kwargs):
            if 'checkout' in cmd:
                return mock_checkout_result
            return mock_clone_result

        with patch(
            'openhands.app_server.user.skills_router.subprocess.run'
        ) as mock_run:
            with patch('openhands.app_server.user.skills_router._cleanup_clone_dir'):
                with patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')):
                    mock_run.side_effect = run_side_effect
                    result = await _clone_marketplace_repo(
                        marketplace, mock_user_context
                    )

        assert result[0] is None
        assert 'Git checkout failed' in result[1]

    @pytest.mark.asyncio
    async def test_clone_repo_path_not_found(self):
        """Test that non-existent repo_path returns appropriate error."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')

        marketplace = MarketplaceRegistration(
            name='test-marketplace',
            source='github:owner/valid-repo',
            repo_path='nonexistent/skills/dir',
        )

        mock_clone_result = MagicMock()
        mock_clone_result.returncode = 0

        def run_side_effect(cmd, *args, **kwargs):
            return mock_clone_result

        with patch(
            'openhands.app_server.user.skills_router.subprocess.run'
        ) as mock_run:
            with patch(
                'openhands.app_server.user.skills_router.Path.exists'
            ) as mock_exists:
                with patch(
                    'openhands.app_server.user.skills_router._cleanup_clone_dir'
                ):
                    with patch(
                        'tempfile.mkdtemp', return_value=Path('/tmp/test_clone')
                    ):
                        mock_run.side_effect = run_side_effect
                        # First call is clone, exists() returns False for repo_path
                        mock_exists.return_value = False
                        result = await _clone_marketplace_repo(
                            marketplace, mock_user_context
                        )

        assert result[0] is None
        assert 'Repo path not found' in result[1]

    @pytest.mark.asyncio
    async def test_clone_bbdc_personal_url_uses_pinned_authenticated_url(self):
        """A BBDC personal-repo URL clones via the host-matched, pinned token URL."""
        handler = AsyncMock()
        dc_url = 'https://user:pat@bitbucket.dc.example.com/scm/~jane/marketplace.git'
        handler.get_authenticated_git_url.return_value = dc_url

        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.BITBUCKET_DATA_CENTER: ProviderToken(
                    host='bitbucket.dc.example.com'
                )
            }
        )
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')
        mock_user_context.get_provider_handler = AsyncMock(return_value=handler)

        marketplace = MarketplaceRegistration(
            name='personal',
            source='https://bitbucket.dc.example.com/scm/~jane/marketplace.git',
        )

        mock_clone = MagicMock(returncode=0)
        with patch(
            'openhands.app_server.user.skills_router.subprocess.run',
            return_value=mock_clone,
        ) as mock_run:
            with patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')):
                await _clone_marketplace_repo(marketplace, mock_user_context)

        handler.get_authenticated_git_url.assert_awaited_once_with(
            '~jane/marketplace',
            specified_provider=ProviderType.BITBUCKET_DATA_CENTER,
        )
        assert _clone_url(mock_run) == dc_url

    @pytest.mark.asyncio
    async def test_clone_azure_devops_encoded_url_encodes_project_once(self):
        """An Azure URL with an encoded project name clones the same repository."""
        service = AsyncMock()
        service.get_repository_details_from_repo_name.return_value = Repository(
            id='1',
            full_name='acme/Web Apps/skills',
            git_provider=ProviderType.AZURE_DEVOPS,
            is_public=False,
        )
        handler = ProviderHandler(
            provider_tokens=MappingProxyType(
                {ProviderType.AZURE_DEVOPS: ProviderToken(token=SecretStr('pat'))}
            )
        )

        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value=handler.provider_tokens
        )
        mock_user_context.get_provider_handler = AsyncMock(return_value=handler)
        mock_user_context.get_latest_token = AsyncMock(return_value='pat')

        marketplace = MarketplaceRegistration(
            name='azure',
            source='https://acme@dev.azure.com/acme/Web%20Apps/_git/skills',
        )

        mock_clone = MagicMock(returncode=0)
        with (
            patch.object(handler, 'get_service', return_value=service),
            patch(
                'openhands.app_server.user.skills_router.subprocess.run',
                return_value=mock_clone,
            ) as mock_run,
            patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')),
        ):
            await _clone_marketplace_repo(marketplace, mock_user_context)

        service.get_repository_details_from_repo_name.assert_awaited_once_with(
            'acme/Web Apps/skills'
        )
        assert _clone_url(mock_run) == (
            'https://acme:pat@dev.azure.com/acme/Web%20Apps/_git/skills'
        )
        # PATs are already in the URL; no extra header is configured.
        assert mock_run.call_args.kwargs['env'] is None

    @pytest.mark.asyncio
    async def test_clone_azure_devops_entra_token_sent_as_header_not_url(self):
        """An Entra token reaches git as a Bearer header, never in argv or URL."""
        token = 'header.payload.signature'
        service = AsyncMock()
        service.get_repository_details_from_repo_name.return_value = Repository(
            id='1',
            full_name='acme/Web Apps/skills',
            git_provider=ProviderType.AZURE_DEVOPS,
            is_public=False,
        )
        handler = ProviderHandler(
            provider_tokens=MappingProxyType(
                {ProviderType.AZURE_DEVOPS: ProviderToken(token=SecretStr(token))}
            )
        )

        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value=handler.provider_tokens
        )
        mock_user_context.get_provider_handler = AsyncMock(return_value=handler)
        mock_user_context.get_latest_token = AsyncMock(return_value=token)

        marketplace = MarketplaceRegistration(
            name='azure',
            source='https://acme@dev.azure.com/acme/Web%20Apps/_git/skills',
        )

        mock_clone = MagicMock(returncode=0)
        with (
            patch.object(handler, 'get_service', return_value=service),
            patch(
                'openhands.app_server.user.skills_router.subprocess.run',
                return_value=mock_clone,
            ) as mock_run,
            patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')),
            patch.dict(os.environ, {'GIT_CONFIG_COUNT': '0'}),
        ):
            await _clone_marketplace_repo(marketplace, mock_user_context)

        clone_argv = mock_run.call_args[0][0]
        assert _clone_url(mock_run) == (
            'https://dev.azure.com/acme/Web%20Apps/_git/skills'
        )
        assert not any(token in arg for arg in clone_argv)
        env = mock_run.call_args.kwargs['env']
        assert env['GIT_CONFIG_COUNT'] == '1'
        assert env['GIT_CONFIG_KEY_0'] == 'http.https://dev.azure.com/.extraheader'
        assert env['GIT_CONFIG_VALUE_0'] == f'Authorization: Bearer {token}'

    def test_bearer_auth_git_env_scopes_header_to_clone_origin(self):
        """The header is scoped to the clone URL's origin, including its port."""
        with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '0'}):
            env = _bearer_auth_git_env('http://127.0.0.1:8080/o/p/_git/r', 'tok')

        assert env is not None
        assert env['GIT_CONFIG_KEY_0'] == 'http.http://127.0.0.1:8080/.extraheader'
        assert _bearer_auth_git_env('https://dev.azure.com/o/p/_git/r', None) is None

    def test_bearer_auth_git_env_appends_to_inherited_git_config(self):
        """Inherited GIT_CONFIG_* entries are kept; the header is appended."""
        inherited = {
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'http.sslCAInfo',
            'GIT_CONFIG_VALUE_0': '/etc/ca.pem',
        }
        with patch.dict(os.environ, inherited):
            env = _bearer_auth_git_env('https://dev.azure.com/o/p/_git/r', 'tok')

        assert env is not None
        assert env['GIT_CONFIG_COUNT'] == '2'
        assert env['GIT_CONFIG_KEY_0'] == 'http.sslCAInfo'
        assert env['GIT_CONFIG_KEY_1'] == 'http.https://dev.azure.com/.extraheader'
        assert env['GIT_CONFIG_VALUE_1'] == 'Authorization: Bearer tok'

    @pytest.mark.asyncio
    async def test_clone_refuses_unmatched_custom_host_url(self):
        """A full-URL source on a host matching no provider is refused (no SSRF)."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.BITBUCKET_DATA_CENTER: ProviderToken(
                    host='bitbucket.dc.example.com'
                )
            }
        )
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')
        mock_user_context.get_provider_handler = AsyncMock()

        marketplace = MarketplaceRegistration(
            name='evil',
            source='https://attacker.example.com/scm/proj/repo.git',
        )

        with patch(
            'openhands.app_server.user.skills_router.subprocess.run'
        ) as mock_run:
            result = await _clone_marketplace_repo(marketplace, mock_user_context)

        assert result[0] is None
        assert 'Unsupported marketplace host' in result[1]
        mock_run.assert_not_called()

    @pytest.mark.asyncio
    async def test_clone_public_github_url_works_with_non_github_provider(self):
        """A public github.com URL is a public clone even for a Bitbucket-only user."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.BITBUCKET_DATA_CENTER: ProviderToken(
                    host='bitbucket.dc.example.com'
                )
            }
        )
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')
        mock_user_context.get_provider_handler = AsyncMock()

        marketplace = MarketplaceRegistration(
            name='public-gh',
            source='https://github.com/OpenHands/skills.git',
        )

        mock_clone = MagicMock(returncode=0)
        with patch(
            'openhands.app_server.user.skills_router.subprocess.run',
            return_value=mock_clone,
        ) as mock_run:
            with patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')):
                await _clone_marketplace_repo(marketplace, mock_user_context)

        # Not refused; cloned from the public github.com domain (no credentials).
        assert _clone_url(mock_run) == 'https://github.com/OpenHands/skills.git'
        mock_user_context.get_provider_handler.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'source', ['github:dotnet/skills', 'https://github.com/dotnet/skills.git']
    )
    async def test_github_source_skips_azure_devops_token(self, source):
        """An Azure-only user clones public GitHub without an Azure lookup."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.AZURE_DEVOPS: ProviderToken(token=SecretStr('pat'))
            }
        )
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')
        mock_user_context.get_provider_handler = AsyncMock()
        marketplace = MarketplaceRegistration(name='dotnet', source=source)

        with (
            patch.object(ProviderHandler, 'get_authenticated_git_url') as mock_resolve,
            patch(
                'openhands.app_server.user.skills_router.subprocess.run',
                return_value=MagicMock(returncode=0),
            ) as mock_run,
            patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')),
        ):
            result = await _clone_marketplace_repo(marketplace, mock_user_context)

        assert result == (Path('/tmp/test_clone'), '')
        mock_resolve.assert_not_called()
        mock_user_context.get_provider_handler.assert_not_awaited()
        assert _clone_url(mock_run) == 'https://github.com/dotnet/skills.git'
        assert mock_run.call_args_list[0].kwargs['env'] is None

    @pytest.mark.asyncio
    async def test_github_source_resolves_only_against_github(self):
        """With a GitHub token, a github: source is resolved pinned to GitHub."""
        github_url = 'https://x-access-token:gh@github.com/acme/private-skills.git'
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(
            return_value={
                ProviderType.AZURE_DEVOPS: ProviderToken(token=SecretStr('pat')),
                ProviderType.GITHUB: ProviderToken(token=SecretStr('gh')),
            }
        )
        mock_user_context.get_user_id = AsyncMock(return_value='test-user')
        marketplace = MarketplaceRegistration(
            name='private', source='github:acme/private-skills'
        )

        with (
            patch.object(
                ProviderHandler, 'get_authenticated_git_url', return_value=github_url
            ) as mock_resolve,
            patch(
                'openhands.app_server.user.skills_router.subprocess.run',
                return_value=MagicMock(returncode=0),
            ) as mock_run,
            patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')),
        ):
            await _clone_marketplace_repo(marketplace, mock_user_context)

        mock_resolve.assert_awaited_once_with(
            'acme/private-skills', specified_provider=ProviderType.GITHUB
        )
        assert _clone_url(mock_run) == github_url

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'ref, clone_flags, checkout',
        [
            (None, ['--depth', '1'], False),
            ('v1.2', ['--depth', '1', '--branch', 'v1.2'], False),
            ('0123456789abcdef0123456789abcdef01234567', [], True),
        ],
    )
    async def test_clone_is_shallow_unless_ref_is_commit_sha(
        self, ref, clone_flags, checkout
    ):
        """Branches and tags clone shallow; only a commit SHA needs history."""
        mock_user_context = MagicMock()
        mock_user_context.get_provider_tokens = AsyncMock(return_value=None)
        marketplace = MarketplaceRegistration(
            name='dotnet', source='github:dotnet/skills', ref=ref
        )

        with (
            patch(
                'openhands.app_server.user.skills_router.subprocess.run',
                return_value=MagicMock(returncode=0),
            ) as mock_run,
            patch('tempfile.mkdtemp', return_value=Path('/tmp/test_clone')),
        ):
            await _clone_marketplace_repo(marketplace, mock_user_context)

        clone_argv = mock_run.call_args_list[0][0][0]
        assert clone_argv == [
            'git',
            'clone',
            *clone_flags,
            '--',
            'https://github.com/dotnet/skills.git',
            '/tmp/test_clone',
        ]
        checkout_calls = [c for c in mock_run.call_args_list if 'checkout' in c[0][0]]
        assert len(checkout_calls) == (1 if checkout else 0)


# Tests for marketplace-skills endpoint built-in skill name conflicts


def _write_skill_dir(skill_dir: Path, name: str, description: str = '') -> None:
    """Write a skill directory whose SKILL.md declares the given name."""
    skill_dir.mkdir(parents=True)
    frontmatter = f'name: {name}\n'
    if description:
        frontmatter += f'description: {description}\n'
    (skill_dir / 'SKILL.md').write_text(f'---\n{frontmatter}---\n{name} content')


def _write_marketplace_manifest(repo_dir: Path, layout: str, source: str) -> None:
    """Write a marketplace manifest listing one entry as a plugin or a skill."""
    entry = {'name': 'custom', 'source': source}
    manifest = {
        'name': 'acme',
        'owner': {'name': 'Acme'},
        'plugins': [entry] if layout == 'plugin' else [],
        'skills': [entry] if layout == 'skill' else [],
    }
    manifest_dir = repo_dir / '.plugin'
    manifest_dir.mkdir(parents=True)
    (manifest_dir / 'marketplace.json').write_text(json.dumps(manifest))


async def _preview_marketplace(repo_dir: Path):
    """Preview a marketplace whose clone is repo_dir against built-in skills."""
    marketplace = MarketplaceRegistration(name='acme', source='github:acme/skills')
    with patch(
        f'{_ROUTER}._clone_marketplace_repo',
        AsyncMock(return_value=(repo_dir, '')),
    ):
        return await get_marketplace_skills([marketplace], user_context=MagicMock())


class TestMarketplaceSkillsNameConflicts:
    """Tests for built-in skill name conflicts in marketplace-skills endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('layout', ['plugin', 'skill', 'no-manifest'])
    async def test_reports_skill_sharing_builtin_name(
        self, tmp_path, extensions_dir, layout
    ):
        """A marketplace skill named like a built-in skill is reported."""
        # Arrange
        _write_public_skill(extensions_dir, 'github')
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'custom', 'github')
        if layout != 'no-manifest':
            _write_marketplace_manifest(repo_dir, layout, './skills/custom')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert [conflict.model_dump() for conflict in result.conflicts] == [
            {
                'name': 'github',
                'marketplace': 'acme',
                'source': 'github:acme/skills',
                'conflicts_with': 'global',
            }
        ]
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_reports_no_conflict_for_unique_skill_name(
        self, tmp_path, extensions_dir
    ):
        """A marketplace skill with a unique name is not reported."""
        # Arrange
        _write_public_skill(extensions_dir, 'github')
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'custom', 'acme-github')
        _write_marketplace_manifest(repo_dir, 'plugin', './skills/custom')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert result.conflicts == []

    @pytest.mark.asyncio
    async def test_ignores_manifest_entry_outside_marketplace_repo(
        self, tmp_path, extensions_dir
    ):
        """A manifest entry pointing outside the cloned repo is not inspected."""
        # Arrange
        _write_public_skill(extensions_dir, 'github')
        _write_skill_dir(tmp_path / 'outside', 'github')
        repo_dir = tmp_path / 'repo'
        _write_marketplace_manifest(repo_dir, 'plugin', '../outside')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert result.conflicts == []


# Tests for marketplace-skills preview of repositories without a manifest


class TestMarketplaceSkillsPlainRepository:
    """The preview lists the skills a conversation loads from a plain repo."""

    @pytest.mark.asyncio
    async def test_lists_skill_folders_in_skills_dirs(self, tmp_path):
        """Skill folders in skills/ and .skills/ are listed; loose markdown is not."""
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'greet', 'greet')
        _write_skill_dir(repo_dir / '.skills' / 'commit', 'commit')
        _write_skill_file(repo_dir / 'skills', 'notes')
        _write_skill_dir(repo_dir / 'stray', 'stray')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert [skill.name for skill in result.skills] == ['greet', 'commit']
        assert result.marketplace_skills == {'acme': ['greet', 'commit']}
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_lists_skill_folders_when_path_is_the_skills_folder(self, tmp_path):
        """A repository path pointing at the skills folder lists its skills."""
        # Arrange: the clone path is already the repository path (skills/).
        skills_dir = tmp_path / 'repo' / 'skills'
        _write_skill_dir(skills_dir / 'greet', 'greet')

        # Act
        result = await _preview_marketplace(skills_dir)

        # Assert
        assert [skill.name for skill in result.skills] == ['greet']
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_skips_skills_conversations_cannot_load(self, tmp_path):
        """A skill the SDK can't load is not listed, as conversations skip it."""
        # Arrange
        skills_dir = tmp_path / 'repo' / 'skills'
        _write_skill_dir(skills_dir / 'greet', 'greet')
        bad_frontmatter = skills_dir / 'deploy'
        bad_frontmatter.mkdir()
        (bad_frontmatter / 'SKILL.md').write_text(
            '---\nname: deploy\ndescription: Use when: deploying\n---\nDeploy.'
        )
        _write_skill_dir(skills_dir / 'tools', 'tools')
        (skills_dir / 'tools' / '.mcp.json').write_text('{not json')

        # Act
        result = await _preview_marketplace(tmp_path / 'repo')

        # Assert
        assert [skill.name for skill in result.skills] == ['greet']
        assert result.errors == []

    @pytest.mark.asyncio
    async def test_reports_repository_without_manifest_or_skills(self, tmp_path):
        """A repository a conversation would load nothing from is an error."""
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_file(repo_dir, 'readme-like')
        _write_skill_file(repo_dir / 'docs', 'guide')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert result.skills == []
        assert result.errors == [
            'acme: no marketplace manifest or skill folders found (expected '
            '.plugin/marketplace.json or skills/<name>/SKILL.md)'
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'plugin_manifest, layout',
        [
            (None, 'skills'),
            ('.claude-plugin/plugin.json', 'plugin'),
            ('.plugin/plugin.json', 'plugin'),
        ],
    )
    async def test_reports_how_a_repository_without_manifest_is_read(
        self, tmp_path, plugin_manifest, layout
    ):
        """A plugin without a marketplace manifest is told apart from a skills
        folder, since conversations load only its skills."""
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'greet', 'greet')
        if plugin_manifest:
            manifest = repo_dir / plugin_manifest
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({'name': 'acme'}))

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert [skill.name for skill in result.skills] == ['greet']
        assert result.marketplace_layouts == {'acme': layout}

    @pytest.mark.asyncio
    async def test_repository_with_manifest_is_read_as_marketplace(self, tmp_path):
        """A marketplace manifest wins over the plugin and skill folders."""
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'custom', 'custom')
        _write_marketplace_manifest(repo_dir, 'skill', './skills/custom')
        (repo_dir / '.plugin' / 'plugin.json').write_text(json.dumps({'name': 'x'}))

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert result.marketplace_layouts == {'acme': 'marketplace'}

    @pytest.mark.asyncio
    async def test_invalid_manifest_is_not_read_as_plain_repository(self, tmp_path):
        """A broken manifest is reported, not replaced by the skills folder."""
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'greet', 'greet')
        (repo_dir / '.plugin').mkdir()
        (repo_dir / '.plugin' / 'marketplace.json').write_text('{not json')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert result.skills == []
        assert result.errors == ['acme: invalid marketplace manifest']


# Tests for the marketplace-check endpoint (checked before saving)


class TestSkillDescriptions:
    """Skill descriptions are returned so the settings page can show them."""

    def test_search_returns_user_skill_frontmatter_description(
        self, test_client, tmp_path
    ):
        # Arrange
        user_dir = tmp_path / 'user'
        _write_skill_file(user_dir, 'described', description='Does a thing')
        _write_skill_file(user_dir, 'undescribed')

        # Act
        data = _search(test_client, user_dir)

        # Assert
        descriptions = {s['name']: s['description'] for s in data['items']}
        assert descriptions == {'described': 'Does a thing', 'undescribed': None}

    def test_search_keeps_user_skill_with_non_string_description(
        self, test_client, tmp_path
    ):
        # Arrange: YAML parses an unquoted number as an int, not a string.
        user_dir = tmp_path / 'user'
        _write_skill_file(user_dir, 'numeric', description='42')

        # Act
        data = _search(test_client, user_dir)

        # Assert
        assert [(s['name'], s['description']) for s in data['items']] == [
            ('numeric', '42')
        ]

    @pytest.mark.asyncio
    async def test_plain_repository_skill_description(self, tmp_path):
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'greet', 'greet', 'Greets people')
        _write_skill_dir(repo_dir / 'skills' / 'wave', 'wave')

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert [(s.name, s.description) for s in result.skills] == [
            ('greet', 'Greets people'),
            ('wave', None),
        ]

    @pytest.mark.asyncio
    async def test_manifest_skill_and_plugin_descriptions(self, tmp_path):
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'custom', 'custom')
        _write_skill_dir(repo_dir / 'plugins' / 'tools' / 'skills' / 'x', 'x')
        manifest = {
            'name': 'acme',
            'owner': {'name': 'Acme'},
            'plugins': [
                {
                    'name': 'tools',
                    'source': './plugins/tools',
                    'description': 'A plugin',
                }
            ],
            'skills': [
                {
                    'name': 'custom',
                    'source': './skills/custom',
                    'description': 'A skill',
                }
            ],
        }
        (repo_dir / '.plugin').mkdir()
        (repo_dir / '.plugin' / 'marketplace.json').write_text(json.dumps(manifest))

        # Act
        result = await _preview_marketplace(repo_dir)

        # Assert
        assert [(s.name, s.description) for s in result.skills] == [
            ('custom', 'A skill')
        ]
        assert [(p.name, p.description) for p in result.plugins] == [
            ('tools', 'A plugin')
        ]


def _preview(
    plugins: int = 0,
    errors: list[str] | None = None,
    layout: str | None = None,
) -> MarketplaceSkillsPreviewResponse:
    return MarketplaceSkillsPreviewResponse(
        skills=[],
        plugins=[
            MarketplacePluginPreview(
                name=f'plugin-{i}', source='github:acme/skills', marketplace='acme'
            )
            for i in range(plugins)
        ],
        marketplace_skills={},
        errors=errors or [],
        marketplace_layouts={'acme': layout} if layout else {},
    )


async def _check(
    source: str,
    *,
    resolved: str | None = None,
    preview: MarketplaceSkillsPreviewResponse | Exception | None = None,
    provider_match: tuple[ProviderType, str] | None = None,
    ref: str | None = None,
    user_context: MagicMock | None = None,
):
    """Run check_marketplace with conversation resolution and preview mocked."""
    marketplace = MarketplaceRegistration(name='acme', source=source, ref=ref)

    async def authenticate(registrations, _user_context):
        return [
            reg.model_copy(update={'source': resolved}) if resolved is not None else reg
            for reg in registrations
        ]

    preview_mock = AsyncMock(
        side_effect=preview if isinstance(preview, Exception) else None,
        return_value=preview if preview is not None else _preview(plugins=1),
    )
    with (
        patch(f'{_ROUTER}.authenticate_marketplace_sources', side_effect=authenticate),
        patch(
            f'{_ROUTER}._match_url_source_to_provider',
            AsyncMock(return_value=provider_match),
        ),
        patch(f'{_ROUTER}.get_marketplace_skills', preview_mock),
    ):
        result = await check_marketplace(
            marketplace, user_context=user_context or MagicMock()
        )
    return result, preview_mock


def _user_context_with_tokens(*providers: ProviderType) -> MagicMock:
    """A user context whose provider tokens cover exactly ``providers``."""
    user_context = MagicMock()
    user_context.get_provider_tokens = AsyncMock(
        return_value=MappingProxyType({p: MagicMock() for p in providers})
    )
    return user_context


# What git reports for a private repository cloned without credentials; a
# missing repository reports exactly the same.
_PRIVATE_CLONE_FAILED = (
    'acme: Git clone failed: fatal: could not read Username for '
    "'https://github.com': No such device or address"
)


class TestMarketplaceCheck:
    """The check reports whether a marketplace will load in conversations."""

    @pytest.mark.asyncio
    async def test_repository_that_loads_is_ok(self):
        result, preview = await _check('github:acme/skills', preview=_preview(2))

        assert (result.status, result.reason, result.plugin_count) == ('ok', None, 2)
        assert preview.await_args.args[0][0].source == 'github:acme/skills'

    @pytest.mark.asyncio
    async def test_source_without_scheme_is_checked_as_https(self):
        result, preview = await _check('github.com/acme/skills')

        assert result.status == 'ok'
        assert preview.await_args.args[0][0].source == (
            'https://github.com/acme/skills'
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'error, status, reason',
        [
            (
                "acme: Git clone failed: fatal: repository 'x' not found",
                'error',
                'not_found',
            ),
            ('acme: Unsupported marketplace host: x', 'error', 'not_found'),
            (
                "acme: Git checkout failed: error: pathspec 'v9' did not match",
                'error',
                'ref_not_found',
            ),
            (
                'acme: Git clone failed: fatal: Remote branch v9 not found in '
                'upstream origin',
                'error',
                'ref_not_found',
            ),
            ('acme: Repo path not found: plugins', 'error', 'path_not_found'),
            (
                'acme: no marketplace manifest or skill folders found (expected '
                '.plugin/marketplace.json or skills/<name>/SKILL.md)',
                'error',
                'empty',
            ),
            ('acme: Git clone timed out', 'unchecked', 'failed'),
            ('acme: Clone failed: unexpected', 'unchecked', 'failed'),
        ],
    )
    async def test_preview_errors_are_classified(self, error, status, reason):
        result, _ = await _check('github:acme/skills', preview=_preview(errors=[error]))

        assert (result.status, result.reason) == (status, reason)

    @pytest.mark.asyncio
    async def test_repository_without_plugins_or_skills_is_an_error(self):
        result, _ = await _check('github:acme/skills', preview=_preview(0))

        assert (result.status, result.reason) == ('error', 'empty')

    @pytest.mark.asyncio
    @pytest.mark.parametrize('layout', ['marketplace', 'skills', 'plugin'])
    async def test_reports_how_a_repository_that_loads_is_read(self, layout):
        result, _ = await _check(
            'github:acme/skills', preview=_preview(1, layout=layout)
        )

        assert (result.status, result.layout) == ('ok', layout)

    @pytest.mark.asyncio
    async def test_plugin_without_marketplace_manifest_is_reported(self, tmp_path):
        """End to end through the preview: the plugin's skills pass the check,
        and the layout says only they will load."""
        # Arrange
        repo_dir = tmp_path / 'repo'
        _write_skill_dir(repo_dir / 'skills' / 'greet', 'greet')
        (repo_dir / '.claude-plugin').mkdir()
        (repo_dir / '.claude-plugin' / 'plugin.json').write_text('{"name": "acme"}')
        marketplace = MarketplaceRegistration(name='acme', source='github:acme/skills')

        # Act
        with (
            patch(
                f'{_ROUTER}.authenticate_marketplace_sources',
                AsyncMock(side_effect=lambda regs, _ctx: regs),
            ),
            patch(
                f'{_ROUTER}._clone_marketplace_repo',
                AsyncMock(return_value=(repo_dir, '')),
            ),
        ):
            result = await check_marketplace(marketplace, user_context=MagicMock())

        # Assert
        assert (result.status, result.skill_count, result.layout) == ('ok', 1, 'plugin')

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'source', ['OpenHands/extensions', 'marketplaces/team/internal', 'skills']
    )
    async def test_source_read_as_a_sandbox_folder_is_unchecked(self, source):
        """A source no connected provider resolves is read as a folder, so it
        loads nothing from a repository."""
        result, preview = await _check(source)

        assert (result.status, result.reason) == ('unchecked', 'sandbox_folder')
        preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_owner_repo_resolved_by_a_provider_is_checked(self):
        result, preview = await _check(
            'acme/skills',
            resolved='https://x-access-token:secret-token@github.com/acme/skills.git',
        )

        assert result.status == 'ok'
        preview.assert_awaited_once()
        assert 'secret-token' not in result.model_dump_json()

    @pytest.mark.asyncio
    async def test_host_that_is_not_a_connected_provider_is_unchecked(self):
        result, preview = await _check('https://gitea.example.org/org/skills')

        assert (result.status, result.reason) == ('unchecked', 'unknown_host')
        preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connected_self_hosted_provider_is_checked(self):
        result, preview = await _check(
            'gitlab.example.com/group/skills',
            provider_match=(ProviderType.GITLAB, 'group/skills'),
        )

        assert result.status == 'ok'
        preview.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_source_the_agent_server_cannot_parse_is_an_error(self):
        result, preview = await _check('ssh://git@github.com/acme/skills.git')

        assert (result.status, result.reason) == ('error', 'unsupported')
        preview.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_preview_failure_is_unchecked(self):
        result, _ = await _check(
            'github:acme/skills', preview=HTTPException(status_code=500)
        )

        assert (result.status, result.reason) == ('unchecked', 'failed')

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'source, connected',
        [
            ('github:acme/skills', ()),
            ('https://github.com/acme/skills', ()),
            ('github:acme/skills', (ProviderType.GITLAB,)),
        ],
    )
    async def test_clone_failure_without_the_named_provider_token_says_which_to_connect(
        self, source, connected
    ):
        # Arrange
        user_context = _user_context_with_tokens(*connected)

        # Act
        result, _ = await _check(
            source,
            preview=_preview(errors=[_PRIVATE_CLONE_FAILED]),
            user_context=user_context,
        )

        # Assert
        assert (result.status, result.reason, result.provider) == (
            'error',
            'provider_not_connected',
            ProviderType.GITHUB,
        )

    @pytest.mark.asyncio
    async def test_clone_failure_with_the_named_provider_token_is_not_found(self):
        # Arrange
        user_context = _user_context_with_tokens(ProviderType.GITHUB)

        # Act
        result, _ = await _check(
            'github:acme/skills',
            preview=_preview(errors=[_PRIVATE_CLONE_FAILED]),
            user_context=user_context,
        )

        # Assert
        assert (result.status, result.reason, result.provider) == (
            'error',
            'not_found',
            None,
        )

    @pytest.mark.asyncio
    async def test_clone_failure_when_tokens_cannot_be_read_is_not_found(self):
        # Arrange
        user_context = MagicMock()
        user_context.get_provider_tokens = AsyncMock(
            side_effect=RuntimeError('token store unavailable')
        )

        # Act
        result, _ = await _check(
            'github:acme/skills',
            preview=_preview(errors=[_PRIVATE_CLONE_FAILED]),
            user_context=user_context,
        )

        # Assert
        assert (result.status, result.reason, result.provider) == (
            'error',
            'not_found',
            None,
        )


def _user_context_with_repository(
    provider: ProviderType,
    *,
    is_public: bool | None = None,
    error: Exception | None = None,
) -> MagicMock:
    """A user with a ``provider`` token whose API reports the repo's visibility."""
    service = MagicMock()
    if error is not None:
        service.get_repository_details_from_repo_name = AsyncMock(side_effect=error)
    else:
        service.get_repository_details_from_repo_name = AsyncMock(
            return_value=Repository(
                id='1',
                full_name='acme/skills',
                git_provider=provider,
                is_public=bool(is_public),
            )
        )
    handler = MagicMock()
    handler.provider_tokens = {provider: MagicMock()}
    handler.get_service = MagicMock(return_value=service)
    user_context = _user_context_with_tokens(provider)
    user_context.get_provider_handler = AsyncMock(return_value=handler)
    return user_context


class TestMarketplaceCheckVisibility:
    """A passing check says the repo is private only when the provider says so.

    Members load a private org marketplace only with their own Git access, so
    the settings UI warns on a confirmed private source, and never on a guess.
    """

    @pytest.mark.asyncio
    async def test_private_repository_confirmed_by_the_provider(self):
        user_context = _user_context_with_repository(
            ProviderType.GITHUB, is_public=False
        )

        result, _ = await _check('github:acme/skills', user_context=user_context)

        assert (result.status, result.visibility) == ('ok', 'private')
        service = user_context.get_provider_handler.return_value.get_service
        service.assert_called_once_with(ProviderType.GITHUB)
        service.return_value.get_repository_details_from_repo_name.assert_awaited_once_with(
            'acme/skills'
        )

    @pytest.mark.asyncio
    async def test_public_repository_is_reported_public(self):
        user_context = _user_context_with_repository(
            ProviderType.GITHUB, is_public=True
        )

        result, _ = await _check('github:acme/skills', user_context=user_context)

        assert (result.status, result.visibility) == ('ok', 'public')

    @pytest.mark.asyncio
    async def test_provider_lookup_failure_is_unknown_not_private(self):
        user_context = _user_context_with_repository(
            ProviderType.GITHUB, error=RuntimeError('503 from provider')
        )

        result, _ = await _check('github:acme/skills', user_context=user_context)

        assert (result.status, result.visibility) == ('ok', None)

    @pytest.mark.asyncio
    async def test_named_provider_without_a_token_is_unknown(self):
        """No GitLab token: never ask another provider about a GitLab repo."""
        user_context = _user_context_with_repository(
            ProviderType.GITHUB, is_public=False
        )

        result, _ = await _check(
            'https://gitlab.com/acme/skills', user_context=user_context
        )

        assert (result.status, result.visibility) == ('ok', None)

    @pytest.mark.asyncio
    async def test_url_source_on_a_connected_host_is_looked_up_on_that_provider(
        self,
    ):
        user_context = _user_context_with_repository(
            ProviderType.GITLAB, is_public=False
        )

        result, _ = await _check(
            'https://gitlab.example.com/acme/skills',
            provider_match=(ProviderType.GITLAB, 'acme/skills'),
            user_context=user_context,
        )

        assert (result.status, result.visibility) == ('ok', 'private')

    @pytest.mark.asyncio
    async def test_failed_check_never_reports_visibility(self):
        """Not found is ambiguous (private or missing): no visibility claim."""
        user_context = _user_context_with_repository(
            ProviderType.GITHUB, is_public=False
        )

        result, _ = await _check(
            'github:acme/skills',
            preview=_preview(errors=[_PRIVATE_CLONE_FAILED]),
            user_context=user_context,
        )

        assert (result.status, result.reason, result.visibility) == (
            'error',
            'not_found',
            None,
        )
        user_context.get_provider_handler.assert_not_called()


def test_marketplace_check_endpoint_validates_and_normalizes(test_client):
    with (
        patch(
            f'{_ROUTER}.authenticate_marketplace_sources',
            AsyncMock(side_effect=lambda regs, _ctx: regs),
        ),
        patch(
            f'{_ROUTER}.get_marketplace_skills',
            AsyncMock(return_value=_preview(1)),
        ) as preview,
    ):
        ok = test_client.post(
            '/api/v1/skills/marketplace-check',
            json={'name': 'acme', 'source': 'github.com/acme/skills'},
        )
        invalid = test_client.post(
            '/api/v1/skills/marketplace-check',
            json={'name': 'acme', 'source': '/etc/skills'},
        )

    assert ok.status_code == 200
    assert ok.json()['status'] == 'ok'
    assert preview.await_args.args[0][0].source == 'https://github.com/acme/skills'
    assert invalid.status_code == 422
