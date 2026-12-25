from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, TypedDict

from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud.storage.blob import Blob
from google.cloud.storage.bucket import Bucket
from google.cloud.storage.retry import DEFAULT_RETRY

from server.workspace_capture.contract import Capture, destination

_TIMEOUT = (3, 10)
_RETRY = DEFAULT_RETRY.with_timeout(10).with_delay(initial=0.25, maximum=2)
_SHA256 = re.compile(r'[0-9a-f]{64}')


class _ArchiveStats(TypedDict):
    archive_sha256: str
    archive_bytes: int
    uncompressed_bytes: int
    file_count: int


def _stats(values: Mapping[str, int | str]) -> _ArchiveStats:
    stats = _ArchiveStats(
        archive_sha256=str(values['archive_sha256']),
        archive_bytes=int(values['archive_bytes']),
        uncompressed_bytes=int(values['uncompressed_bytes']),
        file_count=int(values['file_count']),
    )
    if (
        not _SHA256.fullmatch(stats['archive_sha256'])
        or stats['archive_bytes'] <= 0
        or stats['uncompressed_bytes'] < 0
        or stats['file_count'] < 0
    ):
        raise ValueError('Invalid capture archive measurements')
    return stats


def _identity(capture: Capture) -> dict[str, str]:
    identity = capture.to_dict()
    identity['snapshot_key'] = identity.pop('key')
    identity['storage_source'] = (
        'sandbox_pause' if capture.paused_at is not None else 'conversation_delete'
    )
    return identity


def _matches(blob: Blob | None, expected: Mapping[str, str]) -> bool:
    if blob is None:
        return False
    metadata = blob.metadata or {}
    return all(metadata.get(key) == value for key, value in expected.items())


def _staging_name(capture: Capture) -> str:
    kind = 'sandbox-pause' if capture.paused_at is not None else 'conversation-delete'
    return f'{destination().prefix}/staging/{kind}/{capture.key}/workspace.tar.gz'


def _record_name(capture: Capture) -> str:
    return f'{destination().prefix}/workspace/{capture.key}.json'


def _archive_name(digest: str) -> str:
    if not _SHA256.fullmatch(digest):
        raise ValueError('Invalid capture archive digest')
    return f'{destination().prefix}/archives/sha256/{digest[:2]}/{digest}.tar.gz'


def _pointer_name(capture: Capture, stamp: str) -> str:
    return f'{destination().prefix}/by-conversation/{capture.conversation_id.hex}/{stamp}-{capture.key}.json'


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError('Capture time must include a time zone')
    return value.astimezone(UTC)


def _stamp(captured_at: str) -> str:
    return _utc(datetime.fromisoformat(captured_at)).strftime('%Y%m%dT%H%M%SZ')


def _generation(blob: Blob) -> int:
    if not blob.generation or not blob.metageneration:
        raise ValueError('Missing capture object generation')
    return int(blob.generation)


def _check_archive(blob: Blob | None, metadata: Mapping[str, str]) -> Blob:
    if (
        blob is None
        or not _matches(blob, metadata)
        or blob.size != _stats(metadata)['archive_bytes']
        or blob.md5_hash != metadata['archive_md5']
    ):
        raise ValueError('Capture archive failed verification')
    _generation(blob)
    return blob


def _archive_generation(metadata: Mapping[str, str]) -> int:
    generation = int(metadata['archive_generation'])
    if generation <= 0:
        raise ValueError('Invalid capture archive generation')
    return generation


def archive_receipt(record: dict[str, Any]) -> dict[str, str]:
    return {
        'archive_sha256': record['workspace']['archive_sha256'],
        'archive_generation': record['workspace']['archive_generation'],
        'captured_at': record['source']['captured_at'],
    }


def _encode(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


class RawStore:
    def __init__(self, bucket: Bucket) -> None:
        if bucket.name != destination().bucket:
            raise ValueError('Capture requires the staging workspace archive bucket')
        self._bucket = bucket

    def _get(self, name: str, generation: int | None = None) -> Blob | None:
        return self._bucket.get_blob(
            name, generation=generation, timeout=_TIMEOUT, retry=_RETRY
        )

    def _delete(self, blob: Blob) -> None:
        try:
            blob.delete(
                if_generation_match=_generation(blob),
                if_metageneration_match=blob.metageneration,
                timeout=_TIMEOUT,
                retry=_RETRY,
            )
        except NotFound:
            return

    def staged(self, capture: Capture) -> bool:
        completion = self._get(_record_name(capture))
        if completion is not None:
            self._publication(capture, completion, completed=True)
            return True
        staging = self._get(_staging_name(capture))
        if staging is None:
            return False
        metadata = self._owned(staging, capture)
        _check_archive(staging, metadata)
        _stamp(metadata['captured_at'])
        return True

    def verified(self, capture: Capture, receipt: dict[str, str]) -> bool:
        completion = self._get(_record_name(capture))
        if completion is None:
            return False
        try:
            record = self._publication(capture, completion, completed=True)
        except (KeyError, ValueError, NotFound, PreconditionFailed):
            return False
        return archive_receipt(record) == receipt

    def stage(
        self,
        capture: Capture,
        path: Path,
        stats: dict[str, int | str],
        captured_at: datetime,
        *,
        source_kind: str = '',
        source_uid: str = '',
    ) -> None:
        if self.staged(capture):
            return
        measured = _stats(stats)
        staging = self._bucket.blob(_staging_name(capture))
        sha256 = hashlib.sha256()
        md5 = hashlib.md5(usedforsecurity=False)
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                sha256.update(block)
                md5.update(block)
            if (
                stream.tell() != measured['archive_bytes']
                or sha256.hexdigest() != measured['archive_sha256']
            ):
                raise ValueError('Capture archive differs from its measurements')
            checksum = base64.b64encode(md5.digest()).decode('ascii')
            metadata = {
                **_identity(capture),
                **{key: str(value) for key, value in measured.items()},
                'captured_at': _utc(captured_at).isoformat(),
                'archive_md5': checksum,
            }
            if source_kind:
                metadata['input_kind'] = source_kind
            if source_uid:
                metadata['input_uid'] = source_uid
            staging.metadata = metadata
            staging.md5_hash = checksum
            try:
                # The server validates md5Hash without the SDK's unpinned delete.
                staging.upload_from_file(
                    stream,
                    rewind=True,
                    size=measured['archive_bytes'],
                    content_type='application/gzip',
                    if_generation_match=0,
                    timeout=_TIMEOUT,
                    checksum=None,
                    retry=None,
                )
            except PreconditionFailed:
                if self.staged(capture):
                    return
                raise
        _check_archive(staging, metadata)

    def _owned(self, blob: Blob, capture: Capture) -> dict[str, str]:
        if not _matches(blob, _identity(capture)):
            raise ValueError('Capture object has different provenance')
        return blob.metadata or {}

    def _copy(self, staging: Blob, name: str, metadata: dict[str, str]) -> Blob:
        existing = self._get(name)
        if existing is not None:
            return _check_archive(existing, metadata)
        archive = self._bucket.blob(name)
        archive.metadata = metadata
        archive.content_type = 'application/gzip'
        token = None
        deadline = monotonic() + 20
        try:
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError('Capture archive copy timed out')
                token, _, _ = archive.rewrite(
                    staging,
                    token=token,
                    if_generation_match=0,
                    if_source_generation_match=_generation(staging),
                    if_source_metageneration_match=staging.metageneration,
                    timeout=(3, min(10, remaining)),
                    retry=None,
                )
                if token is None:
                    break
        except PreconditionFailed:
            return _check_archive(self._get(name), metadata)
        return _check_archive(archive, metadata)

    def _document(
        self, name: str, value: dict[str, Any], metadata: dict[str, str]
    ) -> None:
        data = _encode(value)
        blob = self._bucket.blob(name)
        blob.metadata = metadata
        try:
            blob.upload_from_string(
                data,
                content_type='application/json',
                if_generation_match=0,
                timeout=_TIMEOUT,
                checksum='auto',
                retry=_RETRY,
            )
        except PreconditionFailed:
            self._check_document(self._get(name), data, metadata)

    def _check_document(
        self, blob: Blob | None, data: bytes, metadata: Mapping[str, str]
    ) -> None:
        if (
            blob is None
            or not _matches(blob, metadata)
            or blob.size != len(data)
            # Downloads overwrite cached generations with response headers.
            or self._bucket.blob(blob.name).download_as_bytes(
                raw_download=True,
                if_generation_match=_generation(blob),
                if_metageneration_match=blob.metageneration,
                timeout=_TIMEOUT,
                retry=_RETRY,
            )
            != data
        ):
            raise ValueError('Capture document failed verification')

    def _publication(
        self,
        capture: Capture,
        marker: Blob,
        *,
        completed: bool,
        repair_pointer: bool = False,
    ) -> dict[str, Any]:
        metadata = self._owned(marker, capture)
        archive_name = _archive_name(metadata['archive_sha256'])
        pointer_name, pointer = self._pointer(capture, metadata, archive_name)
        archive_metadata = {
            key: value for key, value in metadata.items() if key != 'archive_generation'
        }
        if completed:
            archive = _check_archive(
                self._get(archive_name, _archive_generation(metadata)),
                archive_metadata,
            )
        else:
            archive = self._copy(
                _check_archive(marker, archive_metadata), archive_name, archive_metadata
            )
        generation = str(_generation(archive))
        record = self._record(capture, metadata, pointer['archive_uri'], generation)
        document_metadata = {**archive_metadata, 'archive_generation': generation}
        if completed:
            self._check_document(marker, _encode(record), document_metadata)
            index = self._get(pointer_name)
            if index is None and repair_pointer:
                self._document(pointer_name, pointer, document_metadata)
                index = self._get(pointer_name)
            self._check_document(index, _encode(pointer), document_metadata)
        else:
            self._document(pointer_name, pointer, document_metadata)
            self._document(_record_name(capture), record, document_metadata)
        return record

    def _pointer(
        self, capture: Capture, metadata: Mapping[str, str], archive_name: str
    ) -> tuple[str, dict[str, str]]:
        stamp = _stamp(metadata['captured_at'])
        pointer = {
            'snapshot_key': capture.key,
            'captured_at': stamp,
            'archive_uri': f'gs://{self._bucket.name}/{archive_name}',
            'result_uri': '',
        }
        return _pointer_name(capture, stamp), pointer

    def _record(
        self,
        capture: Capture,
        metadata: Mapping[str, str],
        archive_uri: str,
        generation: str,
    ) -> dict[str, Any]:
        captured_at = metadata['captured_at']
        source: dict[str, str] = {
            'storage_source': metadata['storage_source'],
            'captured_at': captured_at,
            'created_at': captured_at,
            'requested_at': metadata['requested_at'],
            'expires_at': metadata['expires_at'],
            'sandbox_id': capture.sandbox_id,
            'runtime_id': capture.runtime_id,
            'workspace_path': capture.workspace_path,
        }
        source.update(
            {
                key: metadata[key]
                for key in ('input_kind', 'input_uid', 'paused_at')
                if key in metadata
            }
        )
        return {
            'schema_version': 1,
            'snapshot_key': capture.key,
            'runtime_id': capture.runtime_id,
            'conversation_ids': [capture.conversation_id.hex],
            'source': source,
            'workspace': {
                **_stats(metadata),
                'status': 'archived',
                'archive_uri': archive_uri,
                'archive_generation': generation,
            },
            'result_uri': '',
        }

    def publish(self, capture: Capture) -> dict[str, Any]:
        completion = self._get(_record_name(capture))
        staging = self._get(_staging_name(capture))
        if staging is not None:
            self._owned(staging, capture)
        marker = completion if completion is not None else staging
        if marker is None:
            raise ValueError('Capture has not been staged')
        record = self._publication(
            capture, marker, completed=completion is not None, repair_pointer=True
        )
        if completion is None and not self.verified(capture, archive_receipt(record)):
            raise ValueError('Capture publication failed verification')
        if staging is not None:
            self._delete(staging)
        return record

    def _erase_pinned(self, capture: Capture, receipt: dict[str, str]) -> set[str]:
        generation = _archive_generation(receipt)
        name = _archive_name(receipt['archive_sha256'])
        archive = self._get(name, generation)
        if archive is not None:
            metadata = self._owned(archive, capture)
            if (
                _generation(archive) != generation
                or metadata['archive_sha256'] != receipt['archive_sha256']
                or metadata['captured_at'] != receipt['captured_at']
            ):
                raise ValueError('Capture archive receipt changed')
            self._delete(_check_archive(archive, metadata))
        pointer_name, value = self._pointer(capture, receipt, name)
        pointer = self._get(pointer_name)
        if pointer is not None:
            self._check_document(
                pointer, _encode(value), {**_identity(capture), **receipt}
            )
            self._delete(pointer)
        return {name, pointer_name}

    def erase(self, capture: Capture, receipt: dict[str, str] | None = None) -> None:
        visited = self._erase_pinned(capture, receipt) if receipt is not None else set()
        completion = self._get(_record_name(capture))
        staging = self._get(_staging_name(capture))
        objects: list[Blob] = []
        for marker in (completion, staging):
            if marker is None:
                continue
            metadata = self._owned(marker, capture)
            archive_name = _archive_name(metadata['archive_sha256'])
            pointer_name, pointer = self._pointer(capture, metadata, archive_name)
            generation = None
            if marker is completion:
                generation = _archive_generation(metadata)
                record = self._record(
                    capture, metadata, pointer['archive_uri'], str(generation)
                )
                self._check_document(marker, _encode(record), metadata)
            else:
                # The staging object's original metadata is its only locator.
                if marker.metageneration != 1:
                    raise ValueError('Capture staging metadata changed')
                _check_archive(marker, metadata)

            archive_metadata = metadata.copy()
            archive_metadata.pop('archive_generation', None)
            pointer_blob = None
            if pointer_name not in visited:
                pointer_blob = self._get(pointer_name)
                if pointer_blob is not None:
                    if generation is None:
                        if pointer_blob.metageneration != 1:
                            raise ValueError('Capture pointer metadata changed')
                        generation = _archive_generation(
                            self._owned(pointer_blob, capture)
                        )
                    self._check_document(
                        pointer_blob,
                        _encode(pointer),
                        {**archive_metadata, 'archive_generation': str(generation)},
                    )
            if archive_name not in visited:
                archive = self._get(archive_name, generation)
                if archive is not None:
                    if generation is not None and _generation(archive) != generation:
                        raise ValueError('Capture archive generation changed')
                    objects.append(_check_archive(archive, archive_metadata))
            if pointer_blob is not None:
                objects.append(pointer_blob)
            visited.update((pointer_name, archive_name))

        for blob in (*objects, staging, completion):
            if blob is not None:
                self._delete(blob)
