from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event
from unittest.mock import MagicMock, Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from google.api_core.exceptions import NotFound, PreconditionFailed, from_http_status
from google.cloud import storage

from openhands.app_server import trajectory_archive
from openhands.app_server.trajectory_archive import (
    GoogleCloudArchive,
    S3Archive,
    require_s3_conditional_writes,
)


def _s3_error(status):
    return ClientError({'ResponseMetadata': {'HTTPStatusCode': status}}, 'PutObject')


@pytest.mark.parametrize('checks', [2, 3])
def test_s3_conditional_write_failure_is_cached_until_rechecked(
    monkeypatch, caplog, checks
):
    now = Mock(return_value=100)
    monkeypatch.setattr(trajectory_archive, 'monotonic', now)
    client = Mock()
    client.put_object.side_effect = (
        [None, None] if checks == 2 else [None, _s3_error(412), None]
    )

    for _ in range(10):
        with pytest.raises(OSError, match='requires conditional S3 writes'):
            require_s3_conditional_writes(client, 'private-bucket')
    assert client.put_object.call_count == checks
    assert [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == trajectory_archive.__name__
    ] == [
        (
            'ERROR',
            'Trajectory archive storage requires S3 conditional writes. '
            'The backend ignored a write precondition.',
        ),
    ]

    now.return_value += trajectory_archive._S3_FAILED_PROBE_TTL
    client.put_object.side_effect = [_s3_error(412)] * 3
    require_s3_conditional_writes(client, 'private-bucket')
    now.return_value += trajectory_archive._S3_FAILED_PROBE_TTL
    require_s3_conditional_writes(client, 'private-bucket')
    assert client.put_object.call_count == checks + 3


class _S3BackendError(ClientError):
    pass


@pytest.mark.parametrize(
    'failure',
    [
        _S3BackendError(
            {
                'Error': {'Code': 'AccessDenied'},
                'ResponseMetadata': {'HTTPStatusCode': 403},
            },
            'PutObject',
        ),
        _s3_error(429),
        _s3_error(500),
        EndpointConnectionError(endpoint_url='http://archive'),
    ],
)
def test_s3_conditional_write_probe_retries_after_backend_cooldown(
    monkeypatch, failure
):
    now = Mock(return_value=100)
    monkeypatch.setattr(trajectory_archive, 'monotonic', now)
    client = Mock()
    client.put_object.side_effect = [None, failure] + [_s3_error(412)] * 3
    with pytest.raises(type(failure)):
        require_s3_conditional_writes(client, 'archive')

    now.return_value += trajectory_archive._S3_PROBE_ERROR_TTL - 1
    for _ in range(10):
        with pytest.raises(type(failure)) as caught:
            require_s3_conditional_writes(client, 'archive')
        assert type(caught.value) is type(failure)
        assert str(caught.value) == str(failure)
        assert caught.value is not failure
        if isinstance(failure, ClientError):
            assert caught.value.response == failure.response
            assert caught.value.operation_name == failure.operation_name
    assert client.put_object.call_count == 2

    other_client = Mock()
    other_client.put_object.side_effect = _s3_error(412)
    require_s3_conditional_writes(other_client, 'archive')
    assert other_client.put_object.call_count == 3

    now.return_value += 1
    require_s3_conditional_writes(client, 'archive')
    require_s3_conditional_writes(client, 'archive')
    assert client.put_object.call_count == 5


@pytest.mark.parametrize('fails', [False, True])
def test_s3_conditional_write_probes_only_serialize_the_same_bucket(monkeypatch, fails):
    monkeypatch.setattr(trajectory_archive, 'monotonic', lambda: 100)
    started = Event()
    release = Event()

    def put_object(*, Bucket, **kwargs):
        if Bucket == 'stalled':
            started.set()
            assert release.wait(5)
            if fails:
                raise _s3_error(500)
            return
        raise _s3_error(412)

    client = Mock()
    client.put_object.side_effect = put_object
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(require_s3_conditional_writes, client, 'stalled')
        try:
            assert started.wait(5)
            repeat = pool.submit(require_s3_conditional_writes, client, 'stalled')
            other = pool.submit(require_s3_conditional_writes, client, 'independent')
            other.result(timeout=5)
        finally:
            release.set()
        errors = []
        for result in (first, repeat):
            with pytest.raises(ClientError if fails else OSError) as caught:
                result.result(timeout=5)
            errors.append(caught.value)
    assert errors[0] is not errors[1]
    assert client.put_object.call_count == (4 if fails else 5)


def test_archive_keys_stay_in_configured_prefix():
    bucket = Mock(spec=storage.Bucket)
    store = GoogleCloudArchive(bucket, 'private/canary')
    with pytest.raises(ValueError, match='Invalid trajectory object key'):
        store.advance('../outside', None, b'pointer')
    bucket.blob.assert_not_called()


def test_gcs_retry_reuses_identical_generation():
    pytest.importorskip('openhands.agent_server.persistence.trajectory_archive')
    bucket = Mock(spec=storage.Bucket)
    blob = bucket.blob.return_value
    blob.upload_from_string.side_effect = PreconditionFailed('create already committed')
    blob.generation = 17
    blob.download_as_bytes.return_value = b'archive'
    store = GoogleCloudArchive(bucket, 'private/canary')

    ref = store.put('shadow/v1/archive', b'archive')
    assert ref.generation == '17'
    assert store.get(ref) == b'archive'
    blob.upload_from_string.assert_called_once_with(
        b'archive', if_generation_match=0, timeout=(2.0, 2.0), retry=None
    )
    bucket.blob.assert_called_with('private/canary/shadow/v1/archive', generation=17)
    with pytest.raises(ValueError, match='conflicts'):
        store.put('shadow/v1/archive', b'different')


def test_gcs_retries_when_a_conditional_conflict_has_no_readable_object():
    pytest.importorskip('openhands.agent_server.persistence.trajectory_archive')
    bucket = Mock(spec=storage.Bucket)
    blob = bucket.blob.return_value
    blob.upload_from_string.side_effect = PreconditionFailed('create already committed')
    blob.reload.side_effect = NotFound('object disappeared')
    bucket.list_blobs.return_value = []
    store = GoogleCloudArchive(bucket, 'private/canary')

    with pytest.raises(OSError, match='disappeared'):
        store.put('requested.json', b'archive')
    blob.upload_from_string.assert_called_once_with(
        b'archive', if_generation_match=0, timeout=(2.0, 2.0), retry=None
    )


def test_missing_gcs_bucket_does_not_look_like_an_empty_archive():
    pytest.importorskip('openhands.agent_server.persistence.trajectory_archive')
    bucket = Mock(spec=storage.Bucket)
    bucket.blob.return_value.reload.side_effect = NotFound('object lookup returned 404')
    store = GoogleCloudArchive(bucket, 'private/canary')
    bucket.list_blobs.return_value = []
    assert store.head('head.json') is None
    bucket.list_blobs.side_effect = NotFound('no such bucket')
    with pytest.raises(NotFound, match='no such bucket'):
        store.head('head.json')


@pytest.mark.parametrize('status', [404, 410])
def test_unavailable_pinned_generation_is_reported_as_gap(status):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    bucket = Mock(spec=storage.Bucket)
    bucket.blob.return_value.download_as_bytes.side_effect = from_http_status(
        status, 'missing generation'
    )
    store = GoogleCloudArchive(bucket, 'private/canary')
    ref = archive.ObjectRef(key='segment', generation='17', sha256='0' * 64, size=1)
    with pytest.raises(archive.ArchiveGap, match='generation 17'):
        archive.verified_bytes(store, ref)
    bucket.blob.assert_called_once_with('private/canary/segment', generation=17)


def test_gcs_pin_validation_batches_metadata_reads():
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    bucket = Mock(spec=storage.Bucket, client=MagicMock())
    blob = bucket.blob.return_value
    blob.generation = 17
    blob.size = 1
    store = GoogleCloudArchive(bucket, 'private/canary')
    refs = [
        archive.ObjectRef(key=f'segment/{i}', generation='17', sha256='0' * 64, size=1)
        for i in range(201)
    ]

    store.check_pins(iter(refs))
    assert bucket.client.batch.call_count == 3
    assert blob.reload.call_count == len(refs)
    blob.reload.assert_called_with(
        if_generation_match=17, timeout=(2.0, 2.0), retry=None
    )
    bucket.blob.assert_called_with('private/canary/segment/200', generation=17)
    blob.download_as_bytes.assert_not_called()
    blob.generation = 18
    with pytest.raises(archive.ArchiveGap, match='segment differs'):
        store.check_pins(refs[:1])


@pytest.mark.parametrize('status', [404, 410])
def test_gcs_metadata_check_rejects_an_unavailable_pin(status):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    bucket = Mock(spec=storage.Bucket, client=MagicMock())
    bucket.client.batch.return_value.__exit__.side_effect = from_http_status(
        status, 'missing generation'
    )
    store = GoogleCloudArchive(bucket, 'private/canary')
    ref = archive.ObjectRef(key='segment', generation='17', sha256='0' * 64, size=1)

    with pytest.raises(archive.ArchiveGap, match='segment is unavailable'):
        store.check_pins([ref])


def test_s3_pin_validation_uses_versioned_metadata_or_verified_bytes():
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    payload = b'archive'
    client = Mock()
    store = S3Archive(client, 'bucket', 'private/canary')
    versioned = archive.ObjectRef(
        key='segment',
        generation='version:17',
        sha256=archive.digest(payload),
        size=len(payload),
    )
    client.head_object.return_value = {'VersionId': '17', 'ContentLength': len(payload)}
    store.check_pins([versioned])
    client.head_object.assert_called_once_with(
        Bucket='bucket', Key='private/canary/segment', VersionId='17'
    )
    client.get_object.assert_not_called()
    client.head_object.side_effect = ClientError(
        {'Error': {'Code': '404'}, 'ResponseMetadata': {'HTTPStatusCode': 404}},
        'HeadObject',
    )
    with pytest.raises(archive.ArchiveGap, match='segment is unavailable'):
        store.check_pins([versioned])

    unversioned = versioned.model_copy(update={'generation': '"etag"'})
    client.get_object.return_value = {'ETag': '"etag"', 'Body': BytesIO(payload)}
    store.check_pins([unversioned])
    client.get_object.assert_called_once_with(
        Bucket='bucket', Key='private/canary/segment', IfMatch='"etag"'
    )
    client.get_object.return_value = {'ETag': '"etag"', 'Body': BytesIO(b'altered')}
    with pytest.raises(archive.ArchiveGap, match='Checksum mismatch'):
        store.check_pins([unversioned])
    client.get_object.return_value = {'ETag': '"changed"', 'Body': BytesIO(payload)}
    with pytest.raises(archive.ArchiveGap, match='Unavailable object'):
        store.check_pins([unversioned])
