from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID

import pytest

from server.workspace_capture import collect
from server.workspace_capture.contract import SOURCE_WINDOW, Capture
from server.workspace_capture.inbox import Inbox
from server.workspace_capture.objects import RawStore

from .conftest import BUCKET, PROJECT

NOW = datetime(2026, 12, 24, 9, tzinfo=UTC)
SOURCE_UID = '12345678-4321-1234-4321-123456789abc'


@pytest.fixture
def capture():
    conversation_id = UUID('ba487e9c-4389-495f-932c-c7e8f4d0b170')
    return Capture(
        Capture.key_for(conversation_id, 'sandbox1'),
        conversation_id,
        'sandbox1',
        'runtime1',
        f'/workspace/project/{conversation_id.hex}',
        NOW - timedelta(seconds=1),
        NOW + timedelta(hours=1),
    )


@pytest.fixture
def collector(monkeypatch, tmp_path, capture):
    inbox, store = Mock(spec=Inbox), Mock(spec=RawStore)
    inbox.get.return_value = (capture, 9)
    store.staged.return_value = False
    clock = Mock(return_value=NOW)
    pack = Mock(return_value={'archive_bytes': 3})
    archive = tmp_path / 'workspace.tar.gz'
    monkeypatch.setattr(collect, 'pack_workspace', pack)
    monkeypatch.setattr(collect, 'datetime', SimpleNamespace(now=clock))
    monkeypatch.setattr(collect, '_ARCHIVE', archive)
    return SimpleNamespace(
        inbox=inbox, store=store, clock=clock, pack=pack, archive=archive
    )


@pytest.mark.parametrize('kind', ['persistent_volume_claim', 'volume_snapshot'])
def test_collect_packs_only_the_authorized_workspace(collector, capture, kind):
    def pack(*args, **kwargs):
        collector.archive.write_bytes(b'abc')
        return {'archive_bytes': 3}

    collector.pack.side_effect = pack

    assert collect.collect(
        collector.inbox,
        collector.store,
        capture.key,
        capture.runtime_id,
        kind,
        SOURCE_UID,
    )

    collector.pack.assert_called_once_with(
        Path('/source'),
        collector.archive,
        capture.conversation_id,
        capture.workspace_path,
        capture_key=capture.key,
    )
    assert collector.inbox.mock_calls == [call.get(capture.key), call.get(capture.key)]
    collector.store.stage.assert_called_once_with(
        capture,
        collector.archive,
        {'archive_bytes': 3},
        NOW,
        source_kind=kind,
        source_uid=SOURCE_UID,
    )
    assert not collector.archive.exists()


def test_collect_skips_reading_source_when_upload_already_succeeded(collector, capture):
    collector.store.staged.return_value = True
    assert collect.collect(
        collector.inbox,
        collector.store,
        capture.key,
        capture.runtime_id,
        'volume_snapshot',
        SOURCE_UID,
    )
    collector.inbox.get.assert_called_once_with(capture.key)
    collector.store.staged.assert_called_once_with(capture)
    collector.pack.assert_not_called()
    collector.store.stage.assert_not_called()


@pytest.mark.parametrize('reason', ['missing', 'wrong-runtime', 'expired', 'future'])
def test_collect_rejects_invalid_request_without_packing(collector, capture, reason):
    if reason == 'missing':
        collector.inbox.get.return_value = None
    elif reason == 'wrong-runtime':
        collector.inbox.get.return_value = (replace(capture, runtime_id='runtime2'), 9)
    elif reason == 'expired':
        collector.clock.return_value = capture.requested_at + SOURCE_WINDOW
    else:
        collector.clock.return_value = capture.requested_at - timedelta(seconds=1)

    result = collect.collect(
        collector.inbox,
        collector.store,
        capture.key,
        capture.runtime_id,
        'persistent_volume_claim',
        SOURCE_UID,
    )
    assert result is (None if reason == 'missing' else False)
    collector.pack.assert_not_called()
    collector.store.stage.assert_not_called()


@pytest.mark.parametrize('reason', ['removed', 'modified', 'recreated', 'expired'])
def test_collect_rechecks_request_before_upload(collector, capture, reason):
    if reason == 'removed':
        collector.inbox.get.side_effect = [(capture, 9), None]
    elif reason == 'modified':
        modified = replace(
            capture, expires_at=capture.expires_at + timedelta(seconds=1)
        )
        collector.inbox.get.side_effect = [(capture, 9), (modified, 9)]
    elif reason == 'recreated':
        collector.inbox.get.side_effect = [(capture, 9), (capture, 10)]
    else:
        collector.clock.side_effect = [NOW, NOW, capture.requested_at + SOURCE_WINDOW]

    result = collect.collect(
        collector.inbox,
        collector.store,
        capture.key,
        capture.runtime_id,
        'volume_snapshot',
        SOURCE_UID,
    )
    assert result is (None if reason == 'removed' else False)
    collector.pack.assert_called_once()
    collector.store.stage.assert_not_called()


@pytest.mark.parametrize(
    ('kind', 'uid'), [('unrecognized', SOURCE_UID), ('volume_snapshot', 'noncanonical')]
)
def test_collect_rejects_invalid_source_before_access(collector, capture, kind, uid):
    assert not collect.collect(
        collector.inbox, collector.store, capture.key, capture.runtime_id, kind, uid
    )
    collector.inbox.get.assert_not_called()
    collector.pack.assert_not_called()


@pytest.mark.parametrize(
    ('outcome', 'code'),
    [(None, 0), (False, 1), (True, 0), (RuntimeError('sensitive source details'), 1)],
)
def test_main_exit_status(monkeypatch, capture, caplog, outcome, code):
    for key, value in {
        'CAPTURE_KEY': capture.key,
        'CAPTURE_RUNTIME_ID': capture.runtime_id,
        'CAPTURE_SOURCE_KIND': 'volume_snapshot',
        'CAPTURE_SOURCE_UID': SOURCE_UID,
    }.items():
        monkeypatch.setenv(key, value)
    bucket = Mock(name='bucket', spec=['name'])
    bucket.name = BUCKET
    client = Mock(return_value=Mock(bucket=Mock(return_value=bucket)))
    execute = Mock(side_effect=[outcome])
    monkeypatch.setattr(collect, 'StorageClient', client)
    monkeypatch.setattr(collect, 'collect', execute)

    assert collect.main() == code
    client.assert_called_once_with(project=PROJECT)
    client.return_value.bucket.assert_called_once_with(BUCKET)
    assert execute.call_args.args[2:] == (
        capture.key,
        capture.runtime_id,
        'volume_snapshot',
        SOURCE_UID,
    )
    if isinstance(outcome, RuntimeError):
        assert 'RuntimeError' in caplog.text
    assert 'sensitive source details' not in caplog.text
