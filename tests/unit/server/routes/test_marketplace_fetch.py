"""Marketplace and canvas-app sources are read from a real git remote, not mocks.

``github.com/acme/skills`` is redirected to a local repository with git's own
``url.<base>.insteadOf``, so the unmodified fetch code runs end to end.
"""

import base64
import json
import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.user.skills_router import (
    _clone_marketplace_repo,
    _fetch_marketplace_files,
    _is_preview_file,
    get_marketplace_skills,
)
from server.routes.org_canvas_apps import (
    MAX_BUNDLE_BYTES,
    _fetch_app_source,
    _read_package,
)

MB = 1024 * 1024
SKILL = '---\nname: {name}\ndescription: A skill\n---\nbody\n'
CANVAS_MANIFEST = {
    'schema_version': 1,
    'name': 'board',
    'display_name': 'Board',
    'version': '0.1.0',
    'description': 'A team board.',
    'entrypoint': 'extension.js',
    'contributes': {'pages': [{'id': 'board', 'title': 'Board', 'path': '/board'}]},
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write(repo: Path, files: dict[str, str | int]) -> str:
    """Commit ``files`` (an int is that many random bytes); returns the SHA."""
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            os.urandom(content) if isinstance(content, int) else content.encode()
        )
    git(repo, 'add', '--all')
    git(repo, 'commit', '--quiet', '-m', 'update')
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture(autouse=True)
def allowed_app_sources(monkeypatch):
    monkeypatch.setenv('CANVAS_APPS_ALLOWED_SOURCES', 'github.com/acme/skills')


@pytest.fixture
def remote(tmp_path, monkeypatch) -> Path:
    repo = tmp_path / 'remote'
    subprocess.run(['git', 'init', '--quiet', str(repo)], check=True)
    git(repo, 'config', 'uploadpack.allowFilter', 'true')
    git(repo, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    monkeypatch.setenv('GIT_CONFIG_KEY_0', f'url.file://{repo}.insteadOf')
    monkeypatch.setenv('GIT_CONFIG_VALUE_0', 'https://github.com/acme/skills.git')
    monkeypatch.setattr('tempfile.tempdir', str(tmp_path / 'tmp'))
    (tmp_path / 'tmp').mkdir()
    return repo


@pytest.fixture
def user_context() -> MagicMock:
    context = MagicMock()
    context.get_provider_tokens = AsyncMock(return_value=None)
    return context


def registration(**kwargs) -> MarketplaceRegistration:
    return MarketplaceRegistration(name='acme', source='github:acme/skills', **kwargs)


def files_under(root: Path) -> set[str]:
    return {
        str(f.relative_to(root))
        for f in root.rglob('*')
        if f.is_file() and '.git' not in f.relative_to(root).parts
    }


def disk_bytes(root: Path) -> int:
    return sum(f.stat().st_size for f in root.rglob('*') if f.is_file())


@pytest.mark.asyncio
async def test_preview_fetches_metadata_files_and_not_the_rest(remote, user_context):
    write(
        remote,
        {
            '.plugin/marketplace.json': '{"name":"acme","owner":{"name":"A"}}',
            'skills/a/SKILL.md': SKILL.format(name='a'),
            'docs/guide.md': 'not metadata',
            'dataset.bin': 8 * MB,
        },
    )

    path, error = await _clone_marketplace_repo(registration(), user_context)

    assert error == ''
    assert files_under(path) == {'.plugin/marketplace.json', 'skills/a/SKILL.md'}
    assert disk_bytes(path) < MB


@pytest.mark.asyncio
async def test_repo_path_scopes_the_fetch_and_is_returned(remote, user_context):
    write(
        remote,
        {
            'team/skills/a/SKILL.md': SKILL.format(name='a'),
            'other/skills/b/SKILL.md': SKILL.format(name='b'),
        },
    )

    path, error = await _clone_marketplace_repo(
        registration(repo_path='team'), user_context
    )

    assert error == ''
    assert path.name == 'team'
    assert files_under(path) == {'skills/a/SKILL.md'}


@pytest.mark.asyncio
async def test_missing_repo_path_is_reported_and_nothing_is_left(
    remote, user_context, tmp_path
):
    write(remote, {'skills/a/SKILL.md': SKILL.format(name='a')})

    path, error = await _clone_marketplace_repo(
        registration(repo_path='nope'), user_context
    )

    assert path is None
    assert 'Repo path not found: nope' in error
    assert list((tmp_path / 'tmp').glob('openhands_marketplace_*')) == []


@pytest.mark.asyncio
async def test_metadata_file_over_the_limit_fails_the_fetch_and_cleans_up(
    remote, user_context, tmp_path
):
    write(remote, {'skills/a/SKILL.md': 'x' * (2 * MB)})

    path, error = await _clone_marketplace_repo(registration(), user_context)

    assert path is None
    assert 'File too large: skills/a/SKILL.md' in error
    assert list((tmp_path / 'tmp').glob('openhands_marketplace_*')) == []


@pytest.mark.asyncio
async def test_commit_sha_reads_that_commit_not_the_branch_head(remote, user_context):
    first = write(remote, {'skills/old/SKILL.md': SKILL.format(name='old')})
    write(remote, {'skills/new/SKILL.md': SKILL.format(name='new')})

    path, error = await _clone_marketplace_repo(registration(ref=first), user_context)

    assert error == ''
    assert files_under(path) == {'skills/old/SKILL.md'}


@pytest.mark.asyncio
async def test_unknown_commit_is_reported_as_a_checkout_failure(remote, user_context):
    write(remote, {'skills/a/SKILL.md': SKILL.format(name='a')})

    path, error = await _clone_marketplace_repo(
        registration(ref='f' * 40), user_context
    )

    assert path is None
    assert error.startswith('Git checkout failed')


@pytest.mark.asyncio
async def test_preview_lists_the_skills_of_a_real_remote(
    remote, user_context, monkeypatch
):
    monkeypatch.setattr(
        'storage.instance_operational_settings.read_operational_settings',
        AsyncMock(return_value={}),
    )
    write(
        remote,
        {
            'skills/a/SKILL.md': SKILL.format(name='alpha'),
            'skills/b/SKILL.md': SKILL.format(name='beta'),
            'dataset.bin': 4 * MB,
        },
    )

    response = await get_marketplace_skills([registration()], user_context=user_context)

    assert response.errors == []
    assert sorted(s.name for s in response.skills) == ['alpha', 'beta']
    assert response.marketplace_layouts == {'acme': 'skills'}


def canvas_registration(**kwargs) -> MarketplaceRegistration:
    return MarketplaceRegistration(
        name='canvas-app', source='github:acme/skills', **kwargs
    )


@pytest.mark.asyncio
async def test_canvas_app_fetch_reads_the_manifest_the_entrypoint_and_the_commit(
    remote, user_context
):
    commit = write(
        remote,
        {
            'board/canvas-extension.json': json.dumps(CANVAS_MANIFEST),
            'board/extension.js': 'export default {}',
            'board/assets/huge.bin': 8 * MB,
            'other/readme.md': 'unrelated',
        },
    )

    clone_dir, error = await _fetch_app_source(
        canvas_registration(repo_path='board'), user_context
    )

    assert error == ''
    assert files_under(clone_dir) == {
        'board/canvas-extension.json',
        'board/extension.js',
    }
    fetched = _read_package(clone_dir, 'board')
    assert fetched.bundle == b'export default {}'
    assert fetched.resolved_ref == commit


@pytest.mark.asyncio
async def test_canvas_entrypoint_over_the_bundle_limit_is_refused(remote, user_context):
    write(
        remote,
        {
            'canvas-extension.json': json.dumps(CANVAS_MANIFEST),
            'extension.js': MAX_BUNDLE_BYTES + 1,
        },
    )

    clone_dir, error = await _fetch_app_source(canvas_registration(), user_context)

    assert clone_dir is None
    assert error.startswith('File too large: extension.js')


@pytest.mark.asyncio
async def test_canvas_path_without_a_manifest_fetches_nothing_to_install(
    remote, user_context
):
    write(remote, {'docs/readme.md': 'no app here'})

    clone_dir, error = await _fetch_app_source(
        canvas_registration(repo_path='docs'), user_context
    )

    assert error == ''
    with pytest.raises(FileNotFoundError):
        _read_package(clone_dir, 'docs')


@pytest.mark.asyncio
async def test_canvas_symlinked_entrypoint_is_not_followed(remote, user_context):
    write(remote, {'canvas-extension.json': json.dumps(CANVAS_MANIFEST)})
    (remote / 'extension.js').symlink_to('/etc/passwd')
    git(remote, 'add', '--all')
    git(remote, 'commit', '--quiet', '-m', 'link')

    clone_dir, error = await _fetch_app_source(canvas_registration(), user_context)

    assert error == ''
    assert not (clone_dir / 'extension.js').exists()
    with pytest.raises(ValueError):
        _read_package(clone_dir, None)


TOKEN = 'ghp_installer_token'


@pytest.fixture
def authenticated_url(remote, monkeypatch) -> Iterator[str]:
    """``remote`` over smart HTTP, answering only requests that carry TOKEN."""
    expected = 'Basic ' + base64.b64encode(f'x-access-token:{TOKEN}'.encode()).decode()

    class GitHttpBackend(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get('Authorization') != expected:
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Basic realm="git"')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            path, _, query = self.path.partition('?')
            body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
            out = subprocess.run(
                ['git', 'http-backend'],
                input=body,
                capture_output=True,
                check=True,
                env={
                    **os.environ,
                    'GIT_PROJECT_ROOT': str(remote.parent),
                    'GIT_HTTP_EXPORT_ALL': '1',
                    'GIT_PROTOCOL': self.headers.get('Git-Protocol', ''),
                    'PATH_INFO': path,
                    'QUERY_STRING': query,
                    'REQUEST_METHOD': self.command,
                    'CONTENT_TYPE': self.headers.get('Content-Type', ''),
                    'CONTENT_LENGTH': str(len(body)),
                    'HTTP_CONTENT_ENCODING': self.headers.get('Content-Encoding', ''),
                },
            ).stdout
            head, _, payload = out.partition(b'\r\n\r\n')
            headers = dict(line.split(': ', 1) for line in head.decode().split('\r\n'))
            self.send_response(int(headers.pop('Status', '200').split()[0]))
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_POST = do_GET

    # A credential helper on the test machine (a keychain) must not store or
    # supply the token.
    n = int(os.environ.get('GIT_CONFIG_COUNT') or 0)
    monkeypatch.setenv('GIT_CONFIG_COUNT', str(n + 1))
    monkeypatch.setenv(f'GIT_CONFIG_KEY_{n}', 'credential.helper')
    monkeypatch.setenv(f'GIT_CONFIG_VALUE_{n}', '')
    monkeypatch.setenv('GIT_TERMINAL_PROMPT', '0')
    server = ThreadingHTTPServer(('127.0.0.1', 0), GitHttpBackend)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    yield f'http://x-access-token:{TOKEN}@{host}:{port}/{remote.name}'
    server.shutdown()
    server.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize('pinned', [False, True], ids=['branch', 'pinned-sha'])
async def test_the_token_reaches_the_host_but_is_not_stored_in_the_clone(
    authenticated_url, remote, tmp_path, pinned
):
    sha = write(remote, {'skills/a/SKILL.md': SKILL.format(name='a')})
    dest = tmp_path / 'clone'

    await _fetch_marketplace_files(
        clone_url=authenticated_url,
        ref=sha if pinned else None,
        pinned_sha=sha if pinned else None,
        env=None,
        dest=dest,
        repo_path=None,
        select=_is_preview_file,
        expand=None,
        max_file_bytes=MB,
    )

    # The host only answers requests carrying the token.
    assert (dest / 'skills/a/SKILL.md').read_text() == SKILL.format(name='a')
    assert [
        str(f.relative_to(dest))
        for f in dest.rglob('*')
        if f.is_file() and TOKEN.encode() in f.read_bytes()
    ] == []
