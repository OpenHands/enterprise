import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import Request

from openhands.app_server.app_conversation import app_conversation_router as router
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AppConversationInfo,
    AppConversationStartRequest,
    AppConversationStartTask,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    SQLAppConversationInfoService,
    StoredConversationMetadata,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    SQLAppConversationStartTaskService,
)
from openhands.app_server.errors import SandboxDeleteRetryError, SandboxError
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_router import resume_sandbox
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.user.specifiy_user_context import ADMIN, SpecifyUserContext


@pytest.fixture
async def delete_case(async_session_maker, monkeypatch):
    monkeypatch.setenv('RUNTIME_DIRECT_CAPTURE_ENABLED', 'true')
    monkeypatch.setattr(router, 'get_analytics_service', lambda: None)
    monkeypatch.setattr(
        'openhands.app_server.sandbox.remote_sandbox_service.persist_sandbox_final_metrics',
        AsyncMock(),
    )
    case = SimpleNamespace(
        owner_id=str(uuid4()),
        requests=[],
        runtimes={},
        capture_status=202,
        replace_for_finalize=False,
        archive=AsyncMock(return_value=True),
    )
    finalized = asyncio.Event()
    finalize = router._finalize_sandbox_delete

    async def finalize_and_signal(*args, **kwargs):
        try:
            await finalize(*args, **kwargs)
        finally:
            finalized.set()

    monkeypatch.setattr(router, '_finalize_sandbox_delete', finalize_and_signal)

    async def upstream(request):
        case.requests.append(request)
        path = request.url.path
        if path == '/sessions/batch':
            return httpx.Response(
                200,
                json=[
                    case.runtimes[item] for item in request.url.params.get_list('ids')
                ],
            )
        if path.startswith('/sessions/'):
            runtime = case.runtimes[path.split('/')[-1]]
            if (
                case.replace_for_finalize
                and sum(item.url.path == path for item in case.requests) > 1
            ):
                runtime = {**runtime, 'runtime_id': 'replacement'}
            return httpx.Response(200, json=runtime)
        if path == '/capture':
            assert request.headers['X-API-Key'] == 'runtime-api-key'
            async with async_session_maker() as session:
                row = await session.get(StoredConversationMetadata, str(case.target.id))
                assert row.deleted_at is None
            return httpx.Response(case.capture_status)
        if path == '/stop':
            async with async_session_maker() as session:
                row = await session.get(StoredSandbox, case.target.sandbox_id)
                assert row.session_api_key_hash is None
            return httpx.Response(200)
        if path == '/list':
            return httpx.Response(200, json={'runtimes': []})
        if path == '/resume':
            return httpx.Response(
                409,
                json={'detail': 'Workspace copy is starting. Retry resume shortly.'},
            )
        if path == '/api/conversations':
            return httpx.Response(200, json=[])
        if path.startswith('/api/conversations/'):
            return httpx.Response(200, json={})
        raise AssertionError(f'Unexpected upstream request {request.method} {path}')

    async with (
        async_session_maker() as db_session,
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client,
    ):
        user = SpecifyUserContext(case.owner_id)
        info = SQLAppConversationInfoService(db_session=db_session, user_context=user)
        starts = SQLAppConversationStartTaskService(
            session=db_session, user_id=case.owner_id
        )
        spec_service = MagicMock()
        sandbox = RemoteSandboxService(
            sandbox_spec_service=spec_service,
            api_url='https://runtime.example',
            api_key='runtime-api-key',
            web_url=None,
            resource_factor=1,
            runtime_class=None,
            start_sandbox_timeout=30,
            max_num_sandboxes=5,
            user_context=user,
            httpx_client=client,
            db_session=db_session,
        )
        monkeypatch.setattr(sandbox, 'archive_conversation_workspace', case.archive)
        app = LiveStatusAppConversationService(
            init_git_in_empty_workspace=False,
            user_context=user,
            app_conversation_info_service=info,
            app_conversation_start_task_service=starts,
            event_callback_service=MagicMock(),
            event_service=MagicMock(),
            sandbox_service=sandbox,
            sandbox_spec_service=spec_service,
            jwt_service=MagicMock(),
            pending_message_service=MagicMock(),
            sandbox_startup_timeout=30,
            sandbox_startup_poll_frequency=1,
            max_num_conversations_per_sandbox=5,
            httpx_client=client,
            web_url=None,
            openhands_provider_base_url=None,
            access_token_hard_timeout=None,
        )

        async def add_conversation(sandbox_id, parent_id=None):
            if sandbox_id not in case.runtimes:
                db_session.add(
                    StoredSandbox(
                        id=sandbox_id,
                        created_by_user_id=case.owner_id,
                        sandbox_spec_id='test',
                        session_api_key_hash='previous-key-hash',
                    )
                )
                case.runtimes[sandbox_id] = {
                    'session_id': sandbox_id,
                    'runtime_id': f'{sandbox_id}-runtime',
                    'direct_workspace_capture': True,
                    'use_fuse_mount': False,
                    'status': 'running',
                    'url': 'https://sandbox.example',
                    'session_api_key': 'session-api-key',
                }
            conversation = AppConversationInfo(
                created_by_user_id=case.owner_id,
                sandbox_id=sandbox_id,
                parent_conversation_id=parent_id,
            )
            conversation.tags[ARCHIVE_WORKSPACE_PATH_TAG_KEY] = (
                f'/workspace/project/{conversation.id.hex}'
            )
            return await info.save_app_conversation_info(conversation)

        async def delete():
            await router.delete_app_conversation(
                Request({'type': 'http'}),
                str(case.target.id),
                app,
                info,
                sandbox,
                db_session,
                client,
            )
            await asyncio.wait_for(finalized.wait(), timeout=10.0)

        case.add_conversation = add_conversation
        case.delete = delete
        case.info = info
        case.starts = starts
        case.sandbox = sandbox
        case.db_session = db_session
        case.target = await add_conversation('target-sandbox')
        case.runtime = case.runtimes[case.target.sandbox_id]
        yield case


def mutations(case):
    return [(req.method, req.url.path) for req in case.requests if req.method != 'GET']


@pytest.mark.asyncio
async def test_last_conversation_preserves_sdk_history_and_uses_stop(delete_case):
    case = delete_case
    target_id = case.target.id
    child = await case.add_conversation(case.target.sandbox_id, target_id)
    other_child = await case.add_conversation('other-sandbox', target_id)

    await case.delete()

    assert mutations(case) == [
        ('DELETE', f'/api/conversations/{other_child.id}'),
        ('POST', '/api/conversations/unload'),
        ('POST', '/stop'),
    ]
    case.archive.assert_not_awaited()
    for conversation_id in (target_id, child.id, other_child.id):
        assert await case.info.is_app_conversation_deleted(conversation_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('runtime_status', ['running', 'paused'])
async def test_shared_delete_captures_only_the_isolated_target(
    delete_case, runtime_status
):
    case = delete_case
    case.runtime['status'] = runtime_status
    sibling = await case.add_conversation(case.target.sandbox_id)

    await case.delete()

    expected = [('POST', '/capture')]
    if runtime_status == 'running':
        expected.insert(0, ('POST', f'/api/conversations/{case.target.id}/interrupt'))
    assert mutations(case) == expected
    capture = next(req for req in case.requests if req.url.path == '/capture')
    assert json.loads(capture.content) == {
        'runtime_id': case.runtime['runtime_id'],
        'sandbox_id': case.target.sandbox_id,
        'conversation_id': case.target.id.hex,
        'workspace_path': f'/workspace/project/{case.target.id.hex}',
    }
    case.archive.assert_not_awaited()
    assert await case.info.is_app_conversation_deleted(case.target.id)
    assert await case.info.get_app_conversation_info(sibling.id)


@pytest.mark.asyncio
async def test_ambiguous_workspace_still_deletes_without_scoped_capture(delete_case):
    case = delete_case
    case.target.tags[ARCHIVE_WORKSPACE_PATH_TAG_KEY] = '/workspace/project'
    await case.info.save_app_conversation_info(case.target)
    await case.add_conversation(case.target.sandbox_id)

    await case.delete()

    assert mutations(case) == []
    case.archive.assert_not_awaited()
    assert await case.info.is_app_conversation_deleted(case.target.id)


@pytest.mark.asyncio
async def test_pending_explicit_start_protects_sandbox(delete_case):
    case = delete_case
    await case.starts.save_app_conversation_start_task(
        AppConversationStartTask(
            created_by_user_id=case.owner_id,
            request=AppConversationStartRequest(sandbox_id=case.target.sandbox_id),
        )
    )

    await case.delete()

    assert mutations(case) == [
        ('POST', f'/api/conversations/{case.target.id}/interrupt'),
        ('POST', '/capture'),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'failure', ['lookup_binding', 'degraded_lookup', 'capture_status']
)
async def test_unconfirmed_capture_leaves_the_conversation_retryable(
    delete_case, failure
):
    case = delete_case
    await case.add_conversation(case.target.sandbox_id)
    if failure == 'lookup_binding':
        case.runtime['session_id'] = 'another-sandbox'
    elif failure == 'degraded_lookup':
        del case.runtime['direct_workspace_capture']
        case.runtime['degraded'] = True
    else:
        case.capture_status = 503

    with pytest.raises(SandboxDeleteRetryError) as exc:
        await case.delete()

    assert exc.value.status_code == 503
    assert await case.info.get_app_conversation_info(case.target.id)
    assert all(
        method != 'DELETE' and path != '/stop' for method, path in mutations(case)
    )


@pytest.mark.asyncio
async def test_replaced_runtime_is_kept(delete_case):
    case = delete_case
    case.replace_for_finalize = True

    await case.delete()

    assert mutations(case) == []
    assert await case.sandbox.get_sandbox_record(case.target.sandbox_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', ['disabled', 'undeclared', 'fuse', 'admin'])
async def test_legacy_delete_path(delete_case, monkeypatch, legacy):
    case = delete_case
    if legacy == 'disabled':
        monkeypatch.delenv('RUNTIME_DIRECT_CAPTURE_ENABLED')
    elif legacy == 'undeclared':
        del case.runtime['direct_workspace_capture']
    elif legacy == 'fuse':
        case.runtime['use_fuse_mount'] = True
    elif legacy == 'admin':
        case.sandbox.user_context = ADMIN

    await case.delete()

    assert mutations(case) == [
        ('DELETE', f'/api/conversations/{case.target.id}'),
        ('POST', '/api/conversations/unload'),
        ('POST', '/stop'),
    ]
    case.archive.assert_awaited_once()


@pytest.mark.asyncio
async def test_flag_accepts_one(delete_case, monkeypatch):
    case = delete_case
    monkeypatch.setenv('RUNTIME_DIRECT_CAPTURE_ENABLED', '1')

    assert (
        await case.sandbox.prepare_direct_workspace_capture(case.target)
        == case.runtime['runtime_id']
    )


@pytest.mark.asyncio
async def test_resume_conflict_surfaces_workspace_copy_retry_message(delete_case):
    case = delete_case
    case.runtime['status'] = 'paused'

    with pytest.raises(SandboxError) as exc:
        await resume_sandbox(
            case.target.sandbox_id,
            case.sandbox.user_context,
            case.sandbox,
            case.db_session,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == {
        'code': 'runtime_not_resumable',
        'current_status': 'paused',
        'message': 'Workspace copy is starting. Retry resume shortly.',
    }
    assert mutations(case) == [('POST', '/resume')]
