import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, Request
from sqlalchemy import select

from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AppConversation,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    delete_app_conversation,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    SQLAppConversationStartTaskService,
)
from openhands.app_server.errors import SandboxDeleteRetryError
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_service import SandboxResumeOutcome
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import ADMIN
from server.utils.saas_app_conversation_info_injector import (
    SaasSQLAppConversationInfoService,
)
from server.workspace_capture import handoff, policy, worker
from server.workspace_capture.contract import SOURCE_WINDOW
from server.workspace_capture.handoff import WorkspaceCapture
from server.workspace_capture.inbox import Inbox
from server.workspace_capture.objects import RawStore
from storage.stored_conversation_metadata import StoredConversationMetadata

from .conftest import GRANTS_ENV, ROOT, Candidate

RUNTIME_ID = '1234567890abcdef'


@pytest.fixture
def remote(candidate: Candidate):
    auth = AsyncMock()
    auth.get_user_id.return_value = str(candidate.grant.owner_id)
    auth.get_effective_org_id.return_value = candidate.grant.owner_id
    client = AsyncMock(spec=httpx.AsyncClient)
    client.request.return_value = httpx.Response(
        200,
        request=httpx.Request('GET', 'http://runtime.test'),
        json={
            'session_id': candidate.sandbox.id,
            'runtime_id': RUNTIME_ID,
            'status': 'running',
            'use_fuse_mount': False,
            'url': 'https://agent.test',
            'session_api_key': 'test',
            'created_at': candidate.sandbox.created_at.isoformat(),
        },
    )
    client.post.return_value = httpx.Response(
        200, request=httpx.Request('POST', 'https://agent.test')
    )
    return RemoteSandboxService(
        sandbox_spec_service=Mock(),
        api_url='http://runtime.test',
        api_key='test',
        web_url=None,
        resource_factor=1,
        runtime_class=None,
        start_sandbox_timeout=30,
        max_num_sandboxes=1,
        user_context=AuthUserContext(auth),
        httpx_client=client,
        db_session=candidate.session,
    )


@pytest.fixture
def processor():
    store = Mock(spec=RawStore)
    store.staged.return_value = False
    store.publish.return_value = {
        'workspace': {'archive_sha256': 'a' * 64, 'archive_generation': '57'},
        'source': {'captured_at': '2026-12-24T10:42:15+00:00'},
    }
    return worker.Worker(Mock(spec=Inbox), store)


async def _delete(candidate, remote):
    session = candidate.session
    info = SaasSQLAppConversationInfoService(session, remote.user_context)
    app = LiveStatusAppConversationService(
        user_context=remote.user_context,
        app_conversation_info_service=info,
        app_conversation_start_task_service=SQLAppConversationStartTaskService(session),
        event_callback_service=Mock(),
        event_service=Mock(),
        sandbox_service=remote,
        sandbox_spec_service=Mock(),
        jwt_service=Mock(),
        pending_message_service=Mock(),
        sandbox_startup_timeout=30,
        sandbox_startup_poll_frequency=1,
        max_num_conversations_per_sandbox=5,
        httpx_client=remote.httpx_client,
        web_url=None,
        openhands_provider_base_url=None,
        access_token_hard_timeout=None,
        init_git_in_empty_workspace=False,
    )
    conversation = await info.get_app_conversation_info(candidate.id)
    app.get_app_conversation = AsyncMock(
        return_value=AppConversation(
            **conversation.model_dump(),
            sandbox_status=SandboxStatus.RUNNING,
            session_api_key='test',
        )
    )
    app._delete_from_agent_server = AsyncMock()
    request = Request({'type': 'http'})
    await delete_app_conversation(
        request, str(candidate.id), app, info, remote, session, remote.httpx_client
    )
    app._delete_from_agent_server.assert_not_awaited()
    remote.httpx_client.request.assert_not_awaited()
    assert not getattr(request.state, 'db_session_keep_open', False)
    assert await info.get_app_conversation_info(candidate.id) is None
    row = await handoff.get_delete(session, candidate.id)
    assert row.status == handoff.WAITING
    return row


async def test_task_write_failure_rolls_back_delete_and_handoff(
    candidate, remote, monkeypatch, async_session_maker
):
    cid = candidate.id
    update = AsyncMock(side_effect=RuntimeError('Cannot update start tasks'))
    monkeypatch.setattr(
        SQLAppConversationStartTaskService,
        'delete_app_conversation_start_tasks',
        update,
    )
    with pytest.raises(HTTPException) as error:
        await _delete(candidate, remote)
    assert error.value.status_code == 503
    update.assert_awaited_once_with(cid)
    await candidate.session.commit()
    async with async_session_maker() as other:
        assert await handoff.get_delete(other, cid) is None
        assert (
            await other.get(StoredConversationMetadata, str(cid))
        ).deleted_at is None
    remote.httpx_client.request.assert_not_awaited()


async def test_transactional_route_and_retry_after_disconnect(
    candidate, remote, processor, async_session_maker
):
    row = await _delete(candidate, remote)
    async with async_session_maker() as other:
        claimed = await worker.claim(other)
        assert claimed.conversation_id == row.conversation_id
        assert await worker.claim(candidate.session) is None
        claimed.next_attempt_at = datetime.now(UTC)
        await other.commit()
    assert await worker.claim(candidate.session) is row
    with pytest.raises(SandboxDeleteRetryError, match='pending'):
        await remote.delete_sandbox(row.sandbox_id)
    await processor.advance(row, remote)
    assert row.status == handoff.COPYING
    processor.inbox.submit.assert_called_once_with(row.capture)
    assert await handoff.needs_source(candidate.session, row.sandbox_id)
    calls = remote.httpx_client.request.call_args_list
    assert [c.args[1] for c in calls if c.args[0] == 'POST'] == [
        'http://runtime.test/pause'
    ]

    processor.store.staged.return_value = True
    processor.store.publish.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await processor.advance(row, remote)
    async with async_session_maker() as other:
        saved = await handoff.get_delete(other, candidate.id)
        assert saved.status == handoff.STAGED and not saved.released
        assert await other.get(type(candidate.sandbox), row.sandbox_id) is not None
        assert await handoff.needs_source(other, row.sandbox_id)
    processor.store.publish.side_effect = None
    await processor.advance(row, remote)
    assert row.status == handoff.PUBLISHED
    assert processor.store.publish.call_count == 2
    assert [c.args[1] for c in calls if c.args[0] == 'POST'] == [
        'http://runtime.test/pause',
        'http://runtime.test/stop',
    ]


async def test_erasure_remembers_pinned_generation_after_restart(
    candidate, remote, processor, async_session_maker, monkeypatch
):
    row = await _delete(candidate, remote)
    await processor.advance(row, remote)
    processor.store.staged.return_value = True
    await processor.advance(row, remote)
    await candidate.session.commit()
    monkeypatch.setenv(GRANTS_ENV, '{}')
    async with async_session_maker() as other:
        saved = await handoff.get_delete(other, row.conversation_id)
        remote.db_session = other
        assert saved.archive_receipt['archive_generation'] == '57'
        await processor.advance(saved, remote)
        processor.store.erase.assert_called_once_with(
            row.capture, saved.archive_receipt
        )


async def test_shared_delete_interrupts_only_target(candidate, remote, processor):
    path = f'{ROOT}/{candidate.id.hex}'
    candidate.conversation.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: path}
    candidate.session.add(
        StoredConversationMetadata(
            conversation_id=str(uuid4()),
            conversation_version='V1',
            sandbox_id=candidate.sandbox.id,
            tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/{uuid4().hex}'},
        )
    )
    await candidate.session.commit()
    row = await _delete(candidate, remote)
    await processor.advance(row, remote)
    assert row.capture.workspace_path == path
    assert (
        remote.httpx_client.post.call_args.args[0]
        == f'https://agent.test/api/conversations/{candidate.id}/interrupt'
    )
    processor.store.staged.return_value = True
    await processor.advance(row, remote)
    assert row.released and row.status == handoff.PUBLISHED
    assert await candidate.session.get(type(candidate.sandbox), row.sandbox_id)
    remote.httpx_client.request.assert_awaited_once()
    assert remote.httpx_client.request.call_args.args[0] == 'GET'


async def test_rollback_and_unapproved_actor(candidate, remote, async_session_maker):
    session = candidate.session
    info = await SaasSQLAppConversationInfoService(
        session, remote.user_context
    ).get_app_conversation_info(candidate.id)
    actor = remote.user_context
    remote.user_context = ADMIN
    assert not await handoff.enqueue(session, remote, info)
    remote.user_context = actor
    assert await handoff.enqueue(session, remote, info)
    assert await handoff.enqueue(session, remote, info)
    assert len((await session.scalars(select(WorkspaceCapture))).all()) == 1
    async with async_session_maker() as other:
        assert await worker.claim(other) is None
    await session.rollback()
    assert await handoff.get_delete(session, info.id) is None
    assert not await handoff.needs_source(session, info.sandbox_id)


@pytest.mark.parametrize('revoked', ['consent', 'grant', 'owner'])
async def test_revoke_cancels_and_cleans_inflight_upload(
    candidate, remote, processor, monkeypatch, revoked
):
    row = await _delete(candidate, remote)
    await processor.advance(row, remote)
    capture = row.capture
    if revoked == 'grant':
        monkeypatch.setenv(GRANTS_ENV, '{}')
    elif revoked == 'consent':
        await candidate.session.delete(candidate.privacy)
    else:
        row.owner_id = None
    await candidate.session.commit()
    await processor.advance(row, remote)
    assert row.status == worker.SWEEP
    assert row.next_attempt_at > datetime.now(UTC) + timedelta(minutes=10)
    processor.inbox.remove.assert_called_once_with(capture)
    processor.store.erase.assert_called_once_with(capture, None)
    await processor.advance(row, remote)
    await candidate.session.commit()
    assert await handoff.get_delete(candidate.session, candidate.id) is None
    assert processor.store.erase.call_count == 2
    processor.store.publish.assert_not_called()


async def test_expired_source_stays_protected_and_recovers_late_upload(
    candidate, remote, processor, caplog
):
    row = await _delete(candidate, remote)
    row.requested_at -= SOURCE_WINDOW + timedelta(seconds=1)
    row.status = handoff.COPYING
    row.runtime_id = RUNTIME_ID
    await candidate.session.commit()
    with caplog.at_level(logging.ERROR):
        await processor.advance(row, remote)
    assert 'workspace_capture.source_expired' in caplog.text
    assert row.status == worker.FAILED and not row.released
    remote.httpx_client.request.assert_not_awaited()
    processor.inbox.submit.assert_not_called()
    processor.store.publish.assert_not_called()
    processor.store.staged.return_value = True
    await processor.advance(row, remote)
    assert row.status == handoff.PUBLISHED


async def test_changed_runtime_is_never_stopped(candidate, remote, processor):
    row = await _delete(candidate, remote)
    row.status = handoff.STAGED
    row.runtime_id = 'replacement'
    await processor.advance(row, remote)
    assert row.released
    assert row.status == handoff.PUBLISHED
    assert all(c.args[0] == 'GET' for c in remote.httpx_client.request.call_args_list)


async def test_removing_grants_drains_before_source_lookup(
    candidate, remote, processor, monkeypatch
):
    row = await _delete(candidate, remote)
    monkeypatch.delenv(GRANTS_ENV)
    await processor.advance(row, remote)
    await candidate.session.commit()
    assert await handoff.get_delete(candidate.session, candidate.id) is None
    assert [
        call.args[1]
        for call in remote.httpx_client.request.call_args_list
        if call.args[0] == 'POST'
    ] == ['http://runtime.test/stop']
    processor.inbox.submit.assert_not_called()


async def test_revoked_waiting_does_not_stop_replacement(
    candidate, remote, processor, monkeypatch
):
    row = await _delete(candidate, remote)
    monkeypatch.setenv(GRANTS_ENV, '{}')
    response = remote.httpx_client.request.return_value
    remote.httpx_client.request.return_value = httpx.Response(
        200,
        request=response.request,
        json={
            **response.json(),
            'created_at': (row.requested_at + timedelta(seconds=30)).isoformat(),
        },
    )
    await processor.advance(row, remote)
    await candidate.session.commit()
    assert await handoff.get_delete(candidate.session, candidate.id) is None
    assert await candidate.session.get(type(candidate.sandbox), row.sandbox_id)
    assert all(
        call.args[0] == 'GET' for call in remote.httpx_client.request.call_args_list
    )


async def test_unknown_destination_keeps_ledger(
    candidate, remote, processor, monkeypatch
):
    row = await _delete(candidate, remote)
    await processor.advance(row, remote)
    monkeypatch.setenv(GRANTS_ENV, '{}')
    monkeypatch.setenv(
        'WORKSPACE_DELETE_CAPTURE_DESTINATION', 'gs://staging-example/moved'
    )
    with pytest.raises(ValueError, match='destination changed'):
        await processor.advance(row, remote)
    processor.store.erase.assert_not_called()
    assert await handoff.get_delete(candidate.session, candidate.id) is row


async def test_acquisition_timeout_does_not_authorize_teardown(
    candidate, remote, processor, monkeypatch
):
    row = await _delete(candidate, remote)
    row.status = handoff.COPYING
    row.runtime_id = RUNTIME_ID
    await candidate.session.commit()
    clock = Mock(wraps=datetime)
    clock.now.return_value = row.requested_at + SOURCE_WINDOW + worker.UPLOAD_GRACE
    monkeypatch.setattr(worker, 'datetime', clock)
    await processor.advance(row, remote)
    assert not row.released and row.status == worker.FAILED
    assert await handoff.needs_source(candidate.session, row.sandbox_id)
    remote.httpx_client.request.assert_not_awaited()
    processor.inbox.remove.assert_called_once_with(row.capture)
    processor.store.publish.assert_not_called()


@pytest.mark.parametrize('operation', ['inbox', 'stage', 'destination'])
async def test_lost_storage_preserves_source_until_authorization_expires(
    candidate, remote, processor, monkeypatch, operation
):
    row = await _delete(candidate, remote)
    row.status = handoff.COPYING
    row.runtime_id = RUNTIME_ID
    row.requested_at -= SOURCE_WINDOW + worker.UPLOAD_GRACE
    await candidate.session.commit()
    if operation == 'destination':
        monkeypatch.setenv(
            'WORKSPACE_DELETE_CAPTURE_DESTINATION', 'gs://staging-example/moved'
        )
    elif operation == 'inbox':
        processor.inbox.remove.side_effect = TimeoutError
    else:
        processor.store.staged.side_effect = TimeoutError
    with pytest.raises(ValueError if operation == 'destination' else TimeoutError):
        await processor.advance(row, remote)
    assert not row.released
    assert (
        await candidate.session.get(type(candidate.sandbox), row.sandbox_id) is not None
    )
    assert await handoff.get_delete(candidate.session, row.conversation_id) is row
    monkeypatch.setenv(GRANTS_ENV, '{}')
    if operation == 'stage':
        await processor.advance(row, remote)
    else:
        with pytest.raises(ValueError if operation == 'destination' else TimeoutError):
            await processor.advance(row, remote)
    assert row.released
    assert await candidate.session.get(type(candidate.sandbox), row.sandbox_id) is None


async def test_inbox_conflict_does_not_skip_erasure(
    candidate, remote, processor, monkeypatch
):
    row = await _delete(candidate, remote)
    await processor.advance(row, remote)
    monkeypatch.setenv(GRANTS_ENV, '{}')
    processor.inbox.remove.side_effect = ValueError('Conflict')
    with pytest.raises(ValueError, match='Conflict'):
        await processor.advance(row, remote)
    processor.store.erase.assert_called_once_with(row.capture, None)
    assert row.status == handoff.ERASING and row.released
    processor.inbox.remove.side_effect = None
    await processor.advance(row, remote)
    assert row.status == worker.SWEEP


async def test_pause_mismatch_preserves_replacement_key(candidate, remote):
    candidate.sandbox.session_api_key_hash = 'replacement-hash'
    with pytest.raises(SandboxDeleteRetryError, match='changed'):
        await remote.pause_sandbox(candidate.sandbox.id, expected_runtime_id='other')
    assert candidate.sandbox.session_api_key_hash == 'replacement-hash'


@pytest.fixture
def paused_runtime(candidate, remote, monkeypatch):
    grant = candidate.grant
    monkeypatch.setenv(
        GRANTS_ENV,
        json.dumps(
            {
                candidate.id.hex: {
                    'owner_id': str(grant.owner_id),
                    'sandbox_id': grant.sandbox_id,
                    'expires_at': grant.expires_at.isoformat(),
                    'pause': True,
                }
            }
        ),
    )
    runtime = {
        **remote.httpx_client.request.return_value.json(),
        'status': 'paused',
        'pod_status': 'not found',
        'last_state_change': (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    }
    monkeypatch.setattr(
        remote,
        '_get_runtimes_batch',
        AsyncMock(return_value={grant.sandbox_id: runtime}),
    )
    monkeypatch.setattr(remote, '_get_runtime', AsyncMock(return_value=runtime))
    return runtime


async def _paused(candidate, remote):
    await worker.discover_pauses(remote, policy.pause_grants())
    rows = (
        await candidate.session.scalars(
            select(WorkspaceCapture)
            .where(WorkspaceCapture.paused_at.is_not(None))
            .order_by(WorkspaceCapture.paused_at)
        )
    ).all()
    return rows


async def test_pause_opt_in_and_repeated_discovery(
    candidate, remote, processor, paused_runtime, monkeypatch
):
    (row,) = await _paused(candidate, remote)
    assert list(await _paused(candidate, remote)) == [row]
    assert not await handoff.has_handoff(
        candidate.session, candidate.id, candidate.sandbox.id
    )
    assert not await handoff.pending_release(candidate.session, candidate.sandbox.id)
    assert not await handoff.needs_source(candidate.session, candidate.sandbox.id)
    await processor.advance(row, remote)
    processor.inbox.submit.assert_called_once_with(row.capture)
    processor.store.staged.return_value = True
    await processor.advance(row, remote)
    assert row.status == handoff.PUBLISHED
    assert await candidate.session.get(type(candidate.sandbox), row.sandbox_id)
    remote.httpx_client.request.assert_not_awaited()
    remote.httpx_client.post.assert_not_awaited()
    paused_runtime['last_state_change'] = datetime.now(UTC).isoformat()
    first, second = await _paused(candidate, remote)
    assert first.key == row.key and second.key != row.key
    monkeypatch.setenv(GRANTS_ENV, '{}')
    await processor.advance(first, remote)
    processor.store.erase.assert_called_once_with(first.capture, first.archive_receipt)
    assert first.status == worker.SWEEP
    remote.httpx_client.request.assert_not_awaited()


@pytest.mark.parametrize(
    'change',
    [
        {'status': 'running'},
        {'degraded': True},
        {'pod_status': 'ready'},
        {'pod_status': 'unknown'},
        {'pod_status': None},
        {'use_fuse_mount': True},
        {'runtime_id': None},
        {'runtime_id': 'invalid/id'},
        {'session_id': 'another'},
        {'last_state_change': None},
        {'last_state_change': 'invalid'},
        {'last_state_change': '2020-01-01T00:00:00+00:00'},
        {'last_state_change': '2080-01-01T00:00:00+00:00'},
    ],
)
async def test_invalid_or_unrelated_pause_is_ignored(
    candidate, remote, paused_runtime, change
):
    paused_runtime.update(change)
    assert not await _paused(candidate, remote)


@pytest.mark.parametrize('inflight', [True, False])
async def test_delete_joins_same_pause_only_after_publication(
    candidate, remote, processor, paused_runtime, inflight
):
    (pause,) = await _paused(candidate, remote)
    await processor.advance(pause, remote)
    if inflight:
        deletion = await _delete(candidate, remote)
        await processor.advance(deletion, remote)
        assert not deletion.released and deletion.status == handoff.WAITING
        assert await handoff.needs_source(candidate.session, pause.sandbox_id)
        remote.httpx_client.request.assert_not_awaited()
    processor.store.staged.return_value = True
    await processor.advance(pause, remote)
    assert pause.status == handoff.PUBLISHED
    if not inflight:
        deletion = await _delete(candidate, remote)
    processor.store.verified.return_value = True
    await processor.advance(deletion, remote)
    assert deletion.status == handoff.COVERED and deletion.released
    processor.store.verified.assert_called_once_with(
        pause.capture, pause.archive_receipt
    )
    processor.inbox.submit.assert_called_once_with(pause.capture)
    processor.store.publish.assert_called_once_with(pause.capture)
    assert [
        c.args[1]
        for c in remote.httpx_client.request.call_args_list
        if c.args[0] == 'POST'
    ] == ['http://runtime.test/stop']


@pytest.mark.parametrize('reason', ['repaused', 'unverified'])
async def test_delete_recaptures_changed_or_unverified_pause(
    candidate, remote, processor, paused_runtime, reason
):
    (pause,) = await _paused(candidate, remote)
    await processor.advance(pause, remote)
    processor.store.staged.return_value = True
    await processor.advance(pause, remote)
    assert pause.status == handoff.PUBLISHED
    if reason == 'repaused':
        paused_runtime['last_state_change'] = datetime.now(UTC).isoformat()
    processor.store.verified.return_value = False
    deletion = await _delete(candidate, remote)
    await processor.advance(deletion, remote)
    assert deletion.status == handoff.COPYING and not deletion.released
    assert processor.inbox.submit.call_count == 2
    assert deletion.key != pause.key
    assert processor.store.verified.call_count == int(reason == 'unverified')


async def test_stalled_pause_leaves_room_for_delete_capture(
    candidate, remote, processor, paused_runtime, monkeypatch
):
    (pause,) = await _paused(candidate, remote)
    await processor.advance(pause, remote)
    deletion = await _delete(candidate, remote)
    await processor.advance(deletion, remote)
    assert deletion.status == handoff.WAITING
    clock = Mock(wraps=datetime)
    clock.now.return_value = deletion.requested_at + SOURCE_WINDOW - worker.UPLOAD_GRACE
    monkeypatch.setattr(worker, 'datetime', clock)
    await processor.advance(deletion, remote)
    assert deletion.status == handoff.COPYING and not deletion.released
    processor.inbox.submit.assert_called_with(deletion.capture)
    assert await handoff.needs_source(candidate.session, deletion.sandbox_id)


@pytest.mark.parametrize(
    'change',
    [
        {'status': 'running'},
        {'runtime_id': 'newruntime12'},
        {'last_state_change': '2021-01-01T00:00:00+00:00'},
    ],
)
async def test_discard_pause_on_source_change(
    candidate, remote, processor, paused_runtime, change
):
    (pause,) = await _paused(candidate, remote)
    await processor.advance(pause, remote)
    paused_runtime.update(change)
    processor.store.staged.return_value = True
    await processor.advance(pause, remote)
    assert pause.status == worker.SWEEP
    processor.store.erase.assert_called_once_with(pause.capture, None)
    processor.store.publish.assert_not_called()
    remote.httpx_client.request.assert_not_awaited()


async def test_delete_only_does_not_enable_pause(candidate):
    assert not policy.pause_grants()


async def test_resume_while_pause_upload_is_pending(
    candidate, remote, processor, paused_runtime, monkeypatch
):
    (row,) = await _paused(candidate, remote)
    await processor.advance(row, remote)
    monkeypatch.setattr(remote, 'pause_old_sandboxes', AsyncMock(return_value=[]))
    outcome = await remote.resume_sandbox_with_outcome(row.sandbox_id)
    assert outcome == SandboxResumeOutcome.RESUMED
    assert remote.httpx_client.request.call_args.args[:2] == (
        'POST',
        'http://runtime.test/resume',
    )
    assert row.status == handoff.COPYING and row.released
    processor.store.publish.assert_not_called()
    processor.inbox.submit.assert_called_once_with(row.capture)


async def test_pause_retry_on_outage_and_discard_on_removal(
    candidate, remote, processor, paused_runtime
):
    (row,) = await _paused(candidate, remote)
    await processor.advance(row, remote)
    paused_runtime['degraded'] = True
    with pytest.raises(RuntimeError, match='Runtime status unavailable'):
        await processor.advance(row, remote)
    assert row.status == handoff.COPYING
    processor.store.staged.assert_not_called()
    paused_runtime.pop('degraded')
    request = httpx.Request('GET', 'http://runtime.test')
    remote._get_runtime.side_effect = [
        httpx.HTTPStatusError(
            'Lookup failed', request=request, response=httpx.Response(status)
        )
        for status in (503, 404)
    ]
    with pytest.raises(httpx.HTTPStatusError):
        await processor.advance(row, remote)
    assert row.status == handoff.COPYING
    processor.store.erase.assert_not_called()
    await processor.advance(row, remote)
    assert row.status == worker.SWEEP
    processor.store.erase.assert_called_once_with(row.capture, None)


@pytest.mark.parametrize('change', ['resume', 'revoke'])
async def test_change_during_stage_check_cancels_publication(
    candidate, remote, processor, paused_runtime, monkeypatch, change
):
    (row,) = await _paused(candidate, remote)
    await processor.advance(row, remote)

    def stage_check(capture):
        if change == 'resume':
            paused_runtime['status'] = 'running'
        else:
            monkeypatch.setenv(GRANTS_ENV, '{}')
        return True

    processor.store.staged.side_effect = stage_check
    await processor.advance(row, remote)
    assert row.status == worker.SWEEP
    processor.store.erase.assert_called_once_with(row.capture, None)
    processor.store.publish.assert_not_called()


async def test_resume_during_receipt_check_prevents_delete_release(
    candidate, remote, processor, paused_runtime
):
    (pause,) = await _paused(candidate, remote)
    await processor.advance(pause, remote)
    processor.store.staged.return_value = True
    await processor.advance(pause, remote)
    deletion = await _delete(candidate, remote)

    def verify(capture, receipt):
        paused_runtime['status'] = 'running'
        return True

    processor.store.verified.side_effect = verify
    await processor.advance(deletion, remote)
    assert deletion.status == handoff.WAITING and not deletion.released
    remote.httpx_client.request.assert_not_awaited()
    await processor.advance(deletion, remote)
    assert deletion.status == handoff.COPYING
    processor.inbox.submit.assert_called_with(deletion.capture)
