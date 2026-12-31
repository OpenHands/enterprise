import asyncio
import json
from contextlib import aclosing
from dataclasses import replace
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
    SandboxWorkspace,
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
from openhands.app_server.sandbox.remote_sandbox_service import (
    RemoteSandboxService,
    WorkspaceCopyPending,
)
from openhands.app_server.sandbox.sandbox_router import resume_sandbox
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from openhands.app_server.settings.settings_models import SandboxGroupingStrategy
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
        stop_entered=asyncio.Event(),
        lookup_entered=asyncio.Event(),
        stop_release=None,
        stop_status=200,
        resume_response=httpx.Response(
            409, json={'detail': 'Workspace copy is starting. Retry resume shortly.'}
        ),
    )
    finalized = asyncio.Event()
    finalizer_scheduled = asyncio.Event()
    finalize = router._finalize_sandbox_delete

    async def finalize_and_signal(*args, **kwargs):
        try:
            await finalize(*args, **kwargs)
        finally:
            finalized.set()

    def schedule_finalizer(*args, **kwargs):
        finalizer_scheduled.set()
        return finalize_and_signal(*args, **kwargs)

    monkeypatch.setattr(router, '_finalize_sandbox_delete', schedule_finalizer)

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
            case.lookup_entered.set()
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
            case.stop_entered.set()
            if case.stop_release is not None:
                await case.stop_release.wait()
            return httpx.Response(case.stop_status)
        if path == '/list':
            return httpx.Response(200, json={'runtimes': []})
        if path == '/resume':
            if case.resume_response.is_success:
                case.runtime['status'] = 'running'
            return case.resume_response
        if path == '/alive':
            return httpx.Response(200)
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
            if finalizer_scheduled.is_set():
                await asyncio.wait_for(finalized.wait(), timeout=10.0)

        case.add_conversation = add_conversation
        case.delete = delete
        case.info = info
        case.starts = starts
        case.sandbox = sandbox
        case.app = app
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
        ('POST', '/api/conversations/unload'),
        ('POST', '/stop'),
        ('DELETE', f'/api/conversations/{other_child.id}'),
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
@pytest.mark.parametrize('deleted_sibling', [False, True])
async def test_overlapping_sibling_uses_only_full_capture(delete_case, deleted_sibling):
    case = delete_case
    sibling = await case.add_conversation(case.target.sandbox_id)
    sibling.tags = case.target.tags.copy()
    await case.info.save_app_conversation_info(sibling)
    if deleted_sibling:
        await case.info.delete_app_conversation_info(sibling.id)
        await case.add_conversation(case.target.sandbox_id)

    await case.delete()

    assert mutations(case) == []
    case.archive.assert_not_awaited()
    assert await case.info.is_app_conversation_deleted(case.target.id)

    if not deleted_sibling:
        case.target = sibling
        await case.delete()
        assert mutations(case) == [
            ('POST', '/api/conversations/unload'),
            ('POST', '/stop'),
        ]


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
async def test_pending_shared_workspace_skips_scoped_capture(delete_case):
    case = delete_case
    await case.starts.save_app_conversation_start_task(
        AppConversationStartTask(
            created_by_user_id=case.owner_id,
            request=AppConversationStartRequest(
                sandbox_id=case.target.sandbox_id,
                source_conversation_id=case.target.id,
                sandbox_workspace=SandboxWorkspace.SAME,
            ),
        )
    )

    await case.delete()

    assert mutations(case) == []
    assert await case.info.is_app_conversation_deleted(case.target.id)


@pytest.mark.asyncio
async def test_same_workspace_start_rechecks_source_after_scoped_delete(
    delete_case, app_db_session, monkeypatch
):
    case = delete_case
    sibling = await case.add_conversation(case.target.sandbox_id)
    source = await case.info.get_app_conversation_info(case.target.id)
    task = AppConversationStartTask(
        created_by_user_id=case.owner_id,
        request=AppConversationStartRequest(
            sandbox_id=source.sandbox_id,
            source_conversation_id=source.id,
            sandbox_workspace=SandboxWorkspace.SAME,
        ),
    )
    monkeypatch.setattr(case.app, '_require_profile_spec_available', AsyncMock())
    monkeypatch.setattr(case.app, '_require_attached_sandbox_egress_group', AsyncMock())

    await case.delete()

    assert await case.info.get_app_conversation_info(sibling.id)
    assert mutations(case) == [
        ('POST', f'/api/conversations/{source.id}/interrupt'),
        ('POST', '/capture'),
    ]
    await case.starts.save_app_conversation_start_task(task)
    async with aclosing(case.app._wait_for_sandbox_start(task)) as launch:
        with pytest.raises(SandboxError) as exc:
            await anext(launch)

    assert exc.value.status_code == 409
    assert task.sandbox_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'failure', ['lookup_binding', 'degraded_lookup', 'missing_fuse', 'capture_status']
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
    elif failure == 'missing_fuse':
        case.runtime['use_fuse_mount'] = None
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

    with pytest.raises(SandboxDeleteRetryError) as exc:
        await case.delete()

    assert exc.value.status_code == 503
    assert mutations(case) == []
    assert await case.info.get_app_conversation_info(case.target.id)
    assert await case.sandbox.get_sandbox_record(case.target.sandbox_id)


@pytest.mark.asyncio
async def test_stop_failure_keeps_parent_and_child_visible(delete_case):
    case = delete_case
    child = await case.add_conversation('child-sandbox', case.target.id)
    case.stop_status = 503

    with pytest.raises(SandboxDeleteRetryError) as exc:
        await case.delete()

    assert exc.value.status_code == 503
    assert mutations(case) == [('POST', '/api/conversations/unload'), ('POST', '/stop')]
    assert await case.info.get_app_conversation_info(case.target.id)
    assert await case.info.get_app_conversation_info(child.id)


@pytest.mark.asyncio
async def test_stop_acceptance_fences_assignment_and_completes_delete(
    delete_case, async_session_maker
):
    case = delete_case
    case.stop_release = asyncio.Event()
    deletion = asyncio.create_task(case.delete())
    try:
        await asyncio.wait_for(case.stop_entered.wait(), timeout=10.0)
        assert not deletion.done()
        async with async_session_maker() as session:
            starter = replace(case.sandbox, db_session=session)
            assert not await starter.reserve_conversation_start(
                case.target.sandbox_id, session
            )
            row = await session.get(StoredConversationMetadata, str(case.target.id))
            assert row.deleted_at is None
    finally:
        case.stop_release.set()
        await deletion

    assert await case.info.is_app_conversation_deleted(case.target.id)


@pytest.mark.asyncio
async def test_grouped_start_claim_prevents_sandbox_unload(
    delete_case, async_session_maker, monkeypatch
):
    case = delete_case
    case.target.tags.clear()
    await case.info.save_app_conversation_info(case.target)
    async with async_session_maker() as session:
        sandbox = replace(case.sandbox, db_session=session)
        tasks = SQLAppConversationStartTaskService(
            session=session, user_id=case.owner_id
        )
        app = replace(
            case.app,
            sandbox_service=sandbox,
            app_conversation_start_task_service=tasks,
            sandbox_grouping_strategy=SandboxGroupingStrategy.GROUP_BY_NEWEST,
        )
        candidate = await sandbox.get_sandbox(case.target.sandbox_id)
        monkeypatch.setattr(
            app, '_find_running_sandbox_for_user', AsyncMock(return_value=candidate)
        )
        monkeypatch.setattr(app, '_require_profile_spec_available', AsyncMock())
        task = AppConversationStartTask(
            created_by_user_id=case.owner_id, request=AppConversationStartRequest()
        )
        await tasks.save_app_conversation_start_task(task)
        assert task.sandbox_id is None
        async with aclosing(app._wait_for_sandbox_start(task)) as launch:
            assigned = await anext(launch)
            assert assigned.sandbox_id == case.target.sandbox_id
            case.lookup_entered.clear()
            deletion = asyncio.create_task(case.delete())
            try:
                await asyncio.wait_for(case.lookup_entered.wait(), timeout=10.0)
                await tasks.save_app_conversation_start_task(assigned)
            finally:
                await session.rollback()
                await deletion

    assert mutations(case) == []
    assert await case.info.is_app_conversation_deleted(case.target.id)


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
async def test_legacy_resume_conflict_preserves_ordinary_error(delete_case):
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
    assert exc.value.headers is None
    assert mutations(case) == [('POST', '/resume')]


@pytest.mark.asyncio
async def test_resume_copy_hint_skips_quota_and_returns_retry_after(delete_case):
    case = delete_case
    case.runtime.update(status='paused', workspace_copy_pending=True)

    with pytest.raises(WorkspaceCopyPending) as exc:
        await resume_sandbox(
            case.target.sandbox_id,
            case.sandbox.user_context,
            case.sandbox,
            case.db_session,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == {
        'code': 'workspace_copy_pending',
        'message': 'Workspace copy is starting. Retry resume shortly.',
    }
    assert exc.value.headers == {'Retry-After': '4'}
    assert [(req.method, req.url.path) for req in case.requests] == [
        ('GET', f'/sessions/{case.target.sandbox_id}'),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('envelope', ['error', 'detail'])
async def test_resume_post_copy_conflict_returns_retry_after(delete_case, envelope):
    case = delete_case
    case.runtime['status'] = 'paused'
    detail = {
        'code': 'workspace_copy_pending',
        'message': 'Retry when the copy is ready.',
    }
    case.resume_response = httpx.Response(409, json={envelope: detail})

    with pytest.raises(WorkspaceCopyPending) as exc:
        await resume_sandbox(
            case.target.sandbox_id,
            case.sandbox.user_context,
            case.sandbox,
            case.db_session,
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == detail
    assert exc.value.headers == {'Retry-After': '4'}
    assert [(req.method, req.url.path) for req in case.requests] == [
        ('GET', f'/sessions/{case.target.sandbox_id}'),
        ('GET', '/list'),
        ('POST', '/resume'),
    ]


@pytest.mark.asyncio
async def test_app_start_retries_copy_without_an_open_transaction(
    delete_case, app_db_session, monkeypatch
):
    case = delete_case
    case.runtime.update(status='paused', workspace_copy_pending=True)
    case.resume_response = httpx.Response(200, json={'session_api_key': 'resumed-key'})
    monkeypatch.setattr(case.app, '_require_profile_spec_available', AsyncMock())
    monkeypatch.setattr(case.app, '_require_attached_sandbox_egress_group', AsyncMock())
    sleep = asyncio.sleep
    copy_waits = []

    async def finish_copy(delay):
        if delay != WorkspaceCopyPending.RETRY_SECONDS:
            await sleep(delay)
            return
        assert not case.db_session.in_transaction()
        copy_waits.append(delay)
        case.runtime['workspace_copy_pending'] = False

    monkeypatch.setattr(asyncio, 'sleep', finish_copy)
    task = AppConversationStartTask(
        created_by_user_id=case.owner_id,
        request=AppConversationStartRequest(sandbox_id=case.target.sandbox_id),
    )
    async with aclosing(case.app._wait_for_sandbox_start(task)) as launch:
        await case.starts.save_app_conversation_start_task(await anext(launch))
        with pytest.raises(StopAsyncIteration):
            await anext(launch)

    assert copy_waits == [4]
    assert mutations(case) == [('POST', '/resume')]
    assert [req.url.path for req in case.requests].count('/list') == 1


@pytest.mark.asyncio
async def test_app_start_copy_retry_respects_startup_deadline(delete_case):
    case = delete_case
    case.runtime.update(status='paused', workspace_copy_pending=True)

    with pytest.raises(WorkspaceCopyPending):
        await case.sandbox.resume_sandbox_for_start(
            case.target.sandbox_id, deadline=asyncio.get_running_loop().time() + 1.0
        )

    assert not case.db_session.in_transaction()
    assert [(req.method, req.url.path) for req in case.requests] == [
        ('GET', f'/sessions/{case.target.sandbox_id}'),
    ]
