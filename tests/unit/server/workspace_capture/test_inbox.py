import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID

import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud.storage.bucket import Bucket

from server.workspace_capture.contract import Capture
from server.workspace_capture.inbox import Inbox

from .conftest import BUCKET, REQUESTS


@pytest.fixture
def capture():
    conversation_id = UUID('ba487e9c-4389-495f-932c-c7e8f4d0b170')
    now = datetime(2026, 12, 24, 9, tzinfo=UTC)
    return Capture(
        Capture.key_for(conversation_id, 'sandbox1'),
        conversation_id,
        'sandbox1',
        'runtime1',
        '/workspace/project',
        now,
        now + timedelta(hours=1),
    )


@pytest.fixture
def bucket(capture):
    bucket = Mock(spec=Bucket)
    bucket.name = BUCKET
    inbox = Inbox(bucket)
    inbox.submit(capture)
    blob = bucket.blob.return_value
    data = blob.upload_from_string.call_args.args[0]
    bucket.get_blob.return_value = SimpleNamespace(size=len(data), generation=7)
    blob.download_as_bytes.return_value = data
    return bucket


def test_submit_creates_once_and_checks_existing_request(bucket, capture):
    inbox = Inbox(bucket)
    blob = bucket.blob.return_value
    assert bucket.blob.call_args == call(f'{REQUESTS}/{capture.key}.json')
    assert json.loads(blob.upload_from_string.call_args.args[0]) == capture.to_dict()
    assert blob.upload_from_string.call_args.kwargs['if_generation_match'] == 0
    blob.upload_from_string.side_effect = PreconditionFailed('already exists')

    inbox.submit(capture)
    with pytest.raises(ValueError, match='Conflicting workspace capture request'):
        inbox.submit(replace(capture, runtime_id='runtime2'))


def test_get_downloads_the_exact_live_generation(bucket, capture):
    inbox = Inbox(bucket)
    assert inbox.get(capture.key) == (capture, 7)
    assert bucket.blob.call_args == call(f'{REQUESTS}/{capture.key}.json')
    download = bucket.blob.return_value.download_as_bytes
    assert download.call_args.kwargs['if_generation_match'] == 7

    download.side_effect = PreconditionFailed('changed since metadata read')
    with pytest.raises(ValueError, match='Workspace capture request changed'):
        inbox.get(capture.key)

    download.side_effect = NotFound('removed since metadata read')
    assert inbox.get(capture.key) is None


def test_get_rejects_invalid_size_before_download(bucket, capture):
    bucket.get_blob.return_value.size = 50_000

    with pytest.raises(ValueError, match='Invalid workspace capture request metadata'):
        Inbox(bucket).get(capture.key)

    bucket.blob.return_value.download_as_bytes.assert_not_called()


def test_get_rejects_invalid_keys_and_objects(bucket, capture):
    inbox = Inbox(bucket)
    with pytest.raises(ValueError, match='Invalid workspace capture key'):
        inbox.get('../unrelated')
    bucket.get_blob.assert_not_called()

    with pytest.raises(ValueError, match='Invalid workspace capture request'):
        inbox.get('1' * 64)

    bucket.blob.return_value.download_as_bytes.return_value = (
        b'{"confidential": "data"}'
    )
    with pytest.raises(ValueError, match='^Invalid workspace capture request$'):
        inbox.get(capture.key)


def test_remove_only_deletes_a_matching_generation(bucket, capture):
    inbox = Inbox(bucket)
    with pytest.raises(ValueError, match='Conflicting workspace capture request'):
        inbox.remove(replace(capture, runtime_id='runtime2'))
    bucket.delete_blob.assert_not_called()

    inbox.remove(capture)
    assert bucket.delete_blob.call_args.args == (f'{REQUESTS}/{capture.key}.json',)
    assert bucket.delete_blob.call_args.kwargs['if_generation_match'] == 7

    bucket.delete_blob.side_effect = PreconditionFailed('changed since get')
    with pytest.raises(ValueError, match='Workspace capture request changed'):
        inbox.remove(capture)

    bucket.get_blob.return_value = None
    bucket.delete_blob.reset_mock()
    inbox.remove(capture)
    bucket.delete_blob.assert_not_called()


def test_list_reads_one_bounded_page_of_canonical_keys(bucket, capture):
    def pages():
        yield [
            SimpleNamespace(name=f'{REQUESTS}/{capture.key}.json'),
            SimpleNamespace(name=f'{REQUESTS}/{capture.key}'),
            SimpleNamespace(name=f'{REQUESTS}/other/{capture.key}.json'),
            SimpleNamespace(name=f'unrelated/{capture.key}.json'),
        ]
        pytest.fail('Read more than one page')

    bucket.list_blobs.return_value = SimpleNamespace(
        pages=pages(), next_page_token='next'
    )

    assert Inbox(bucket).list_page('cursor') == ([capture.key], 'next')
    options = bucket.list_blobs.call_args.kwargs
    assert options['prefix'] == f'{REQUESTS}/'
    assert options['page_token'] == 'cursor'
    assert 0 < options['page_size'] == options['max_results'] <= 20


def test_inbox_refuses_other_buckets(bucket):
    bucket.name = 'production-example'

    with pytest.raises(ValueError, match='staging workspace archive bucket'):
        Inbox(bucket)
