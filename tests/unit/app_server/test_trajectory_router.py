import asyncio
import json
import os
from contextlib import asynccontextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException
from google.api_core.exceptions import (
    Forbidden,
    NotFound,
    PreconditionFailed,
    ServiceUnavailable,
)
from google.auth.exceptions import RefreshError
from google.cloud import storage

from openhands.app_server import trajectory_archive
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.errors import AuthError
from openhands.app_server.event.aws_event_service import AwsEventServiceInjector
from openhands.app_server.event_callback import trajectory_router, webhook_router


@pytest.fixture(autouse=True)
def capture_enabled(monkeypatch):
    monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', 'true')


def _head_key(conversation) -> str:
    from openhands.agent_server.persistence.trajectory_batches import archive_prefix

    return f'{archive_prefix(str(conversation))}/head.json'


@pytest.mark.parametrize(
    ('value', 'enabled'),
    [('true', True), ('1', True), ('TRUE', True), ('false', False), ('', False)],
)
def test_capture_toggle_accepts_true_and_one(monkeypatch, value, enabled):
    monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', value)
    assert trajectory_archive.trajectory_capture_enabled() is enabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('sandbox_id', 'owner', 'expected'),
    [
        ('sandbox', 'owner', 'accepted'),
        ('other', 'owner', 401),
        ('sandbox', 'x', 401),
        ('sandbox', 'owner', 503),
    ],
)
async def test_receiver_binds_the_conversation_to_its_sandbox(
    sandbox_id, owner, expected, monkeypatch
):
    conversation = uuid4()
    stored = AppConversationInfo(
        id=conversation, sandbox_id='sandbox', created_by_user_id='owner'
    )

    @asynccontextmanager
    async def info_service(_state):
        async def get_app_conversation_info(conversation_id):
            assert conversation_id == conversation
            return None if expected == 503 else stored

        yield SimpleNamespace(get_app_conversation_info=get_app_conversation_info)

    monkeypatch.setattr(
        webhook_router, 'get_app_conversation_info_service', info_service
    )
    sandbox = SimpleNamespace(id=sandbox_id, created_by_user_id=owner)

    if expected == 'accepted':
        info = await trajectory_router.capture_conversation(conversation, sandbox)
        assert info is stored
    elif expected == 503:
        with pytest.raises(HTTPException) as missing:
            await trajectory_router.capture_conversation(conversation, sandbox)
        assert missing.value.status_code == 503
        assert missing.value.headers['Retry-After'] == '2'
    else:
        with pytest.raises(AuthError):
            await trajectory_router.capture_conversation(conversation, sandbox)


@pytest.mark.asyncio
async def test_rotated_sandbox_key_is_denied_by_receiver(monkeypatch):
    @asynccontextmanager
    async def sandbox_service(_state):
        async def lookup(key):
            assert key == 'retired-key'
            return None

        yield SimpleNamespace(get_sandbox_record_by_session_api_key=lookup)

    monkeypatch.setattr(webhook_router, 'get_sandbox_service', sandbox_service)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get(
            f'/webhooks/trajectories/{uuid4()}/{uuid4()}/journal',
            headers={'X-Session-API-Key': 'retired-key'},
        )
    assert response.status_code == 401
    assert response.json()['detail'] == 'Invalid session API key'
    assert trajectory_router.TRAJECTORY_ERROR_HEADER not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', ['true', 'false'])
@pytest.mark.parametrize(
    ('method', 'suffix'),
    [('POST', 'journal?first=1'), ('PUT', 'journal/fragments/' + 'a' * 64)],
)
async def test_trajectory_writes_require_a_sandbox_session_key(
    method, suffix, enabled, monkeypatch
):
    monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', enabled)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.request(
            method,
            f'/webhooks/trajectories/{uuid4()}/{uuid4()}/{suffix}',
            headers={'Authorization': 'Bearer test-service-account-key'},
        )
    assert response.status_code == 401
    assert response.json()['detail'] == 'X-Session-API-Key header is required'
    assert trajectory_router.TRAJECTORY_ERROR_HEADER not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('enabled', 'lookup', 'status', 'marker'),
    [
        ('false', 'owned', 404, 'capture-disabled'),
        ('true', 'unsupported_store', 404, 'capture-disabled'),
        ('true', 'missing_owner', 404, None),
        ('true', 'missing_conversation', 503, None),
        ('true', 'wrong_sandbox', 401, None),
    ],
)
async def test_disabled_capture_is_marked_for_the_sender(
    enabled, lookup, status, marker, monkeypatch
):
    if lookup == 'unsupported_store':
        pytest.importorskip('openhands.agent_server.persistence.trajectory_batches')
    monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', enabled)
    monkeypatch.setattr(
        trajectory_router,
        'get_global_config',
        lambda: SimpleNamespace(event=SimpleNamespace()),
    )
    conversation = uuid4()
    sandbox = SimpleNamespace(id='sandbox', created_by_user_id='owner')
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.valid_sandbox] = lambda: sandbox
    lookups = []

    async def lookup_conversation(conversation_id, current_sandbox, *, allow_missing):
        assert conversation_id == conversation and current_sandbox is sandbox
        assert not allow_missing
        lookups.append(conversation_id)
        if lookup == 'missing_conversation':
            raise HTTPException(404)
        if lookup == 'wrong_sandbox':
            raise AuthError()
        return AppConversationInfo(
            id=conversation_id,
            sandbox_id=sandbox.id,
            created_by_user_id=None if lookup == 'missing_owner' else 'owner',
        )

    monkeypatch.setattr(trajectory_router, 'sandbox_conversation', lookup_conversation)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.post(
            f'/webhooks/trajectories/{conversation}/{uuid4()}/journal?first=1'
        )

    assert response.status_code == status
    assert response.headers.get(trajectory_router.TRAJECTORY_ERROR_HEADER) == marker
    assert lookups == ([] if enabled == 'false' else [conversation])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('failure', 'detail', 'warning'),
    [
        (
            Forbidden('private backend detail'),
            'Trajectory archive storage access denied',
            'Check backend credentials and permissions.',
        ),
        (
            ClientError(
                {
                    'Error': {
                        'Code': 'AccessDenied',
                        'Message': 'private backend detail',
                    },
                    'ResponseMetadata': {'HTTPStatusCode': 403},
                },
                'HeadObject',
            ),
            'Trajectory archive storage access denied',
            'Check backend credentials and permissions.',
        ),
        (
            RefreshError('private backend detail'),
            'Trajectory archive storage credentials unavailable',
            'Trajectory archive storage credential refresh failed.',
        ),
        (
            ServiceUnavailable('private backend detail'),
            'Trajectory archive is unavailable',
            None,
        ),
    ],
)
async def test_watermark_reports_storage_access_denial_safely(
    failure, detail, warning, monkeypatch, caplog
):
    pytest.importorskip('openhands.agent_server.persistence.trajectory_batches')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info

    def fail_storage(*_args):
        raise failure

    monkeypatch.setattr(trajectory_router, '_configured_store', fail_storage)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get(
            f'/webhooks/trajectories/{info.id}/{uuid4()}/journal'
        )

    assert response.status_code == 503
    assert response.headers['Retry-After'] == '2'
    assert response.json()['detail'] == detail
    diagnostics = [
        record.message
        for record in caplog.records
        if record.name == trajectory_router.__name__
    ]
    assert bool(diagnostics) is bool(warning)
    if warning:
        assert warning in diagnostics[0]
    assert 'private backend detail' not in caplog.text


@pytest.mark.asyncio
async def test_cached_s3_probe_denial_preserves_the_receiver_response(
    monkeypatch, caplog
):
    pytest.importorskip('openhands.agent_server.persistence.trajectory_batches')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    event = AwsEventServiceInjector(bucket_name='private-bucket')
    monkeypatch.setattr(
        trajectory_router, 'get_global_config', lambda: SimpleNamespace(event=event)
    )
    monkeypatch.setattr(trajectory_archive, 'monotonic', lambda: 100)
    s3 = Mock()
    s3.put_object.side_effect = ClientError(
        {
            'Error': {'Code': 'AccessDenied', 'Message': 'private backend detail'},
            'ResponseMetadata': {'HTTPStatusCode': 403},
        },
        'PutObject',
    )
    monkeypatch.setattr(trajectory_router, '_get_shared_s3_client', lambda _: s3)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        for _ in range(2):
            response = await client.get(
                f'/webhooks/trajectories/{info.id}/{uuid4()}/journal'
            )
            assert response.status_code == 503
            assert response.headers['Retry-After'] == '2'
            assert (
                response.json()['detail'] == 'Trajectory archive storage access denied'
            )
    assert s3.put_object.call_count == 1
    assert caplog.text.count('Check backend credentials and permissions.') == 2
    assert 'private backend detail' not in caplog.text
    assert 'private-bucket' not in caplog.text


@pytest.mark.asyncio
async def test_unsupported_s3_write_retry_after_tracks_probe_cooldown(
    monkeypatch, caplog
):
    pytest.importorskip('openhands.agent_server.persistence.trajectory_batches')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    event = AwsEventServiceInjector(bucket_name='private-bucket')
    monkeypatch.setattr(
        trajectory_router, 'get_global_config', lambda: SimpleNamespace(event=event)
    )
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(trajectory_archive, 'monotonic', clock)
    s3 = Mock()
    monkeypatch.setattr(trajectory_router, '_get_shared_s3_client', lambda _: s3)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    root = f'/webhooks/trajectories/{info.id}/{uuid4()}'
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        responses = await asyncio.gather(
            client.get(f'{root}/journal'),
            client.post(f'{root}/journal?first=1'),
            client.put(f'{root}/journal/fragments/' + 'a' * 64),
        )
        assert [(r.status_code, r.headers.get('Retry-After')) for r in responses] == [
            (503, '60')
        ] * 3
        assert s3.put_object.call_count == 2
        for now, expected, probe_writes in [
            (100.1, '60', 2),
            (121.25, '39', 2),
            (159.9, '1', 2),
            (160.0, '60', 4),
        ]:
            clock.return_value = now
            response = await client.get(f'{root}/journal')
            assert response.status_code == 503
            assert response.headers['Retry-After'] == expected
            assert s3.put_object.call_count == probe_writes
    assert caplog.text.count('The backend ignored a write precondition.') == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('failed_write', ['put', 'advance'])
async def test_sdk_drains_into_cloud_with_existing_auth_scope(
    tmp_path, monkeypatch, failed_write
):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    publisher = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_webhook'
    )
    journal_type = pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    conversation = uuid4()
    journal = journal_type.Journal(tmp_path / 'spool', str(conversation))
    run = uuid4().hex
    store = archive.DirectoryStore(tmp_path / 'gcs')
    lineage = archive.DirectoryStore(tmp_path / 'lineage')
    app = FastAPI()
    app.include_router(trajectory_router.router)
    sandbox = SimpleNamespace(id='sandbox', created_by_user_id='test-user')
    app.dependency_overrides[trajectory_router.valid_sandbox] = lambda: sandbox

    async def load_conversation(conversation_id, sandbox_record, *, allow_missing):
        assert sandbox_record is sandbox
        assert not allow_missing
        return AppConversationInfo(
            id=conversation_id, sandbox_id=sandbox.id, created_by_user_id='test-user'
        )

    monkeypatch.setattr(trajectory_router, 'sandbox_conversation', load_conversation)
    monkeypatch.setattr(
        trajectory_router,
        '_configured_store',
        lambda prefix: lineage if prefix.endswith('/lineage') else store,
    )
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(trajectory_router, '_archive_slots', slots)
    root = f'/webhooks/trajectories/{conversation}/{journal.instance_id}'

    class LoseFirstReply(httpx.ASGITransport):
        lost = False
        fragment_requests = 0
        interrupt_fragments = False
        lose_fragment = False

        async def handle_async_request(self, request):
            if request.method == 'PUT' and self.interrupt_fragments:
                self.fragment_requests += 1
                if self.fragment_requests == 2:
                    raise httpx.ReadError('fragment upload interrupted')
            lose_fragment = (
                self.lose_fragment and request.url.params.get('fragmented') == 'true'
            )
            if lose_fragment:
                self.lose_fragment = False
                first = json.loads(request.content)['fragments'][0]
                (store.root / first['key']).unlink()
            response = await super().handle_async_request(request)
            if lose_fragment:
                assert response.status_code == 503
                assert response.headers['Retry-After'] == '2'
            if (
                not self.lost
                and request.method == 'POST'
                and response.status_code == 200
            ):
                self.lost = True
                raise httpx.ReadError('acknowledgment was lost')
            return response

    transport = LoseFirstReply(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', 'false')
        disabled = await client.get(f'{root}/journal')
        assert disabled.status_code == 404
        assert publisher.capture_disabled(disabled)
        monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', 'true')
        async with slots:
            busy = await client.get(f'{root}/journal')
        assert busy.status_code == 503
        assert busy.headers['Retry-After'] == '2'
        journal.append('run_start', {}, run_id=run)

        def fail_write(*_args, **_kwargs):
            raise ServiceUnavailable('simulated GCS outage')

        with monkeypatch.context() as fault:
            fault.setattr(store, failed_write, fail_write)
            with pytest.raises(httpx.HTTPStatusError) as failure:
                await publisher._drain(client, f'{root}/journal', journal)
        assert failure.value.response.status_code == 503
        assert failure.value.response.headers['Retry-After'] == '2'
        assert (await client.get(f'{root}/journal')).json() == {'acked_through': 0}
        with pytest.raises(httpx.ReadError):
            await publisher._drain(client, f'{root}/journal', journal, after=0)
        journal.append('run_end', {'status': 'finished'}, run_id=run)
        await publisher._drain(client, f'{root}/journal', journal, after=0)
        assert (await client.get(f'{root}/journal')).json() == {'acked_through': 2}
        response = await client.post(f'{root}/journal?first=4', content=b'{}\n')
        assert response.status_code == 409
        if failed_write == 'advance':
            large = 'data' * (2**20 + 10)
            journal.append('test_record', {}, payloads=(large,))
            journal.append('test_record', {}, payloads=('tail',))
            transport.interrupt_fragments = True
            with pytest.raises(httpx.ReadError, match='fragment upload interrupted'):
                await publisher._drain(client, f'{root}/journal', journal, after=2)
            assert (await client.get(f'{root}/journal')).json() == {'acked_through': 2}
            transport.interrupt_fragments = False
            stream = publisher._Stream(f'{root}/journal', journal, after=2)
            transport.lose_fragment = True
            await stream.flush(client, 0)
            assert not stream.stopped and not stream.caught_up
            assert (await client.get(f'{root}/journal')).json() == {'acked_through': 2}
            await stream.flush(client, stream.retry_at)
            assert stream.caught_up and stream.after == 4

    head = store.head(_head_key(conversation))
    assert head is not None
    seal = archive.read_seal(store, archive.ObjectRef.model_validate_json(head.data))
    assert seal.runs == {run: 'finished'}
    if failed_write == 'advance':
        records = list(archive.read_segments(store, seal))
        assert records[-2].payloads == (large,)
        assert records[-1].payloads == ('tail',)


@pytest.mark.asyncio
async def test_receiver_keeps_capture_lineage_across_replacement_and_replay(
    tmp_path, monkeypatch
):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    publisher = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_webhook'
    )
    batches = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_batches'
    )
    journal_type = pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='owner'
    )
    conversation = str(info.id)
    original = journal_type.Journal(tmp_path / 'original', conversation)
    original.append('test_record', {'value': 1})
    original.append('test_record', {'value': 2})
    replacement = journal_type.Journal(tmp_path / 'replacement', conversation)
    replacement.append('test_record', {'value': 'unrelated previous record'})
    replacement.append('test_record', {'value': 'unrelated last record'})
    replacement.append('test_record', {'value': 'would be spliced'})
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    monkeypatch.setattr(
        trajectory_router,
        '_configured_store',
        lambda prefix: archive.DirectoryStore(tmp_path / 'archive' / prefix),
    )
    root = f'/webhooks/trajectories/{info.id}'
    original_url = f'{root}/{original.instance_id}/journal'
    replacement_url = f'{root}/{replacement.instance_id}/journal'

    class LoseSecondAck(httpx.ASGITransport):
        lost = False

        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            if request.url.params.get('first') == '2' and not self.lost:
                self.lost = True
                assert response.status_code == 200
                raise httpx.ReadError('acknowledgment was lost')
            return response

    async with httpx.AsyncClient(
        transport=LoseSecondAck(app=app), base_url='http://test'
    ) as client:
        store = trajectory_router._store(info, UUID(original.instance_id))
        initial, _ = publisher.batch_after(original, 0)
        first_record = initial.splitlines(keepends=True)[0]
        claimed = await client.post(
            original_url, params={'first': 1}, content=first_record
        )
        assert claimed.json() == {'acked_through': 1}
        assert (await client.get(replacement_url)).status_code == 409
        with monkeypatch.context() as boundaries:
            boundaries.setattr(batches, 'MAX_BATCH_RECORDS', 1)
            with pytest.raises(httpx.ReadError, match='acknowledgment was lost'):
                await publisher._drain(client, original_url, original)
        head_key = _head_key(conversation)
        head = store.head(head_key)
        assert head is not None
        assert (await client.get(replacement_url)).status_code == 409
        new_data, _ = publisher.batch_after(replacement, 0)
        rejected = await client.post(
            replacement_url, params={'first': 1}, content=new_data
        )
        assert rejected.status_code == 409
        with pytest.raises(ValueError, match='prefix conflicts'):
            await publisher._drain(client, original_url, replacement)
        splice, _ = publisher.batch_after(replacement, 2)
        assert (
            await client.post(original_url, params={'first': 3}, content=splice)
        ).status_code == 409
        assert store.head(head_key) == head

        resumed = journal_type.Journal(tmp_path / 'original', conversation)
        resumed.append('test_record', {'value': 3})
        assert await publisher._drain(client, original_url, resumed, after=0) == (
            3,
            True,
        )
        assert await publisher._drain(client, original_url, resumed) == (3, True)
        final_head = store.head(head_key)
        assert final_head is not None
        seal = archive.read_seal(
            store, archive.ObjectRef.model_validate_json(final_head.data)
        )
        assert [
            item.record.data['value'] for item in archive.read_segments(store, seal)
        ] == [
            1,
            2,
            3,
        ]


@pytest.mark.asyncio
async def test_s3_watermark_distinguishes_a_missing_bucket_from_an_empty_archive(
    monkeypatch,
):
    pytest.importorskip('openhands.agent_server.persistence.trajectory_batches')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    event = AwsEventServiceInjector(
        bucket_name='tenant-minio', endpoint_url='http://configured-minio:9000'
    )
    monkeypatch.setattr(
        trajectory_router, 'get_global_config', lambda: SimpleNamespace(event=event)
    )
    s3 = Mock()

    def conditional_write(**kwargs):
        if kwargs.get('IfMatch') or conditional_write.seeded:
            raise ClientError(
                {
                    'Error': {'Code': 'PreconditionFailed'},
                    'ResponseMetadata': {'HTTPStatusCode': 412},
                },
                'PutObject',
            )
        conditional_write.seeded = True

    conditional_write.seeded = False
    s3.put_object.side_effect = conditional_write
    s3_client = Mock(return_value=s3)
    monkeypatch.setattr(trajectory_router, '_get_shared_s3_client', s3_client)
    gcs_client = Mock(side_effect=AssertionError('S3 configuration used GCS'))
    monkeypatch.setattr(trajectory_router, 'get_gcs_archive_client', gcs_client)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    root = f'/webhooks/trajectories/{info.id}/{uuid4()}/journal'

    def missing(code):
        return ClientError(
            {'Error': {'Code': code}, 'ResponseMetadata': {'HTTPStatusCode': 404}},
            'GetObject',
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        s3.get_object.side_effect = missing('NoSuchBucket')
        unavailable = await client.get(root)
        assert unavailable.status_code == 503
        assert unavailable.headers['Retry-After'] == '2'
        s3.get_object.side_effect = missing('NoSuchKey')
        assert (await client.get(root)).json() == {'acked_through': 0}
        assert s3.get_object.call_args.kwargs['Bucket'] == 'tenant-minio'
    s3_client.assert_called_with('http://configured-minio:9000')
    gcs_client.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_first_batch_retries_to_same_watermark(tmp_path, monkeypatch):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    batches = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_batches'
    )
    journal_type = pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    staged = Event()
    resume = Event()

    class PausedStore(archive.DirectoryStore):
        def put(self, key, data):
            ref = super().put(key, data)
            if '/seals/' in key and not staged.is_set():
                staged.set()
                assert resume.wait(15)
            return ref

    store = PausedStore(tmp_path / 'archive')
    monkeypatch.setattr(trajectory_router, '_configured_store', lambda prefix: store)
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    journal = journal_type.Journal(tmp_path / 'spool', str(info.id))
    journal.append('test_record', {'sequence': 1})
    body, through = batches.batch_after(journal, 0)
    assert through == 1
    stream = f'/webhooks/trajectories/{info.id}/{journal.instance_id}/journal'

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        pending = asyncio.create_task(
            client.post(stream, params={'first': 1}, content=body)
        )
        try:
            assert await asyncio.to_thread(staged.wait, 15)
            winner = await client.post(stream, params={'first': 1}, content=body)
        finally:
            resume.set()
            racing = await pending

        assert winner.status_code == 200
        assert racing.status_code in (200, 503)
        if racing.status_code == 503:
            assert racing.headers['Retry-After'] == '2'
            racing = await client.post(stream, params={'first': 1}, content=body)
        assert racing.status_code == 200
        expected = {'acked_through': 1}
        assert racing.json() == winner.json() == expected
        assert (await client.get(stream)).json() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('head_survives', [True, False])
async def test_watermark_rechecks_a_gcs_head_after_its_generation_disappears(
    monkeypatch, tmp_path, head_survives
):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    batches = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_batches'
    )
    journal_type = pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    local = archive.DirectoryStore(tmp_path / 'archive')
    journal = journal_type.Journal(tmp_path / 'spool', str(info.id))
    for after in range(2):
        journal.append('test_record', {'index': after})
        data, _ = batches.batch_after(journal, after)
        batches.commit_batch(local, str(info.id), after + 1, data)
    head_key = _head_key(info.id)
    verified = local.head(head_key)
    through, checksum = batches.archive_checkpoint(local, str(info.id))
    bucket = Mock(spec=storage.Bucket)
    old_meta, old_data = Mock(generation=17), Mock()
    old_data.download_as_bytes.side_effect = NotFound('old generation disappeared')
    new_meta, new_data = Mock(generation=18), Mock()
    new_data.download_as_bytes.return_value = verified.data
    if not head_survives:
        new_meta.reload.side_effect = NotFound('head disappeared')
        bucket.list_blobs.return_value = []
    bucket.blob.side_effect = [old_meta, old_data, new_meta, new_data]
    cloud = trajectory_archive.GoogleCloudArchive(bucket, 'capture')
    local_head = local.head

    def head(key):
        if key == head_key:
            return cloud.head(key)
        if not head_survives and key.endswith('/published.json'):
            return None
        return local_head(key)

    monkeypatch.setattr(local, 'head', head)
    monkeypatch.setattr(trajectory_router, '_configured_store', lambda prefix: local)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get(
            f'/webhooks/trajectories/{info.id}/{uuid4()}/journal',
            params={'prefix': 'true'},
        )
    old_meta.reload.assert_called_once()
    new_meta.reload.assert_called_once()
    if head_survives:
        assert response.status_code == 200
        assert response.json() == {'acked_through': through, 'prefix_sha256': checksum}
        new_data.download_as_bytes.assert_called_once()
    else:
        assert response.status_code == 503
        assert 'acked_through' not in response.json()
        new_data.download_as_bytes.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('provider_error', 'post_status'), [(NotFound, 503), (PreconditionFailed, 409)]
)
async def test_gcs_pin_failure_distinguishes_missing_and_conflicting_revisions(
    monkeypatch, tmp_path, provider_error, post_status
):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    batches = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_batches'
    )
    journal_type = pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    local = archive.DirectoryStore(tmp_path / 'archive')
    journal = journal_type.Journal(tmp_path / 'spool', str(info.id))
    journal.append('test_record', {'index': 1})
    data, _ = batches.batch_after(journal, 0)
    batches.commit_batch(local, str(info.id), 1, data)
    _, checksum = batches.archive_checkpoint(local, str(info.id))
    head_key = _head_key(info.id)
    head = local.head(head_key)

    bucket = Mock(spec=storage.Bucket, client=MagicMock())
    cloud = trajectory_archive.GoogleCloudArchive(bucket, 'capture')
    bucket.blob.return_value.reload.side_effect = provider_error('pinned failure')

    def check_pins(refs):
        cloud.check_pins(ref.model_copy(update={'generation': '17'}) for ref in refs)

    monkeypatch.setattr(local, 'check_pins', check_pins, raising=False)
    monkeypatch.setattr(trajectory_router, '_configured_store', lambda prefix: local)
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    stream = f'/webhooks/trajectories/{info.id}/{uuid4()}/journal'
    journal.append('test_record', {'index': 2})
    tail, _ = batches.batch_after(journal, 1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        read = await client.get(stream)
        written = await client.post(
            stream, params={'first': 2, 'prefix_sha256': checksum}, content=tail
        )
    assert read.status_code == 503
    assert written.status_code == post_status
    assert 'acked_through' not in read.json()
    assert 'acked_through' not in written.json()
    assert local.head(head_key) == head


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('versioned', 'missing_object'),
    [(False, 'segment'), (True, 'segment'), (True, 'seal')],
)
async def test_sdk_upload_and_verified_read_through_minio(
    tmp_path, monkeypatch, versioned, missing_object
):
    endpoint = os.environ.get('TEST_TRAJECTORY_S3_ENDPOINT')
    if not endpoint:
        pytest.skip('Set TEST_TRAJECTORY_S3_ENDPOINT to use a disposable MinIO server')
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    publisher = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_webhook'
    )
    journal_type = pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    info = AppConversationInfo(
        id=uuid4(), sandbox_id='sandbox', created_by_user_id='test-user'
    )
    bucket = f'trajectory-test-{uuid4().hex}'
    now = Mock(return_value=100)
    monkeypatch.setattr(trajectory_archive, 'monotonic', now)
    event = AwsEventServiceInjector(bucket_name=bucket, endpoint_url=endpoint)
    monkeypatch.setattr(
        trajectory_router, 'get_global_config', lambda: SimpleNamespace(event=event)
    )
    monkeypatch.setattr(
        trajectory_router,
        'get_gcs_archive_client',
        Mock(side_effect=AssertionError('S3 configuration used GCS')),
    )
    app = FastAPI()
    app.include_router(trajectory_router.router)
    app.dependency_overrides[trajectory_router.capture_conversation] = lambda: info
    journal = journal_type.Journal(tmp_path / 'spool', str(info.id))
    capture = journal.instance_id
    stream = f'/webhooks/trajectories/{info.id}/{capture}/journal'
    run = uuid4().hex

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        assert (await client.get(stream)).status_code == 503
        s3 = trajectory_router._get_shared_s3_client(endpoint)
        s3.create_bucket(Bucket=bucket)
        if versioned:
            s3.put_bucket_versioning(
                Bucket=bucket, VersioningConfiguration={'Status': 'Enabled'}
            )
        assert (await client.get(stream)).status_code == 503
        now.return_value += trajectory_archive._S3_PROBE_ERROR_TTL
        assert (await client.get(stream)).json() == {'acked_through': 0}
        journal.append('run_start', {}, run_id=run)
        assert await publisher._drain(client, stream, journal) == (1, True)
        first, _ = publisher.batch_after(journal, 0)
        duplicate = await client.post(stream, params={'first': 1}, content=first)
        assert duplicate.json() == {'acked_through': 1}
        journal.append('run_end', {'status': 'finished'}, run_id=run)
        assert await publisher._drain(client, stream, journal) == (2, True)
        assert await publisher._drain(client, stream, journal) == (2, True)

        conversation_root = f'users/test-user/trajectories/{info.id.hex}'
        with s3.get_object(
            Bucket=bucket, Key=f'{conversation_root}/lineage/capture.json'
        )['Body'] as claim:
            assert json.loads(claim.read()) == {'capture_id': UUID(capture).hex}
        store = trajectory_router._store(info, UUID(capture))
        head_key = _head_key(info.id)
        assert store._key(head_key) == (
            f'{conversation_root}/{UUID(capture).hex}/journal/{head_key}'
        )
        head = store.head(head_key)
        assert head is not None
        seal_ref = archive.ObjectRef.model_validate_json(head.data)
        seal = archive.read_seal(store, seal_ref)
        assert seal.runs == {run: 'finished'}
        assert [
            item.record.sequence for item in archive.read_segments(store, seal)
        ] == [
            1,
            2,
        ]
        ref = seal_ref if missing_object == 'seal' else seal.segments[0].object
        assert ref.generation.startswith('version:') == versioned
        key = store._key(ref.key)
        s3.put_object(
            Bucket=bucket, Key=key, Body=store.get(ref) if versioned else b'replacement'
        )
        if versioned:
            assert (await client.get(stream)).json() == {'acked_through': 2}
            s3.delete_object(
                Bucket=bucket,
                Key=key,
                VersionId=ref.generation.removeprefix('version:'),
            )
        assert (await client.get(stream)).status_code == 503
        journal.append('test_record', {}, payloads=('tail',))
        tail, _ = publisher.batch_after(journal, 2)
        response = await client.post(
            stream,
            params={'first': 3, 'prefix_sha256': seal.prefix_sha256},
            content=tail,
        )
        assert response.status_code == (503 if versioned else 409)
        assert 'acked_through' not in response.json()
        assert store.head(head_key) == head

    store.advance('cas-test.json', None, b'first')
    previous = store.head('cas-test.json')
    store.advance('cas-test.json', previous, b'second')
    with pytest.raises(OSError, match='head changed'):
        store.advance('cas-test.json', previous, b'stale')
    assert store.head('cas-test.json').data == b'second'
