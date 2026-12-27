import asyncio
import base64
import json
import shlex
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import BackgroundTasks
from pydantic import SecretStr

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.event_callback import repository_visibility as visibility
from openhands.app_server.event_callback import webhook_router, workspace_git_scan
from openhands.app_server.integrations.github.github_service import GitHubService
from openhands.app_server.integrations.provider import ProviderType
from openhands.app_server.integrations.service_types import UnknownException
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.sdk.event import ConversationStateUpdateEvent


@pytest.fixture
def info():
    return AppConversationInfo(
        created_by_user_id=str(uuid4()),
        sandbox_id='sandbox',
        git_provider=ProviderType.GITHUB,
        git_provider_id=32,
    )


@pytest.fixture
def live(monkeypatch, info):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(visibility, 'DEPLOYMENT_MODE', 'cloud')
    monkeypatch.setenv(
        visibility._SIGNING_KEY, base64.b64encode(key.private_bytes_raw()).decode()
    )
    record = SandboxRecord(
        id=info.sandbox_id,
        created_by_user_id=info.created_by_user_id,
        credential_org_id=uuid4(),
    )
    runtime = {
        'runtime_id': 'a1234567',
        'session_id': record.id,
        'status': 'running',
        'url': 'https://agent.example/test',
        'session_api_key': 'test-session',
    }
    sandbox = MagicMock(spec=RemoteSandboxService)
    sandbox.get_sandbox_record.return_value = record
    sandbox._get_runtime.return_value = runtime

    @asynccontextmanager
    async def get_sandbox(state):
        assert state.user_context.user_id == info.created_by_user_id
        assert state.user_context.sandbox_id == info.sandbox_id
        yield sandbox

    github = GitHubService(token=SecretStr('test-provider'))
    handler = MagicMock(provider_tokens={ProviderType.GITHUB: object()})
    handler.get_service.return_value = github
    context = MagicMock()
    context.get_provider_handler = AsyncMock(return_value=handler)
    monkeypatch.setattr(visibility, 'get_sandbox_service', get_sandbox)
    monkeypatch.setattr(
        visibility, 'is_active_org_member', AsyncMock(return_value=True)
    )
    monkeypatch.setattr(visibility, 'user_auth_for_org', AsyncMock())
    monkeypatch.setattr(visibility, 'AuthUserContext', lambda **kwargs: context)
    return SimpleNamespace(
        key=key,
        context=context,
        record=record,
        runtime=runtime,
        github=github,
        handler=handler,
    )


def _checkout(root, url):
    git = root / '.git'
    git.mkdir(parents=True)
    (git / 'config').write_text(f'[remote "origin"]\nurl = {url}\n')


def test_discovery(tmp_path):
    root = tmp_path.resolve() / 'workspace'
    _checkout(
        root / 'one', 'https://person:do-not-copy@github.com/Org/One.git?token=omit'
    )
    _checkout(root / 'one' / 'nested', 'git@github.com:org/two.git')
    _checkout(root / 'copy', 'ssh://git@github.com/ORG/Two.git')
    _checkout(root / 'vendor' / 'excluded', 'https://github.com/x/y')
    _checkout(root / 'unrelated', 'https://example.net/org/y')
    _checkout(root / 'badport', 'https://github.com:99999/org/y')
    _checkout(root / 'dot', 'https://github.com/org/..')
    _checkout(root / 'deceptive', 'https://github.com@example.org/org/missing')
    _checkout(root / 'bad', 'https://github.com/a/b/c')
    _checkout(root / 'large', 'https://github.com/org/' + 'x' * 262144)
    _checkout(root.parent / 'outside', 'https://github.com/other/outside')
    (root / 'link').symlink_to(root.parent / 'outside', target_is_directory=True)
    (root / 'other').mkdir()
    (root / 'other' / '.git').write_text('gitdir: ../../outside/.git\n')
    (root / 'sub').mkdir()
    (root / 'sub' / '.git').write_text('gitdir: ../one/.git/modules/sub\n')
    module = root / 'one' / '.git' / 'modules' / 'sub'
    module.mkdir(parents=True)
    (module / 'config').write_text(
        '[remote "origin"]\nurl=git@github.com:org/sub.git\n'
    )
    assert workspace_git_scan.repositories(root) == ['org/one', 'org/sub', 'org/two']


def test_repository_limit(tmp_path):
    root = tmp_path.resolve()
    for i in range(25):
        _checkout(root / str(i), f'https://github.com/org/repo{i}')
    assert (
        len(workspace_git_scan.repositories(root))
        == workspace_git_scan.MAX_REPOSITORIES
    )


@pytest.mark.asyncio
async def test_batch_keeps_only_explicit_owner_scoped_evidence(
    tmp_path, monkeypatch, live, info
):
    live.record.sandbox_permission_level = 'full_access'
    requests = []
    state = tmp_path / 'state'
    state.mkdir()
    target = tmp_path / 'untouched'
    target.write_text('safe')
    path = state / 'repository-visibility.json'
    path.symlink_to(target)
    client = httpx.AsyncClient

    def serve(request):
        requests.append(request)
        params = json.loads(request.content)
        if request.url.host == 'api.github.com':
            assert request.headers['authorization'] == 'Bearer test-provider'
            assert 'x-session-api-key' not in request.headers
            assert 'org' not in params['query']
            assert params['variables']['n0'] == 'a'
            return httpx.Response(
                200,
                json={
                    'data': {
                        'r0': {
                            'nameWithOwner': 'Org/A',
                            'visibility': 'PRIVATE',
                            'databaseId': 123,
                        },
                        'r1': {
                            'nameWithOwner': 'org/b',
                            'visibility': 'INTERNAL',
                            'databaseId': 456,
                        },
                        'r2': {
                            'nameWithOwner': 'org/c',
                            'visibility': 'PUBLIC',
                            'databaseId': 789,
                        },
                        'r3': None,
                        'r4': {
                            'nameWithOwner': 'org/e',
                            'private': False,
                            'databaseId': 999,
                        },
                        'r5': {
                            'nameWithOwner': 'different/f',
                            'visibility': 'PUBLIC',
                            'databaseId': 2,
                        },
                        'r6': {
                            'nameWithOwner': 'org/g',
                            'visibility': 'PUBLIC',
                            'databaseId': None,
                        },
                    },
                    'errors': [{'path': ['r3']}],
                },
            )
        assert request.url.path == '/test/api/bash/execute_bash_command'
        assert request.headers['x-session-api-key'] == 'test-session'
        assert 'authorization' not in request.headers
        assert b'test-provider' not in request.content
        argv = shlex.split(params['command'])
        if len(argv) == 5:
            return httpx.Response(
                200,
                json={
                    'exit_code': 0,
                    'stdout': json.dumps(
                        [
                            'Org/G',
                            'org/b',
                            'org/d',
                            'org/a',
                            'org/c',
                            'org/e',
                            'org/f',
                            'org/A',
                        ]
                    ),
                },
            )
        assert argv[4] == visibility._WRITE
        subprocess.run(
            [
                sys.executable,
                *argv[1:4],
                argv[4].replace('/var/openhands', str(state)),
                argv[5],
            ],
            check=True,
        )
        return httpx.Response(200, json={'exit_code': 0})

    monkeypatch.setattr(
        httpx,
        'AsyncClient',
        lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs),
    )
    await visibility._record(info, info.created_by_user_id)
    visibility.user_auth_for_org.assert_awaited_once_with(
        info.created_by_user_id, live.record.credential_org_id
    )
    live.context.get_provider_handler.assert_awaited_once_with(32)
    assert len(requests) == 3
    assert target.read_text() == 'safe'
    assert path.stat().st_mode & 0o777 == 0o644
    envelope = json.loads(path.read_text())
    payload = envelope['payload']
    live.key.public_key().verify(
        base64.b64decode(envelope['signature']),
        json.dumps(payload, sort_keys=True, separators=(',', ':')).encode(),
    )
    assert payload['runtime_id'] == 'a1234567'
    assert [
        (row['repository'], row['visibility'], row['provider_repository_id'])
        for row in payload['observations']
    ] == [
        ('org/a', 'private', '123'),
        ('org/b', 'internal', '456'),
        ('org/c', 'public', '789'),
    ]
    assert 'test-provider' not in path.read_text()
    assert 'test-session' not in path.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'bad',
    [
        {'exit_code': 1},
        {'exit_code': 0, 'stdout': 'x' * 35000},
        {'exit_code': 0, 'stdout': '["org/.."]'},
        {'exit_code': 0, 'stdout': '["org/a?x"]'},
        {'exit_code': 0, 'stdout': json.dumps(['org/a'] * 17)},
        {'exit_code': 0, 'stdout': '[]'},
        {'exit_code': 0, 'stdout': 'not_json'},
    ],
)
async def test_bad_scan_does_not_query_provider(info, live, monkeypatch, bad):
    calls = []
    client = httpx.AsyncClient

    def serve(request):
        calls.append(request.url.host)
        return httpx.Response(200, json=bad)

    monkeypatch.setattr(
        httpx,
        'AsyncClient',
        lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs),
    )
    await visibility.record(info)
    assert calls == ['agent.example']
    assert not visibility._active


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'case',
    [
        'owner',
        'scope',
        'session',
        'inactive',
        'missing',
        'paused',
        'fuse',
        'custom',
        'disconnected',
        'child',
        'self_hosted',
        'disabled',
        'org',
        'busy',
    ],
)
async def test_no_workspace_access(case, live, info, monkeypatch):
    visit = AsyncMock()
    monkeypatch.setattr(visibility, '_workspace', visit)
    if case == 'owner':
        live.record.created_by_user_id = str(uuid4())
    elif case == 'scope':
        live.record.sandbox_permission_level = 'read_only'
    elif case == 'session':
        live.runtime['session_id'] = 'another'
    elif case == 'inactive':
        visibility.is_active_org_member.return_value = False
    elif case == 'missing':
        live.runtime['session_api_key'] = None
    elif case == 'paused':
        live.runtime['status'] = 'paused'
    elif case == 'fuse':
        live.runtime['use_fuse_mount'] = True
    elif case == 'custom':
        live.github.web_host = 'company.example'
    elif case == 'disconnected':
        live.handler.provider_tokens = {}
    elif case == 'child':
        info.parent_conversation_id = uuid4()
    elif case == 'self_hosted':
        monkeypatch.setattr(visibility, 'DEPLOYMENT_MODE', 'self_hosted')
    elif case == 'disabled':
        monkeypatch.delenv(visibility._SIGNING_KEY)
    elif case == 'org':
        live.record.credential_org_id = None
    elif case == 'busy':
        monkeypatch.setattr(visibility, '_active', {info.sandbox_id})
    await visibility.record(info)
    visit.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_failure_is_isolated(info, live, monkeypatch, caplog):
    monkeypatch.setattr(
        visibility, '_workspace', AsyncMock(side_effect=TimeoutError('secret-value'))
    )
    await visibility.record(info)
    assert 'workspace_git_visibility_failed' in caplog.text
    assert 'secret-value' not in caplog.text
    assert not visibility._active


@pytest.mark.asyncio
async def test_burst_waits_within_limit_and_coalesces_duplicates(
    info, live, monkeypatch
):
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def lookup(item, owner):
        seen.append(item.sandbox_id)
        started.set()
        await release.wait()

    monkeypatch.setattr(visibility, '_record', lookup)
    monkeypatch.setattr(visibility, '_slots', asyncio.Semaphore(1))
    monkeypatch.setattr(visibility, '_MAX_PENDING', 3)
    items = [info.model_copy(update={'sandbox_id': str(i)}) for i in range(4)]
    first = asyncio.create_task(visibility.record(items[0]))
    await asyncio.wait_for(started.wait(), 1)
    waiting = asyncio.create_task(visibility.record(items[1]))
    cancelled = asyncio.create_task(visibility.record(items[2]))
    await asyncio.sleep(0)
    assert seen == ['0']
    assert visibility._active == {'0', '1', '2'}
    await visibility.record(items[3])
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert visibility._active == {'0', '1'}
    await visibility.record(items[1])
    release.set()
    await asyncio.gather(first, waiting)
    await visibility.record(items[3])
    assert seen == ['0', '1', '3']
    assert not visibility._active


@pytest.mark.asyncio
async def test_waiting_counts_towards_deadline(info, live, monkeypatch):
    lookup = AsyncMock()
    timeout = asyncio.timeout
    monkeypatch.setattr(visibility, '_record', lookup)
    monkeypatch.setattr(visibility, '_slots', asyncio.Semaphore(0))
    monkeypatch.setattr(asyncio, 'timeout', lambda _: timeout(0))
    await visibility.record(info)
    lookup.assert_not_awaited()
    assert not visibility._active


@pytest.mark.asyncio
async def test_cancellation_releases_slot(info, live, monkeypatch):
    monkeypatch.setattr(
        visibility, '_record', AsyncMock(side_effect=asyncio.CancelledError)
    )
    with pytest.raises(asyncio.CancelledError):
        await visibility.record(info)
    assert not visibility._active


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status', 'expected'), [('running', 0), ('finished', 1), ('idle', 1)]
)
async def test_only_one_background_task_at_run_end(
    live, info, monkeypatch, status, expected
):
    tasks = BackgroundTasks()
    monkeypatch.setattr(webhook_router, '_sync_live_conversation_stats', AsyncMock())
    monkeypatch.setattr(webhook_router, '_track_conversation_terminal', AsyncMock())
    event = ConversationStateUpdateEvent(key='execution_status', value=status)
    await webhook_router.on_event(
        tasks,
        info.id,
        [event.model_dump(mode='json')] * 2,
        info,
        AsyncMock(),
        AsyncMock(),
    )
    assert [t.func for t in tasks.tasks].count(visibility.record) == expected


@pytest.mark.asyncio
async def test_provider_errors_still_raise_by_default(monkeypatch):
    client = httpx.AsyncClient

    def serve(request):
        return httpx.Response(
            200, json={'data': {'r0': None}, 'errors': [{'path': ['r0']}]}
        )

    monkeypatch.setattr(
        httpx,
        'AsyncClient',
        lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs),
    )
    github = GitHubService(token=SecretStr('test-provider'))
    with pytest.raises(UnknownException):
        await github.execute_graphql_query('query', {})
