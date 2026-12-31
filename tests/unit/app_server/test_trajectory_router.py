import asyncio
import json
import socket
import threading
import tracemalloc
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError, NoCredentialsError
from fastapi import FastAPI
from google.api_core.exceptions import Forbidden, ServiceUnavailable
from google.auth.exceptions import RefreshError
from google.cloud import storage
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy

from openhands.app_server import trajectory_archive
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.event.aws_event_service import AwsEventServiceInjector
from openhands.app_server.event.filesystem_event_service import (
    FilesystemEventServiceInjector,
)
from openhands.app_server.event.google_cloud_event_service import (
    GoogleCloudEventServiceInjector,
)
from openhands.app_server.event_callback import trajectory_router, webhook_router
from openhands.app_server.sandbox.sandbox_models import SandboxRecord

ROWS = (
    (Path(__file__).parent / 'fixtures' / 'trajectory' / 'capture.ndjson')
    .read_bytes()
    .splitlines(keepends=True)
)
START = json.loads(ROWS[0])['data']
CONVERSATION = UUID(START['conversation_id'])
CAPTURE = UUID(START['capture_id'])
FAKE_GCS_IMAGE = 'fsouza/fake-gcs-server@sha256:d47b4cf8b87006cab8fbbecfa5f06a2a3c5722e464abddc0d107729663d40ec4'
# CI pulls this same file once per runner before pytest starts its workers.
MINIO_IMAGE = (
    (Path(__file__).parent / 'fixtures' / 'trajectory' / 'minio-image.txt')
    .read_text()
    .strip()
)
S3_USER = 'trajectory-test'
S3_SECRET = 'trajectory-test-secret'
SESSION_KEY = 'sandbox-session-key'
CALLBACK_KEY = 'sandbox-callback-key'
OWNER = 'owner-1'


def rows(first: int, last: int) -> bytes:
    return b''.join(ROWS[first - 1 : last])


def segment(first: int, last: int) -> str:
    return f'segments/{first:012d}-{last:012d}.ndjson'


def padded(line: bytes, size: int = 2**20) -> bytes:
    return line.replace(b'"payloads":{}', b'"payloads":{"pad":"%s"}' % (b'x' * size))


def large_row(size: int) -> bytes:
    return padded(ROWS[1], size)


def row(seq: int, /, **fields) -> bytes:
    found = json.loads(ROWS[seq - 1])
    found.update(fields)
    return json.dumps(found, separators=(',', ':')).encode() + b'\n'


@pytest.fixture(scope='module')
def fake_gcs():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    container = (
        DockerContainer(FAKE_GCS_IMAGE)
        .with_command(['-scheme', 'http', '-port', '4443', '-external-url', url])
        .with_bind_ports(4443, port)
        .waiting_for(HttpWaitStrategy(4443, '/storage/v1/b'))
    )
    with container:
        yield url


@pytest.fixture(scope='module')
def minio():
    container = (
        DockerContainer(MINIO_IMAGE)
        .with_command('server /data')
        .with_env('MINIO_ROOT_USER', S3_USER)
        .with_env('MINIO_ROOT_PASSWORD', S3_SECRET)
        .with_exposed_ports(9000)
        .waiting_for(HttpWaitStrategy(9000, '/minio/health/live'))
    )
    with container:
        host = container.get_container_host_ip()
        yield f'http://{host}:{container.get_exposed_port(9000)}'


class GcsBucket:
    def __init__(self, name: str) -> None:
        self.client = storage.Client()
        self.bucket = self.client.create_bucket(name)
        self.event = GoogleCloudEventServiceInjector(bucket_name=name)

    def put(self, key: str, data: bytes) -> None:
        self.bucket.blob(key).upload_from_string(data)

    def objects(self) -> dict[str, tuple[bytes, str]]:
        return {
            blob.name: (blob.download_as_bytes(), str(blob.generation))
            for blob in self.client.list_blobs(self.bucket)
        }


class S3Bucket:
    def __init__(self, endpoint: str, name: str) -> None:
        self.client = boto3.session.Session().client('s3', endpoint_url=endpoint)
        self.client.create_bucket(Bucket=name)
        self.name = name
        self.event = AwsEventServiceInjector(bucket_name=name, endpoint_url=endpoint)

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.name, Key=key, Body=data)

    def objects(self) -> dict[str, tuple[bytes, str]]:
        found = {}
        pages = self.client.get_paginator('list_objects_v2').paginate(Bucket=self.name)
        for page in pages:
            for item in page.get('Contents', []):
                result = self.client.get_object(Bucket=self.name, Key=item['Key'])
                found[item['Key']] = (result['Body'].read(), result['ETag'])
        return found


def use_event_store(monkeypatch, event) -> None:
    monkeypatch.setattr(
        trajectory_router, 'get_global_config', lambda: SimpleNamespace(event=event)
    )


@pytest.fixture(autouse=True)
def capture_enabled(monkeypatch):
    monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', 'true')
    clear = trajectory_archive._bucket.cache_clear
    clear()
    yield
    clear()


@pytest.fixture
def stub_store(monkeypatch):
    use_event_store(
        monkeypatch,
        AwsEventServiceInjector(bucket_name='unused', endpoint_url='http://unused'),
    )


@pytest.fixture(params=['gcs', 's3'])
def bucket(request, monkeypatch):
    name = f'trajectory-{uuid4().hex[:12]}'
    if request.param == 'gcs':
        monkeypatch.setenv('STORAGE_EMULATOR_HOST', request.getfixturevalue('fake_gcs'))
        store: GcsBucket | S3Bucket = GcsBucket(name)
    else:
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', S3_USER)
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', S3_SECRET)
        monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-east-1')
        monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
        store = S3Bucket(request.getfixturevalue('minio'), name)
    use_event_store(monkeypatch, store.event)
    return store


@pytest.fixture
def world(monkeypatch):
    world = SimpleNamespace(
        sandboxes={SESSION_KEY: SandboxRecord(id='sandbox', created_by_user_id=OWNER)},
        callback_sandboxes={},
        conversations={},
        deleted=set(),
        lookups=[],
    )

    @asynccontextmanager
    async def sandbox_service(_state):
        async def by_key(key):
            world.lookups.append('sandbox')
            return world.sandboxes.get(key)

        async def by_callback_key(key):
            world.lookups.append('sandbox')
            return world.callback_sandboxes.get(key)

        yield SimpleNamespace(
            get_sandbox_record_by_session_api_key=by_key,
            get_sandbox_record_by_callback_key=by_callback_key,
        )

    @asynccontextmanager
    async def conversation_service(_state):
        async def get(conversation_id):
            world.lookups.append('conversation')
            return world.conversations.get(conversation_id)

        async def deleted(conversation_id):
            world.lookups.append('deleted')
            return conversation_id in world.deleted

        yield SimpleNamespace(
            get_app_conversation_info=get, is_app_conversation_deleted=deleted
        )

    monkeypatch.setattr(webhook_router, 'get_sandbox_service', sandbox_service)
    monkeypatch.setattr(
        webhook_router, 'get_app_conversation_info_service', conversation_service
    )
    return world


@pytest.fixture
def capture(world):
    world.conversations[CONVERSATION] = AppConversationInfo(
        id=CONVERSATION, sandbox_id='sandbox', created_by_user_id=OWNER
    )
    return SimpleNamespace(
        url=f'/webhooks/trajectories/{CONVERSATION}/{CAPTURE}',
        prefix=f'users/{OWNER}/trajectories/{CONVERSATION.hex}/{CAPTURE.hex}',
        conversation=CONVERSATION,
    )


@pytest.fixture
async def client(world):
    app = FastAPI()
    app.include_router(trajectory_router.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url='http://test',
        headers={'X-Session-API-Key': SESSION_KEY},
    ) as client:
        yield client


async def post(client, capture, first: int, body: bytes) -> httpx.Response:
    return await client.post(capture.url, params={'first': first}, content=body)


def stored(bucket, capture) -> dict[str, bytes]:
    return {
        key.removeprefix(f'{capture.prefix}/'): data
        for key, (data, _) in bucket.objects().items()
        if key.startswith(f'{capture.prefix}/')
    }


def head(acked_through: int) -> bytes:
    return json.dumps({'acked_through': acked_through}).encode()


@pytest.mark.parametrize(
    ('value', 'enabled'),
    [('true', True), ('1', True), ('TRUE', True), ('false', False), ('', False)],
)
def test_capture_toggle_accepts_true_and_one(monkeypatch, value, enabled):
    monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', value)
    assert trajectory_archive.trajectory_capture_enabled() is enabled
    assert (
        bool(trajectory_archive.trajectory_upload_env('https://web/hooks')) is enabled
    )


async def test_batches_are_stored_unchanged_and_advance_the_head(
    bucket, client, capture
):
    assert (await client.get(capture.url)).json() == {'acked_through': 0}

    first = await post(client, capture, 1, rows(1, 3))
    second = await post(client, capture, 4, rows(4, 9))

    assert (first.status_code, first.json()) == (200, {'acked_through': 3})
    assert (second.status_code, second.json()) == (200, {'acked_through': 9})
    assert (await client.get(capture.url)).json() == {'acked_through': 9}
    assert stored(bucket, capture) == {
        segment(1, 3): rows(1, 3),
        segment(4, 9): rows(4, 9),
        'head.json': head(9),
    }


async def test_replayed_batch_answers_with_the_stored_watermark(
    bucket, client, capture
):
    assert (await post(client, capture, 1, rows(1, 3))).status_code == 200
    before = bucket.objects()

    replay = await post(client, capture, 1, rows(1, 3))
    overlap = await post(client, capture, 2, rows(2, 4))

    assert (replay.status_code, replay.json()) == (409, {'acked_through': 3})
    assert (overlap.status_code, overlap.json()) == (409, {'acked_through': 3})
    assert bucket.objects() == before


async def test_batch_after_a_gap_is_refused_without_writing(bucket, client, capture):
    response = await post(client, capture, 3, rows(3, 4))

    assert (response.status_code, response.json()) == (409, {'acked_through': 0})
    assert stored(bucket, capture) == {}


def receiver_bucket():
    return trajectory_archive._bucket(trajectory_router._storage_config())


async def test_retry_after_a_crash_between_segment_and_head(
    bucket, client, capture, monkeypatch
):
    def crash(*_args):
        raise OSError('process died before the head moved')

    with monkeypatch.context() as fault:
        fault.setattr(receiver_bucket(), 'replace', crash)
        failed = await post(client, capture, 1, rows(1, 3))
    assert failed.status_code == 503
    assert failed.headers['Retry-After'] == '5'
    assert stored(bucket, capture) == {segment(1, 3): rows(1, 3)}
    orphan = bucket.objects()[f'{capture.prefix}/{segment(1, 3)}']

    retried = await post(client, capture, 1, rows(1, 3))

    assert (retried.status_code, retried.json()) == (200, {'acked_through': 3})
    assert bucket.objects()[f'{capture.prefix}/{segment(1, 3)}'] == orphan
    assert stored(bucket, capture)['head.json'] == head(3)


async def test_orphan_segment_is_harmless_when_the_retry_is_rebatched(
    bucket, client, capture
):
    bucket.put(f'{capture.prefix}/{segment(1, 2)}', rows(1, 2))

    response = await post(client, capture, 1, rows(1, 4))

    assert response.json() == {'acked_through': 4}
    assert stored(bucket, capture) == {
        segment(1, 2): rows(1, 2),
        segment(1, 4): rows(1, 4),
        'head.json': head(4),
    }


@pytest.mark.parametrize('acked', [0, 2])
async def test_different_rows_for_a_stored_range_are_refused(
    bucket, client, capture, acked
):
    if acked:
        assert (await post(client, capture, 1, rows(1, acked))).status_code == 200
    first, last = acked + 1, acked + 2
    other = rows(first, last).replace(b'"seq"', b'"other"')
    bucket.put(f'{capture.prefix}/{segment(first, last)}', other)

    response = await post(client, capture, first, rows(first, last))

    assert response.status_code == 422
    contents = stored(bucket, capture)
    assert contents[segment(first, last)] == other
    assert contents.get('head.json') == (head(acked) if acked else None)


@pytest.mark.parametrize('lasts', [(3, 3), (3, 2)])
async def test_concurrent_batches_settle_on_one_head(
    bucket, client, capture, monkeypatch, lasts
):
    store = receiver_bucket()
    create = store.create
    both_read_the_head = threading.Barrier(2, timeout=10)

    def create_together(key, data):
        both_read_the_head.wait()
        return create(key, data)

    monkeypatch.setattr(store, 'create', create_together)
    responses = await asyncio.gather(
        *(post(client, capture, 1, rows(1, last)) for last in lasts)
    )

    final = json.loads(stored(bucket, capture)['head.json'])['acked_through']
    assert final in lasts
    for response, last in zip(responses, lasts, strict=True):
        assert response.json() == {'acked_through': final}
        assert response.status_code == (200 if final >= last else 409)


async def test_single_large_row_is_stored(bucket, client, capture):
    row = large_row(9 * 2**20)
    assert (await post(client, capture, 1, rows(1, 1))).status_code == 200

    response = await post(client, capture, 2, row)

    assert response.json() == {'acked_through': 2}
    assert stored(bucket, capture)[segment(2, 2)] == row


@pytest.mark.parametrize(
    ('body', 'status'),
    [
        (lambda: large_row(2**20) * 5, 413),
        (lambda: large_row(32 * 2**20), 413),
        (lambda: rows(1, 1) * 1001, 413),
        (lambda: b'', 422),
        (lambda: rows(1, 2).rstrip(b'\n'), 422),
        (lambda: rows(1, 1) + b'\n' + rows(2, 2), 422),
        (lambda: b'\n' + rows(1, 1), 422),
    ],
)
async def test_malformed_or_oversized_batches_are_refused(
    bucket, client, capture, body, status
):
    response = await post(client, capture, 1, body())

    assert response.status_code == status
    assert stored(bucket, capture) == {}


NESTED = b'"data":{"x":' + b'[' * 100_000 + b']' * 100_000 + b'}'
REORDERED = json.loads(ROWS[1])
REORDERED = {'data': REORDERED.pop('data'), **REORDERED}


@pytest.mark.parametrize(
    ('first', 'body'),
    [
        pytest.param(1, b'junk\n' * 1000, id='junk'),
        pytest.param(1, b'[1]\n', id='array'),
        pytest.param(1, b'"row"\n', id='string'),
        pytest.param(2, row(2)[:-5] + b'\n', id='truncated'),
        pytest.param(2, row(2).replace(b'"data":{}', b'"data":{"c":NaN}'), id='nan'),
        pytest.param(2, row(2).replace(b'"data":{}', NESTED), id='too-deep'),
        pytest.param(2, row(2, v=2), id='v2'),
        pytest.param(2, row(2, v='1'), id='v-text'),
        pytest.param(2, row(2, v=True), id='v-bool'),
        pytest.param(2, row(2, seq=3), id='seq-skips'),
        pytest.param(2, row(2, seq=2.0), id='seq-float'),
        pytest.param(2, row(2, seq='2'), id='seq-text'),
        pytest.param(2, row(2).replace(b',"payloads":{}', b''), id='key-missing'),
        pytest.param(2, row(2, extra=1), id='key-extra'),
        pytest.param(2, row(2, id=''), id='id-empty'),
        pytest.param(2, row(2, kind=7), id='kind-number'),
        pytest.param(2, row(2, kind=''), id='kind-empty'),
        pytest.param(2, row(2, time=None), id='time-null'),
        pytest.param(2, row(2, run_id=5), id='run-id-number'),
        pytest.param(2, row(2, data=[]), id='data-list'),
        pytest.param(2, row(2, data=None), id='data-null'),
        pytest.param(2, row(2, payloads=[]), id='payloads-list'),
        pytest.param(2, row(2) + row(3, seq=5), id='second-row-seq'),
        pytest.param(2, row(1, seq=2), id='late-capture-start'),
        pytest.param(1, row(2, seq=1), id='no-capture-start'),
        pytest.param(1, row(1, data={}), id='capture-start-empty'),
        pytest.param(
            1, row(1, data={**START, 'capture_id': uuid4().hex}), id='other-capture'
        ),
        pytest.param(
            1,
            row(1, data={**START, 'conversation_id': uuid4().hex}),
            id='other-conversation',
        ),
        pytest.param(2, padded(row(2, v=2)), id='large-v2'),
        pytest.param(2, padded(row(2, seq=3)), id='large-seq-skips'),
        pytest.param(2, padded(row(2, kind='')), id='large-kind-empty'),
        pytest.param(2, padded(row(2, data=[])), id='large-data-list'),
        pytest.param(
            2,
            padded(row(2)).replace(b'"run_id"', b'"extra":1,"run_id"'),
            id='large-key-extra',
        ),
        pytest.param(
            2,
            padded(row(2)).replace(b',"payloads":{', b',"payloadz":{'),
            id='large-no-payloads',
        ),
        pytest.param(2, padded(row(2))[:-3] + b'\n', id='large-truncated'),
        pytest.param(
            2,
            padded(json.dumps(REORDERED, separators=(',', ':')).encode() + b'\n'),
            id='large-reordered',
        ),
        pytest.param(1, padded(row(1)), id='large-capture-start'),
    ],
)
async def test_rows_that_are_not_journal_rows_are_refused(
    bucket, client, capture, first, body
):
    if first == 2:
        assert (await post(client, capture, 1, rows(1, 1))).status_code == 200
    before = stored(bucket, capture)

    response = await post(client, capture, first, body)

    assert response.status_code == 422
    assert stored(bucket, capture) == before


async def test_well_formed_rows_are_stored_whatever_their_content(
    bucket, client, capture
):
    body = (
        rows(1, 1)
        + row(2, kind='future_kind', data={'text': '\udce9'})
        + row(3, id='poison', kind='event', run_id=None, data={}, payloads={})
    )

    response = await post(client, capture, 1, body)

    assert (response.status_code, response.json()) == (200, {'acked_through': 3})
    assert stored(bucket, capture)[segment(1, 3)] == body


def test_large_rows_are_checked_without_parsing_their_content():
    wide = row(2).replace(b'"data":{}', b'"data":{"x":[' + b'[],' * 2**20 + b'[]]}')

    tracemalloc.start()
    try:
        milestones = trajectory_router._check_batch(
            wide, 2, CONVERSATION.hex, CAPTURE.hex
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert milestones == []
    assert peak < 2**20


async def test_rows_are_checked_on_the_receiver_pool(
    stub_store, client, capture, monkeypatch
):
    check = trajectory_router._check_batch
    threads = []

    def record(*args):
        threads.append(threading.current_thread().name)
        return check(*args)

    monkeypatch.setattr(trajectory_router, '_check_batch', record)

    assert (await post(client, capture, 1, b'junk\n')).status_code == 422
    assert threads and threads[0].startswith('trajectory-store')


def logged_milestones(caplog) -> list[tuple]:
    return [
        (
            record.levelname,
            record.getMessage(),
            record.trajectory_seq,
            getattr(record, 'gap_kind', None),
        )
        for record in caplog.records
        if hasattr(record, 'trajectory_row')
    ]


async def test_capture_start_gaps_and_end_are_logged_once_stored(
    bucket, client, capture, caplog
):
    gap = row(4, kind='capture_gap', data={'kind': 'spool_full', 'error_type': None})
    body = rows(1, 3) + gap + rows(5, 9)

    with caplog.at_level('INFO'):
        assert (await post(client, capture, 1, body)).status_code == 200
        assert (await post(client, capture, 1, body)).status_code == 409

    assert logged_milestones(caplog) == [
        ('INFO', 'trajectory:capture_start', 1, None),
        ('WARNING', 'trajectory:capture_gap', 4, 'spool_full'),
        ('INFO', 'trajectory:capture_end', 9, None),
    ]
    start = next(r for r in caplog.records if hasattr(r, 'capture_reason'))
    assert (start.conversation_id, start.capture_id) == (CONVERSATION.hex, CAPTURE.hex)
    assert (start.capture_reason, start.sdk_version) == ('new', '0.0.0')


async def test_refused_or_unstored_rows_are_not_logged(
    bucket, client, capture, caplog, monkeypatch
):
    def storage_down(*_):
        raise OSError('down')

    with caplog.at_level('INFO'):
        assert (await post(client, capture, 2, rows(2, 9))).status_code == 409
        assert (await post(client, capture, 1, b'junk\n')).status_code == 422
        monkeypatch.setattr(trajectory_archive.CaptureStore, 'append', storage_down)
        assert (await post(client, capture, 1, rows(1, 9))).status_code == 503

    assert logged_milestones(caplog) == []


def test_gap_fields_are_logged_only_as_short_text(caplog):
    gap = json.loads(
        row(4, kind='capture_gap', data={'kind': 'x' * 1000, 'error_type': 7})
    )

    with caplog.at_level('INFO'):
        trajectory_router._log_milestones([gap], CONVERSATION, CAPTURE)

    (record,) = caplog.records
    assert (record.gap_kind, record.gap_error_type) == ('x' * 64, None)


@pytest.mark.parametrize('params', [{'first': 0}, {'first': 'x'}, {}])
async def test_batch_needs_a_positive_first_row(client, capture, params):
    response = await client.post(capture.url, params=params, content=rows(1, 1))
    assert response.status_code == 422


async def test_captures_of_one_conversation_are_independent(bucket, client, capture):
    other_id = uuid4()
    other = SimpleNamespace(
        url=f'/webhooks/trajectories/{capture.conversation}/{other_id}'
    )
    other_rows = rows(1, 3).replace(CAPTURE.hex.encode(), other_id.hex.encode())

    assert (await post(client, capture, 1, rows(1, 2))).status_code == 200
    assert (await post(client, other, 1, other_rows)).status_code == 200
    assert (await client.get(capture.url)).json() == {'acked_through': 2}
    assert (await client.get(other.url)).json() == {'acked_through': 3}


async def test_other_bucket_objects_are_untouched(bucket, client, capture):
    conversation = capture.conversation.hex
    seeded = {
        f'users/{OWNER}/v1_conversations/{conversation}/{uuid4().hex}.json': b'{}',
        f'users/{OWNER}/v1_conversations/{conversation}/index.json': b'[]',
        f'users/other/v1_conversations/{conversation}/{uuid4().hex}.json': b'{}',
        f'users/{OWNER}/trajectories/{conversation}/{uuid4().hex}/head.json': head(7),
        f'{capture.prefix}-sibling/head.json': head(1),
    }
    for key, data in seeded.items():
        bucket.put(key, data)
    before = bucket.objects()

    await post(client, capture, 1, rows(1, 3))
    await post(client, capture, 1, rows(1, 3))
    await post(client, capture, 9, rows(9, 9))
    await post(client, capture, 4, b'')
    await post(client, capture, 4, rows(4, 9))
    await client.get(capture.url)

    after = bucket.objects()
    assert {key: after[key] for key in before} == before
    assert {
        key.removeprefix(f'{capture.prefix}/') for key in after.keys() - before.keys()
    } == {segment(1, 3), segment(4, 9), 'head.json'}


async def test_storage_runs_on_the_receiver_pool(bucket, client, capture, monkeypatch):
    store = receiver_bucket()
    read = store.read
    threads = []

    def record(key):
        threads.append(threading.current_thread().name)
        return read(key)

    monkeypatch.setattr(store, 'read', record)
    await post(client, capture, 1, rows(1, 1))
    await client.get(capture.url)

    assert threads and all(name.startswith('trajectory-store') for name in threads)


async def test_busy_receiver_answers_503_before_any_lookup(
    bucket, client, capture, world, monkeypatch
):
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(trajectory_router, '_slots', slots)

    async with slots:
        busy = await asyncio.wait_for(post(client, capture, 1, rows(1, 1)), 10)
    assert (busy.status_code, busy.headers['Retry-After']) == (503, '5')
    assert world.lookups == []

    assert (await post(client, capture, 1, rows(1, 1))).status_code == 200


@pytest.mark.parametrize('kind', ['gcs', 's3'])
async def test_unreachable_storage_answers_503(client, capture, monkeypatch, kind):
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        closed = f'http://127.0.0.1:{probe.getsockname()[1]}'
    if kind == 'gcs':
        monkeypatch.setenv('STORAGE_EMULATOR_HOST', closed)
        use_event_store(monkeypatch, GoogleCloudEventServiceInjector(bucket_name='b'))
    else:
        monkeypatch.setenv('AWS_ACCESS_KEY_ID', S3_USER)
        monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', S3_SECRET)
        monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-east-1')
        use_event_store(
            monkeypatch,
            AwsEventServiceInjector(bucket_name='bucket', endpoint_url=closed),
        )

    for response in (
        await client.get(capture.url),
        await post(client, capture, 1, rows(1, 1)),
    ):
        assert response.status_code == 503
        assert response.headers['Retry-After'] == '5'


def s3_error(status: int, code: str) -> ClientError:
    return ClientError(
        {'Error': {'Code': code}, 'ResponseMetadata': {'HTTPStatusCode': status}},
        'PutObject',
    )


class FailingBucket:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def read(self, key):
        raise self.error


@pytest.mark.parametrize(
    'error',
    [
        ServiceUnavailable('backend detail'),
        Forbidden('backend detail'),
        RefreshError('backend detail'),
        NoCredentialsError(),
        s3_error(503, 'SlowDown'),
        TimeoutError('read timed out'),
    ],
)
async def test_storage_errors_answer_503(
    stub_store, client, capture, monkeypatch, error
):
    monkeypatch.setattr(trajectory_archive, '_bucket', lambda _: FailingBucket(error))

    for response in (
        await client.get(capture.url),
        await post(client, capture, 1, rows(1, 1)),
    ):
        assert response.status_code == 503
        assert response.headers['Retry-After'] == '5'


class NoConditionalWrites:
    def get_object(self, **_):
        raise s3_error(404, 'NoSuchKey')

    def put_object(self, **_):
        raise s3_error(501, 'NotImplemented')


async def test_store_rejecting_conditional_writes_answers_410(
    stub_store, client, capture, monkeypatch
):
    store = trajectory_archive._S3Bucket(NoConditionalWrites(), 'bucket')
    monkeypatch.setattr(trajectory_archive, '_bucket', lambda _: store)

    assert (await post(client, capture, 1, rows(1, 1))).status_code == 410


@pytest.mark.parametrize('event', [None, FilesystemEventServiceInjector()])
async def test_capture_off_or_unsupported_storage_answers_410_without_lookups(
    client, capture, world, monkeypatch, event
):
    if event is None:
        monkeypatch.setenv('TRAJECTORY_CAPTURE_ENABLED', 'false')
        event = AwsEventServiceInjector(bucket_name='unused')
    use_event_store(monkeypatch, event)
    monkeypatch.setattr(
        trajectory_archive, '_bucket', lambda _: pytest.fail('storage was used')
    )

    for response in (
        await client.get(capture.url),
        await post(client, capture, 1, rows(1, 1)),
        await client.post(
            capture.url, params={'first': 1}, headers={'X-Session-API-Key': ''}
        ),
    ):
        assert response.status_code == 410
    assert world.lookups == []


async def test_conversation_without_owner_answers_410(
    stub_store, client, world, monkeypatch
):
    monkeypatch.setattr(webhook_router, 'app_mode', AppMode.OPENHANDS)
    world.sandboxes[SESSION_KEY] = SandboxRecord(id='sandbox', created_by_user_id=None)
    conversation = uuid4()
    world.conversations[conversation] = AppConversationInfo(
        id=conversation, sandbox_id='sandbox', created_by_user_id=None
    )

    response = await client.post(
        f'/webhooks/trajectories/{conversation}/{uuid4()}',
        params={'first': 1},
        content=rows(1, 1),
    )

    assert response.status_code == 410


@pytest.mark.parametrize(
    ('headers', 'conversation', 'status'),
    [
        ({'X-Session-API-Key': ''}, 'owned', 401),
        ({'X-Session-API-Key': 'retired-key'}, 'owned', 401),
        ({}, 'other_sandbox', 401),
        ({}, 'other_owner', 401),
        ({}, 'unregistered', 503),
    ],
)
async def test_sandbox_must_own_the_conversation(
    stub_store, client, world, monkeypatch, headers, conversation, status
):
    monkeypatch.setattr(
        trajectory_archive, '_bucket', lambda _: pytest.fail('storage was used')
    )
    conversation_id = uuid4()
    if conversation != 'unregistered':
        world.conversations[conversation_id] = AppConversationInfo(
            id=conversation_id,
            sandbox_id='elsewhere' if conversation == 'other_sandbox' else 'sandbox',
            created_by_user_id='someone' if conversation == 'other_owner' else OWNER,
        )
    url = f'/webhooks/trajectories/{conversation_id}/{uuid4()}'

    for response in (
        await client.get(url, headers=headers),
        await client.post(
            url, params={'first': 1}, content=rows(1, 1), headers=headers
        ),
    ):
        assert response.status_code == status
        if status == 503:
            assert response.headers['Retry-After'] == '5'


@pytest.fixture
def keyed_sandbox(world):
    record = SandboxRecord(
        id='sandbox', created_by_user_id=OWNER, has_callback_key=True
    )
    world.sandboxes[SESSION_KEY] = record
    world.callback_sandboxes[CALLBACK_KEY] = record


async def test_sandbox_with_a_callback_key_uploads_with_it(
    bucket, client, capture, keyed_sandbox
):
    headers = {'X-Callback-Key': CALLBACK_KEY, 'X-Session-API-Key': ''}

    posted = await client.post(
        capture.url, params={'first': 1}, content=rows(1, 2), headers=headers
    )
    acked = await client.get(capture.url, headers=headers)

    assert posted.status_code == 200
    assert acked.json() == {'acked_through': 2}


async def test_callback_key_alone_is_enough(bucket, client, capture, keyed_sandbox):
    client.headers.pop('X-Session-API-Key')

    response = await client.get(capture.url, headers={'X-Callback-Key': CALLBACK_KEY})

    assert response.status_code == 200


async def test_sandbox_with_a_callback_key_is_refused_its_session_key(
    stub_store, client, capture, keyed_sandbox, monkeypatch
):
    no_storage(monkeypatch)

    assert (await client.get(capture.url)).status_code == 401
    assert (await post(client, capture, 1, rows(1, 1))).status_code == 401


async def test_wrong_callback_key_is_not_rescued_by_a_valid_session_key(
    stub_store, client, capture, monkeypatch
):
    no_storage(monkeypatch)
    headers = {'X-Callback-Key': 'wrong-key'}

    assert (await client.get(capture.url, headers=headers)).status_code == 401
    response = await client.post(
        capture.url, params={'first': 1}, content=rows(1, 1), headers=headers
    )
    assert response.status_code == 401


def no_storage(monkeypatch) -> None:
    monkeypatch.setattr(
        trajectory_archive, '_bucket', lambda _: pytest.fail('storage was used')
    )


async def test_deleted_conversation_answers_410(stub_store, client, world, monkeypatch):
    no_storage(monkeypatch)
    conversation = uuid4()
    world.deleted.add(conversation)
    url = f'/webhooks/trajectories/{conversation}/{uuid4()}'

    for response in (
        await client.get(url),
        await client.post(url, params={'first': 1}, content=rows(1, 1)),
    ):
        assert response.status_code == 410


async def test_conversation_that_never_registers_answers_410(
    stub_store, client, monkeypatch
):
    no_storage(monkeypatch)
    now = [0.0]
    monkeypatch.setattr(trajectory_router, 'monotonic', lambda: now[0])
    url = f'/webhooks/trajectories/{uuid4()}/{uuid4()}'

    assert (await client.get(url)).status_code == 503
    now[0] = trajectory_router._UNREGISTERED_SECONDS - 1
    assert (await client.get(url)).status_code == 503
    now[0] = trajectory_router._UNREGISTERED_SECONDS
    for response in (
        await client.get(url),
        await client.post(url, params={'first': 1}, content=rows(1, 1)),
    ):
        assert response.status_code == 410


async def test_conversation_registered_after_its_first_rows_is_stored(
    bucket, client, world
):
    url = f'/webhooks/trajectories/{CONVERSATION}/{CAPTURE}'

    early = await client.post(url, params={'first': 1}, content=rows(1, 1))
    world.conversations[CONVERSATION] = AppConversationInfo(
        id=CONVERSATION, sandbox_id='sandbox', created_by_user_id=OWNER
    )
    late = await client.post(url, params={'first': 1}, content=rows(1, 1))

    assert (early.status_code, early.headers['Retry-After']) == (503, '5')
    assert (late.status_code, late.json()) == (200, {'acked_through': 1})
