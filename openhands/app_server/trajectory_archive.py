import hashlib
import logging
from collections.abc import Iterable
from copy import copy, deepcopy
from functools import lru_cache
from itertools import batched
from math import ceil
from pathlib import PurePosixPath
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeAlias

from botocore.exceptions import BotoCoreError, ClientError
from google.api_core.exceptions import (
    GoogleAPICallError,
    GoogleAPIError,
    NotFound,
    PreconditionFailed,
)
from google.cloud import storage

if TYPE_CHECKING:
    from openhands.agent_server.persistence.trajectory_archive import (
        Head,
        ObjectRef,
    )

logger = logging.getLogger(__name__)


class _ArchivePrefix:
    def __init__(self, prefix: str) -> None:
        self._prefix = prefix.rstrip('/')
        if self._prefix:
            self._check_key(self._prefix)

    @staticmethod
    def _check_key(key: str) -> None:
        path = PurePosixPath(key)
        if (
            not path.parts
            or path.is_absolute()
            or '..' in path.parts
            or str(path) != key
            or any(char in key for char in '\\#?*[]')
        ):
            raise ValueError('Invalid trajectory object key')

    def _key(self, key: str) -> str:
        self._check_key(key)
        return f'{self._prefix}/{key}' if self._prefix else key


class GoogleCloudArchive(_ArchivePrefix):
    def __init__(self, bucket: storage.Bucket, prefix: str) -> None:
        super().__init__(prefix)
        self._bucket = bucket

    def _blob(self, key: str, generation: int | None = None) -> storage.Blob:
        return self._bucket.blob(self._key(key), generation=generation)

    def child_prefixes(self) -> Iterable[str]:
        prefix = f'{self._prefix}/'
        listing = self._bucket.list_blobs(prefix=prefix, delimiter='/', timeout=30)
        for page in listing.pages:
            for child in page.prefixes:
                yield child.removeprefix(prefix).rstrip('/')

    def put(self, key: str, data: bytes) -> 'ObjectRef':
        from openhands.agent_server.persistence.trajectory_archive import ObjectRef

        blob = self._blob(key)
        try:
            blob.upload_from_string(data, if_generation_match=0, timeout=30)
        except PreconditionFailed:
            existing = self.head(key)
            if existing is None:
                raise OSError('Trajectory object disappeared during publish') from None
            if existing.data != data:
                raise ValueError('Immutable trajectory object conflicts') from None
            generation = existing.revision
        else:
            if blob.generation is None:
                raise ValueError('Trajectory object is missing its generation')
            generation = str(blob.generation)
        return ObjectRef(
            key=key,
            generation=generation,
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
        )

    def get(self, ref: 'ObjectRef') -> bytes:
        if ref.generation is None:
            raise ValueError('A generation is required to read a GCS trajectory')
        return self._read_generation(ref.key, int(ref.generation))

    def _read_generation(self, key: str, generation: int) -> bytes:
        try:
            return self._blob(key, generation).download_as_bytes(
                if_generation_match=generation, raw_download=True, timeout=30
            )
        except GoogleAPICallError as exc:
            if exc.code not in (404, 410, 412):
                raise
            raise FileNotFoundError('Pinned trajectory object is unavailable') from exc
        except OSError as exc:
            raise GoogleAPIError('GCS trajectory read was interrupted') from exc

    def check_pins(self, refs: Iterable['ObjectRef']) -> None:
        from openhands.agent_server.persistence.trajectory_archive import ArchiveGap

        for group in batched(refs, 100):
            try:
                with self._bucket.client.batch():
                    blobs = [self._reload_pin(ref) for ref in group]
            except GoogleAPICallError as exc:
                if exc.code not in (404, 410, 412):
                    raise
                raise ArchiveGap('Pinned trajectory segment is unavailable') from exc
            for ref, blob in zip(group, blobs, strict=True):
                if str(blob.generation) != ref.generation or blob.size != ref.size:
                    raise ArchiveGap(f'Pinned trajectory segment differs for {ref.key}')

    def _reload_pin(self, ref: 'ObjectRef') -> storage.Blob:
        if ref.generation is None:
            raise ValueError('A generation is required to read a GCS trajectory')
        generation = int(ref.generation)
        blob = self._blob(ref.key, generation)
        blob.reload(if_generation_match=generation, timeout=30)
        return blob

    def head(self, key: str) -> 'Head | None':
        from openhands.agent_server.persistence.trajectory_archive import Head

        blob = self._blob(key)
        try:
            blob.reload(timeout=30)
        except NotFound:
            # Object and bucket lookups share 404. Listing only needs object IAM.
            next(
                iter(
                    self._bucket.list_blobs(prefix=blob.name, max_results=1, timeout=30)
                ),
                None,
            )
            return None
        generation = blob.generation
        if generation is None:
            raise ValueError('Trajectory object is missing its generation')
        try:
            data = self._read_generation(key, generation)
        except FileNotFoundError as exc:
            raise OSError('Trajectory head changed during read') from exc
        return Head(str(generation), data)

    def advance(self, key: str, previous: 'Head | None', data: bytes) -> None:
        generation = int(previous.revision) if previous else 0
        try:
            self._blob(key).upload_from_string(
                data, if_generation_match=generation, timeout=30
            )
        except PreconditionFailed as exc:
            current = self.head(key)
            if current is None or current.data != data:
                raise OSError('Trajectory head changed during publish') from exc


class S3Archive(_ArchivePrefix):
    def __init__(self, client: Any, bucket: str, prefix: str) -> None:
        super().__init__(prefix)
        self._client = client
        self._bucket = bucket

    def child_prefixes(self) -> Iterable[str]:
        prefix = f'{self._prefix}/'
        listing = self._client.get_paginator('list_objects_v2')
        for page in listing.paginate(Bucket=self._bucket, Prefix=prefix, Delimiter='/'):
            for child in page.get('CommonPrefixes', ()):
                yield child['Prefix'].removeprefix(prefix).rstrip('/')

    def _read(self, key: str, **condition: str) -> tuple[dict, bytes]:
        result = self._client.get_object(
            Bucket=self._bucket, Key=self._key(key), **condition
        )
        with result['Body'] as stream:
            return result, stream.read()

    def _write(self, key: str, data: bytes, **condition: str) -> dict:
        return self._client.put_object(
            Bucket=self._bucket, Key=self._key(key), Body=data, **condition
        )

    def put(self, key: str, data: bytes) -> 'ObjectRef':
        from openhands.agent_server.persistence.trajectory_archive import ObjectRef

        try:
            result = self._write(key, data, IfNoneMatch='*')
        except ClientError as exc:
            if exc.response['ResponseMetadata']['HTTPStatusCode'] != 412:
                raise
            result, existing = self._read(key)
            if existing != data:
                raise ValueError('Immutable trajectory object conflicts') from exc
        version = result.get('VersionId')
        revision = (
            f'version:{version}' if version and version != 'null' else result['ETag']
        )
        return ObjectRef(
            key=key,
            generation=revision,
            sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
        )

    def get(self, ref: 'ObjectRef') -> bytes:
        if ref.generation is None:
            raise ValueError('A revision is required to read an S3 trajectory')
        if ref.generation.startswith('version:'):
            revision = ref.generation.removeprefix('version:')
            response_key = 'VersionId'
            condition = {'VersionId': revision}
        else:
            revision = ref.generation
            response_key = 'ETag'
            condition = {'IfMatch': revision}
        try:
            result, data = self._read(ref.key, **condition)
        except ClientError as exc:
            if exc.response['Error']['Code'] in (
                'NoSuchKey',
                'NoSuchVersion',
            ) or exc.response['ResponseMetadata']['HTTPStatusCode'] in (410, 412):
                raise FileNotFoundError(
                    'Pinned trajectory object is unavailable'
                ) from exc
            raise
        if result.get(response_key) != revision:
            raise FileNotFoundError('Pinned trajectory object is unavailable')
        return data

    def check_pins(self, refs: Iterable['ObjectRef']) -> None:
        from openhands.agent_server.persistence.trajectory_archive import (
            ArchiveGap,
            verified_bytes,
        )

        for ref in refs:
            if ref.generation is None or not ref.generation.startswith('version:'):
                verified_bytes(self, ref)
                continue
            version = ref.generation.removeprefix('version:')
            try:
                metadata = self._client.head_object(
                    Bucket=self._bucket, Key=self._key(ref.key), VersionId=version
                )
            except ClientError as exc:
                if exc.response['ResponseMetadata']['HTTPStatusCode'] not in (
                    404,
                    405,
                    410,
                    412,
                ):
                    raise
                raise ArchiveGap(
                    f'Pinned trajectory segment is unavailable: {ref.key}'
                ) from exc
            if (
                metadata.get('VersionId') != version
                or metadata.get('ContentLength') != ref.size
            ):
                raise ArchiveGap(f'Pinned trajectory segment differs for {ref.key}')

    def head(self, key: str) -> 'Head | None':
        from openhands.agent_server.persistence.trajectory_archive import Head

        try:
            result, data = self._read(key)
        except ClientError as exc:
            if exc.response['Error']['Code'] == 'NoSuchKey':
                return None
            raise
        return Head(result['ETag'], data)

    def advance(self, key: str, previous: 'Head | None', data: bytes) -> None:
        condition = {'IfMatch': previous.revision} if previous else {'IfNoneMatch': '*'}
        try:
            self._write(key, data, **condition)
        except ClientError as exc:
            if exc.response['ResponseMetadata']['HTTPStatusCode'] != 412:
                raise
            current = self.head(key)
            if current is None or current.data != data:
                raise OSError('Trajectory head changed during publish') from exc


_S3_FAILED_PROBE_TTL = 60
_S3_PROBE_ERROR_TTL = 2
_s3_probe_cache_lock = Lock()
_S3ProbeError: TypeAlias = ClientError | BotoCoreError | OSError


class S3ConditionalWritesUnsupported(OSError):
    def __init__(self, retry_at: float) -> None:
        super().__init__('Trajectory storage requires conditional S3 writes')
        self.retry_at = retry_at

    @property
    def retry_after(self) -> int:
        return max(1, ceil(self.retry_at - monotonic()))


class _S3ProbeState:
    def __init__(self) -> None:
        self.lock = Lock()
        self.supported = False
        self.failure: tuple[float, _S3ProbeError] | None = None


@lru_cache(maxsize=32)
def _s3_probe_state(_client: Any, _bucket: str) -> _S3ProbeState:
    return _S3ProbeState()


def _copy_probe_error(error: _S3ProbeError) -> _S3ProbeError:
    if isinstance(error, S3ConditionalWritesUnsupported):
        return S3ConditionalWritesUnsupported(error.retry_at)
    if isinstance(error, ClientError):
        # Botocore's copy protocol loses generated ClientError subclasses.
        return type(error)(deepcopy(error.response), error.operation_name)
    return copy(error)


def require_s3_conditional_writes(client: Any, bucket: str) -> None:
    with _s3_probe_cache_lock:
        state = _s3_probe_state(client, bucket)
    with state.lock:
        if state.supported:
            return
        if state.failure is not None:
            retry_at, error = state.failure
            if monotonic() < retry_at:
                raise _copy_probe_error(error)
            state.failure = None
        try:
            state.supported = _probe_s3_conditional_writes(client, bucket)
        except (BotoCoreError, ClientError, OSError) as exc:
            state.failure = (monotonic() + _S3_PROBE_ERROR_TTL, _copy_probe_error(exc))
            raise
        if not state.supported:
            retry_at = monotonic() + _S3_FAILED_PROBE_TTL
            error = S3ConditionalWritesUnsupported(retry_at)
            state.failure = (retry_at, error)
            logger.error(
                'Trajectory archive storage requires S3 conditional writes. '
                'The backend ignored a write precondition.'
            )
            raise _copy_probe_error(error)


def _probe_s3_conditional_writes(client: Any, bucket: str) -> bool:
    probe = dict(
        Bucket=bucket, Key='trajectory-pilot/conditional-write-probe', Body=b'1'
    )
    try:
        client.put_object(**probe, IfNoneMatch='*')
    except ClientError as exc:
        if exc.response['ResponseMetadata']['HTTPStatusCode'] != 412:
            raise

    for condition in (
        {'IfNoneMatch': '*'},
        {'IfMatch': '"00000000000000000000000000000000"'},
    ):
        try:
            client.put_object(**probe, **condition)
        except ClientError as exc:
            if exc.response['ResponseMetadata']['HTTPStatusCode'] != 412:
                raise
        else:
            return False
    return True
