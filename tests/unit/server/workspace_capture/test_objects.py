import base64
import hashlib
import io
import json
import tarfile
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast
from uuid import UUID

import pytest
from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed
from google.cloud.storage.bucket import Bucket

from server.workspace_capture.contract import Capture
from server.workspace_capture.objects import RawStore, archive_receipt

from .conftest import BUCKET, PREFIX

CAPTURED_AT = datetime(2026, 12, 24, 9, 0, 0, 123, tzinfo=UTC)
WORKSPACE_FILE = b'captured workspace\n'
PackedArchive = tuple[Path, dict[str, int | str]]


def _md5(data: bytes) -> str:
    return base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode()


@dataclass
class _Object:
    data: bytes
    metadata: dict[str, str]
    generation: int
    metageneration: int = 1


class _Bucket:
    name = BUCKET

    def __init__(self) -> None:
        self.objects: dict[str, _Object] = {}
        self.writes: list[str] = []
        self.rewrites = 0
        self.fail_after: tuple[str, str] | None = None
        self.deny_writes = False
        self.replace_before_delete: tuple[str, _Object] | None = None

    def blob(self, name: str) -> '_Blob':
        return _Blob(self, name)

    def get_blob(
        self, name: str, *, generation: int | None, **_: Any
    ) -> '_Blob | None':
        obj = self.objects.get(name)
        if obj is None or (generation is not None and generation != obj.generation):
            return None
        blob = self.blob(name)
        blob.load(obj)
        return blob

    def after(self, operation: str, name: str) -> None:
        if self.fail_after is not None:
            failure, fragment = self.fail_after
            if operation == failure and fragment in name:
                self.fail_after = None
                raise TimeoutError(f'Interrupted {operation}')


class _Blob:
    def __init__(self, bucket: _Bucket, name: str) -> None:
        self.bucket = bucket
        self.name = name
        self.metadata: dict[str, str] = {}
        self.generation: int | None = None
        self.metageneration: int | None = None
        self.md5_hash: str | None = None
        self.size: int | None = None
        self.content_type: str | None = None

    def load(self, obj: _Object) -> None:
        self.metadata = obj.metadata.copy()
        self.generation = obj.generation
        self.metageneration = obj.metageneration
        self.md5_hash = _md5(obj.data)
        self.size = len(obj.data)

    def _write(self, data: bytes, match: int) -> None:
        if self.bucket.deny_writes:
            raise Forbidden('Write denied')
        assert match == 0
        if self.name in self.bucket.objects:
            raise PreconditionFailed('Object already exists')
        self.bucket.writes.append(self.name)
        obj = _Object(data, self.metadata.copy(), len(self.bucket.writes))
        self.bucket.objects[self.name] = obj
        self.load(obj)
        self.bucket.after('write', self.name)

    def upload_from_file(
        self, stream: BinaryIO, *, size: int, rewind: bool, **options: Any
    ) -> None:
        assert rewind
        stream.seek(0)
        data = stream.read(size)
        assert self.md5_hash == _md5(data)
        self._write(data, options['if_generation_match'])

    def upload_from_string(self, data: bytes, **options: Any) -> None:
        self._write(data, options['if_generation_match'])

    def rewrite(self, source: '_Blob', **options: Any) -> tuple[None, int, int]:
        self.bucket.rewrites += 1
        obj = self.bucket.objects[source.name]
        assert (
            options['if_source_generation_match'] == obj.generation == source.generation
        )
        assert options['if_source_metageneration_match'] == obj.metageneration
        self._write(obj.data, options['if_generation_match'])
        return None, len(obj.data), len(obj.data)

    def download_as_bytes(self, **options: Any) -> bytes:
        obj = self.bucket.objects[self.name]
        assert options['if_generation_match'] == obj.generation
        assert options['if_metageneration_match'] == obj.metageneration
        self.generation = self.metageneration = None
        return obj.data

    def delete(self, **options: Any) -> None:
        assert options['if_generation_match'] == self.generation
        assert options['if_metageneration_match'] == self.metageneration
        replacement = self.bucket.replace_before_delete
        if replacement is not None and replacement[0] == self.name:
            self.bucket.objects[self.name] = replacement[1]
            self.bucket.replace_before_delete = None
        obj = self.bucket.objects.get(self.name)
        if obj is None:
            raise NotFound('Object missing')
        if (obj.generation, obj.metageneration) != (
            self.generation,
            self.metageneration,
        ):
            raise PreconditionFailed('Object changed')
        del self.bucket.objects[self.name]
        self.bucket.after('delete', self.name)


@pytest.fixture
def capture() -> Capture:
    conversation_id = UUID('c42a2eef-1e62-46ce-94b0-daf1350cff03')
    return Capture(
        key=Capture.key_for(conversation_id, 'sandbox-id'),
        conversation_id=conversation_id,
        sandbox_id='sandbox-id',
        runtime_id='runtime123',
        workspace_path=f'/workspace/project/{conversation_id.hex}',
        requested_at=CAPTURED_AT - timedelta(seconds=5),
        expires_at=CAPTURED_AT + timedelta(days=1),
    )


@pytest.fixture
def packed(tmp_path: Path, capture: Capture) -> PackedArchive:
    path = tmp_path / 'workspace.tar.gz'
    with tarfile.open(
        path, 'w:gz', pax_headers={'OPENHANDS.capture': capture.key}
    ) as archive:
        info = tarfile.TarInfo('workspace/project/file.txt')
        info.size = len(WORKSPACE_FILE)
        archive.addfile(info, io.BytesIO(WORKSPACE_FILE))
    data = path.read_bytes()
    return path, {
        'archive_sha256': hashlib.sha256(data).hexdigest(),
        'archive_bytes': len(data),
        'uncompressed_bytes': len(WORKSPACE_FILE),
        'file_count': 1,
    }


def _store(bucket: _Bucket) -> RawStore:
    return RawStore(cast(Bucket, bucket))


@pytest.mark.parametrize(
    'interrupted_at', ['archives/sha256/', 'by-conversation/', '/workspace/']
)
def test_publish_resumes_after_uncertain_write(
    capture: Capture, packed: PackedArchive, interrupted_at: str
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    path, stats = packed
    assert not store.staged(capture)
    store.stage(
        capture, path, stats, CAPTURED_AT, source_kind='pvc', source_uid='test-pvc'
    )
    staging_name = bucket.writes[0]
    assert store.staged(capture)
    bucket.fail_after = ('write', interrupted_at)
    with pytest.raises(TimeoutError):
        store.publish(capture)

    retried = _store(bucket)
    record = retried.publish(capture)
    assert record == retried.publish(capture)
    assert retried.staged(capture)
    assert bucket.rewrites == 1

    digest = str(stats['archive_sha256'])
    archive_name = f'{PREFIX}/archives/sha256/{digest[:2]}/{digest}.tar.gz'
    pointer_name = (
        f'{PREFIX}/by-conversation/{capture.conversation_id.hex}/'
        f'20261224T090000Z-{capture.key}.json'
    )
    record_name = f'{PREFIX}/workspace/{capture.key}.json'
    assert bucket.writes == [staging_name, archive_name, pointer_name, record_name]
    assert staging_name not in bucket.objects
    archive = bucket.objects[archive_name]
    assert archive.data == path.read_bytes()
    assert archive.metadata['archive_sha256'] == digest
    assert json.loads(bucket.objects[pointer_name].data) == {
        'snapshot_key': capture.key,
        'captured_at': '20261224T090000Z',
        'archive_uri': f'gs://{BUCKET}/{archive_name}',
        'result_uri': '',
    }
    assert json.loads(bucket.objects[record_name].data) == record
    assert record['workspace'] == {
        **stats,
        'status': 'archived',
        'archive_uri': f'gs://{BUCKET}/{archive_name}',
        'archive_generation': str(archive.generation),
    }
    assert record['conversation_ids'] == [capture.conversation_id.hex]
    assert record['source'] == {
        'storage_source': 'conversation_delete',
        'captured_at': CAPTURED_AT.isoformat(),
        'created_at': CAPTURED_AT.isoformat(),
        'requested_at': capture.requested_at.isoformat(),
        'expires_at': capture.expires_at.isoformat(),
        'sandbox_id': capture.sandbox_id,
        'runtime_id': capture.runtime_id,
        'workspace_path': capture.workspace_path,
        'input_kind': 'pvc',
        'input_uid': 'test-pvc',
    }


def test_stage_preserves_first_capture_after_uncertain_upload(
    capture: Capture, packed: PackedArchive
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    path, stats = packed
    bucket.fail_after = ('write', '/staging/')
    with pytest.raises(TimeoutError):
        store.stage(capture, path, stats, CAPTURED_AT)
    path.unlink()
    store.stage(capture, path, {}, CAPTURED_AT + timedelta(minutes=1))
    record = store.publish(capture)
    assert record['source']['captured_at'] == CAPTURED_AT.isoformat()
    assert record['workspace']['archive_sha256'] == stats['archive_sha256']


@pytest.mark.parametrize('different_owner', [True, False])
def test_publish_rejects_archive_conflict(
    capture: Capture, packed: PackedArchive, different_owner: bool
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    path, stats = packed
    store.stage(capture, path, stats, CAPTURED_AT)
    staging = bucket.objects[bucket.writes[0]]
    digest = str(stats['archive_sha256'])
    name = f'{PREFIX}/archives/sha256/{digest[:2]}/{digest}.tar.gz'
    metadata = staging.metadata.copy()
    if different_owner:
        metadata['snapshot_key'] = 'f' * 64
    data = staging.data if different_owner else b'x' * len(staging.data)
    competitor = _Object(data, metadata, 100)
    bucket.objects[name] = competitor

    with pytest.raises(ValueError, match='failed verification'):
        store.publish(capture)
    assert len(bucket.writes) == 1
    with pytest.raises(ValueError, match='archive failed verification'):
        store.erase(capture)
    assert bucket.objects == {bucket.writes[0]: staging, name: competitor}


def test_publish_rejects_nonidentical_pointer(
    capture: Capture, packed: PackedArchive
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    bucket.fail_after = ('write', 'by-conversation/')
    with pytest.raises(TimeoutError):
        store.publish(capture)
    pointer = bucket.objects[bucket.writes[-1]]
    pointer.data = b'x' * len(pointer.data)
    with pytest.raises(ValueError, match='document failed verification'):
        store.publish(capture)
    with pytest.raises(ValueError, match='document failed verification'):
        store.erase(capture)
    assert set(bucket.objects) == set(bucket.writes)
    assert not any('/workspace/' in name for name in bucket.objects)


@pytest.mark.parametrize(
    'conflict', ['missing', 'completion', 'pointer', 'replacement']
)
def test_erase_uses_persisted_receipt_when_indexes_change(
    capture: Capture, packed: PackedArchive, conflict: str
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    receipt = archive_receipt(store.publish(capture))
    _, archive, pointer, completion = bucket.writes
    if conflict == 'replacement':
        replacement = replace(bucket.objects[archive], generation=100)
        bucket.objects[archive] = replacement
        store.erase(capture, receipt)
        assert bucket.objects == {archive: replacement}
    elif conflict == 'missing':
        del bucket.objects[completion]
        store.erase(capture, receipt)
        assert not bucket.objects
    else:
        damaged = pointer if conflict == 'pointer' else completion
        bucket.objects[damaged].metadata['snapshot_key'] = 'f' * 64
        for _ in range(2):
            with pytest.raises(ValueError):
                store.erase(capture, receipt)
            assert archive not in bucket.objects
            assert damaged in bucket.objects


@pytest.mark.parametrize('complete', [True, False])
def test_erase_resumes_after_archive_delete(
    capture: Capture, packed: PackedArchive, complete: bool
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    if complete:
        store.publish(capture)
    else:
        bucket.fail_after = ('write', 'by-conversation/')
        with pytest.raises(TimeoutError):
            store.publish(capture)
    bucket.fail_after = ('delete', '/archives/')
    with pytest.raises(TimeoutError):
        store.erase(capture)
    assert len(bucket.objects) == 2
    store.erase(capture)
    store.erase(capture)
    assert not bucket.objects
    assert not store.staged(capture)


@pytest.mark.parametrize('changed_generation', [True, False])
def test_erase_preconditions_protect_replacement(
    capture: Capture, packed: PackedArchive, changed_generation: bool
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    bucket.fail_after = ('write', '/archives/')
    with pytest.raises(TimeoutError):
        store.publish(capture)
    archive_name = bucket.writes[-1]
    archive = bucket.objects[archive_name]
    replacement = replace(
        archive,
        metadata={**archive.metadata, 'snapshot_key': 'f' * 64},
        generation=archive.generation + int(changed_generation),
        metageneration=archive.metageneration + int(not changed_generation),
    )
    bucket.replace_before_delete = (archive_name, replacement)
    with pytest.raises(PreconditionFailed):
        store.erase(capture)
    with pytest.raises(ValueError, match='archive failed verification'):
        store.erase(capture)
    assert bucket.objects[archive_name] == replacement
    assert bucket.writes[0] in bucket.objects


@pytest.mark.parametrize('late_stage', [False, True])
def test_published_record_pins_archive_generation(
    capture: Capture, packed: PackedArchive, late_stage: bool
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    staging_name = bucket.writes[0]
    staging = bucket.objects[staging_name]
    record = store.publish(capture)
    archive_name = record['workspace']['archive_uri'].removeprefix(f'gs://{BUCKET}/')
    archive = bucket.objects[archive_name]
    replacement = replace(archive, generation=archive.generation + 1)
    bucket.objects[archive_name] = replacement
    if late_stage:
        bucket.objects[staging_name] = replace(staging, generation=100)

    with pytest.raises(ValueError, match='archive failed verification'):
        store.publish(capture)
    store.erase(capture)
    assert bucket.objects == {archive_name: replacement}


def test_erase_keeps_markers_when_pinned_archive_metadata_changes(
    capture: Capture, packed: PackedArchive
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    store.publish(capture)
    archive = bucket.objects[bucket.writes[1]]
    archive.metadata['snapshot_key'] = 'f' * 64
    archive.metageneration += 1

    with pytest.raises(ValueError, match='archive failed verification'):
        store.erase(capture)
    assert set(bucket.objects) == set(bucket.writes[1:])


@pytest.mark.parametrize('pointer_changed', [False, True])
def test_erase_respects_generation_from_partial_publication(
    capture: Capture, packed: PackedArchive, pointer_changed: bool
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    bucket.fail_after = ('write', '/by-conversation/')
    with pytest.raises(TimeoutError):
        store.publish(capture)
    _, archive_name, pointer_name = bucket.writes
    replacement = replace(bucket.objects[archive_name], generation=100)
    bucket.objects[archive_name] = replacement

    if pointer_changed:
        pointer = bucket.objects[pointer_name]
        pointer.metadata['archive_generation'] = '100'
        pointer.metageneration += 1
        with pytest.raises(ValueError, match='pointer metadata changed'):
            store.erase(capture)
        assert set(bucket.objects) == set(bucket.writes)
    else:
        store.erase(capture)
        assert bucket.objects == {archive_name: replacement}


@pytest.mark.parametrize(
    ('index', 'field', 'value', 'error'),
    [
        (0, 'archive_sha256', 'f' * 64, 'staging metadata changed'),
        (0, 'snapshot_key', 'f' * 64, 'different provenance'),
        (2, 'archive_generation', '999', 'document failed verification'),
        (3, 'archive_generation', '999', 'document failed verification'),
        (3, 'snapshot_key', 'f' * 64, 'different provenance'),
    ],
)
def test_erase_keeps_artifacts_when_locator_metadata_changes(
    capture: Capture,
    packed: PackedArchive,
    index: int,
    field: str,
    value: str,
    error: str,
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    bucket.fail_after = ('write', '/workspace/')
    with pytest.raises(TimeoutError):
        store.publish(capture)
    changed = bucket.objects[bucket.writes[index]]
    changed.metadata[field] = value
    changed.metageneration += 1

    with pytest.raises(ValueError, match=error):
        store.erase(capture)
    assert set(bucket.objects) == set(bucket.writes)


def test_erase_removes_separate_partial_publication_after_completion(
    capture: Capture, packed: PackedArchive
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    path, stats = packed
    store.stage(capture, path, stats, CAPTURED_AT)
    store.publish(capture)

    late_bucket = _Bucket()
    late_store = _store(late_bucket)
    data = path.read_bytes() + b'\x00'
    path.write_bytes(data)
    late_store.stage(
        capture,
        path,
        {
            **stats,
            'archive_sha256': hashlib.sha256(data).hexdigest(),
            'archive_bytes': len(data),
        },
        CAPTURED_AT + timedelta(seconds=1),
    )
    late_bucket.fail_after = ('write', '/by-conversation/')
    with pytest.raises(TimeoutError):
        late_store.publish(capture)
    bucket.objects.update(late_bucket.objects)

    store.erase(capture)
    assert not bucket.objects


def test_erase_catches_staging_completed_after_first_erase(
    capture: Capture, packed: PackedArchive
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    staging_name = bucket.writes[0]
    staging = bucket.objects[staging_name]
    store.publish(capture)
    store.erase(capture)
    assert not bucket.objects

    bucket.objects[staging_name] = replace(staging, generation=100)
    store.erase(capture)
    assert not bucket.objects


def test_stage_rejects_wrong_digest_or_permission_denial(
    capture: Capture, packed: PackedArchive
) -> None:
    bucket = _Bucket()
    store = _store(bucket)
    path, stats = packed
    with pytest.raises(ValueError, match='differs from its measurements'):
        store.stage(capture, path, {**stats, 'archive_sha256': '0' * 64}, CAPTURED_AT)
    bucket.deny_writes = True
    with pytest.raises(Forbidden):
        store.stage(capture, path, stats, CAPTURED_AT)
    assert not bucket.objects


def test_store_rejects_production_bucket() -> None:
    bucket = _Bucket()
    bucket.name = 'production-example'
    with pytest.raises(ValueError, match='staging workspace archive bucket'):
        _store(bucket)


def test_missing_pointer_after_write_keeps_staging(capture, packed, monkeypatch):
    bucket = _Bucket()
    store = _store(bucket)
    store.stage(capture, *packed, CAPTURED_AT)
    staging_name = bucket.writes[0]

    def drop_pointer(operation, name):
        if operation == 'write' and '/by-conversation/' in name:
            del bucket.objects[name]

    with monkeypatch.context() as patch:
        patch.setattr(bucket, 'after', drop_pointer)
        with pytest.raises(ValueError, match='publication failed verification'):
            store.publish(capture)
    assert staging_name in bucket.objects
    with pytest.raises(ValueError, match='document failed verification'):
        store.staged(capture)
    record = store.publish(capture)
    assert store.verified(capture, archive_receipt(record))
    assert staging_name not in bucket.objects
    assert bucket.rewrites == 1


def test_pause_receipt_is_versioned_and_verified(capture, packed):
    paused = capture.requested_at - timedelta(seconds=1)

    def checkpoint(stamp):
        return replace(
            capture,
            paused_at=stamp,
            key=Capture.key_for(
                capture.conversation_id, capture.sandbox_id, capture.runtime_id, stamp
            ),
        )

    first = checkpoint(paused)
    assert first.key != capture.key
    assert first.key != checkpoint(paused + timedelta(seconds=1)).key
    assert Capture.from_dict(first.to_dict()) == first
    with pytest.raises(ValueError):
        replace(capture, paused_at=paused)
    with pytest.raises(ValueError):
        replace(first, runtime_id='replacement')
    with pytest.raises(ValueError):
        checkpoint(capture.requested_at + timedelta(seconds=1))
    bucket = _Bucket()
    store = _store(bucket)
    path, stats = packed
    store.stage(first, path, stats, CAPTURED_AT)
    record = store.publish(first)
    assert record['source']['storage_source'] == 'sandbox_pause'
    assert record['source']['paused_at'] == paused.isoformat()
    assert 'snapshot_creation_time' not in record['source']
    receipt = archive_receipt(record)
    assert store.verified(first, receipt)
    assert not store.verified(first, {**receipt, 'archive_generation': '999'})
    assert not store.verified(capture, receipt)
    store.erase(first, receipt)
    assert not bucket.objects
    assert not store.verified(first, receipt)
