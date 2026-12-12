"""Store trajectory journal batches next to the event store."""

import json
import logging
import os
from dataclasses import dataclass
from functools import cache
from typing import Any, Literal, Protocol

import boto3
import botocore.config
from botocore.exceptions import ClientError
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud import storage

logger = logging.getLogger(__name__)

TRAJECTORY_SPOOL = '/var/openhands/trajectories'
_TIMEOUT = (5.0, 30.0)


def trajectory_capture_enabled() -> bool:
    return os.getenv('TRAJECTORY_CAPTURE_ENABLED', 'false').lower() in ('true', '1')


def trajectory_upload_env(webhook_url: str) -> dict[str, str]:
    if not trajectory_capture_enabled():
        return {}
    return {
        'OPENHANDS_TRAJECTORY_CLOUD_URL': webhook_url,
        'OPENHANDS_TRAJECTORY_SPOOL': TRAJECTORY_SPOOL,
    }


class UnsupportedStorage(Exception):
    """The store rejects conditional writes."""


class SegmentConflict(Exception):
    """A stored segment holds different rows for the same range."""


class _Bucket(Protocol):
    def read(self, key: str) -> tuple[bytes, Any] | None: ...

    def create(self, key: str, data: bytes) -> bytes | None:
        """Write a new object; return the existing bytes instead if it exists."""
        ...

    def replace(self, key: str, data: bytes, version: Any) -> bool:
        """Write only if the object is still at `version`."""
        ...


class _GoogleCloudBucket:
    def __init__(self, bucket: storage.Bucket) -> None:
        self._bucket = bucket

    def read(self, key: str) -> tuple[bytes, Any] | None:
        blob = self._bucket.blob(key)
        try:
            data = blob.download_as_bytes(timeout=_TIMEOUT, retry=None)
        except NotFound:
            return None
        if blob.generation is None:
            raise OSError('Trajectory object has no generation')
        return data, blob.generation

    def create(self, key: str, data: bytes) -> bytes | None:
        if self._write(key, data, 0):
            return None
        existing = self.read(key)
        if existing is None:
            raise OSError('Trajectory object vanished')
        return existing[0]

    def replace(self, key: str, data: bytes, version: Any) -> bool:
        return self._write(key, data, version or 0)

    def _write(self, key: str, data: bytes, generation: int) -> bool:
        try:
            self._bucket.blob(key).upload_from_string(
                data,
                if_generation_match=generation,
                timeout=_TIMEOUT,
                retry=None,
            )
        except PreconditionFailed:
            return False
        return True


class _S3Bucket:
    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def read(self, key: str) -> tuple[bytes, Any] | None:
        try:
            result = self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if exc.response['Error']['Code'] == 'NoSuchKey':
                return None
            raise
        with result['Body'] as body:
            return body.read(), result['ETag']

    def create(self, key: str, data: bytes) -> bytes | None:
        if self._write(key, data, IfNoneMatch='*'):
            return None
        existing = self.read(key)
        if existing is None:
            raise OSError('Trajectory object vanished')
        return existing[0]

    def replace(self, key: str, data: bytes, version: Any) -> bool:
        if version is None:
            return self._write(key, data, IfNoneMatch='*')
        return self._write(key, data, IfMatch=version)

    def _write(self, key: str, data: bytes, **condition: str) -> bool:
        try:
            self._client.put_object(
                Bucket=self._bucket, Key=key, Body=data, **condition
            )
        except ClientError as exc:
            status = exc.response['ResponseMetadata']['HTTPStatusCode']
            # 409 is S3's answer to a concurrent conditional write.
            if status in (409, 412):
                return False
            if status == 501:
                raise UnsupportedStorage from exc
            raise
        return True


@dataclass(frozen=True)
class StorageConfig:
    kind: Literal['gcs', 's3']
    bucket: str
    endpoint_url: str | None = None


@cache
def _bucket(config: StorageConfig) -> _Bucket:
    if config.kind == 's3':
        client = boto3.session.Session().client(
            's3',
            endpoint_url=config.endpoint_url,
            config=botocore.config.Config(
                connect_timeout=_TIMEOUT[0],
                read_timeout=_TIMEOUT[1],
                retries={'mode': 'standard', 'total_max_attempts': 1},
            ),
        )
        return _S3Bucket(client, config.bucket)
    return _GoogleCloudBucket(storage.Client().bucket(config.bucket))


@dataclass(frozen=True)
class Ack:
    stored: bool
    acked_through: int


@dataclass(frozen=True)
class CaptureStore:
    config: StorageConfig
    prefix: str

    def acked_through(self) -> int:
        return self._head()[0]

    def append(self, first: int, body: bytes) -> Ack:
        acked, version = self._head()
        if first != acked + 1:
            return Ack(False, acked)
        last = first + body.count(b'\n') - 1
        bucket = _bucket(self.config)
        key = f'{self.prefix}/segments/{first:012d}-{last:012d}.ndjson'
        existing = bucket.create(key, body)
        if existing is not None and existing != body:
            logger.warning('Trajectory segment %s holds different rows', key)
            raise SegmentConflict
        head = json.dumps({'acked_through': last}).encode()
        if bucket.replace(f'{self.prefix}/head.json', head, version):
            return Ack(True, last)
        current = self.acked_through()
        return Ack(current >= last, current)

    def _head(self) -> tuple[int, Any]:
        found = _bucket(self.config).read(f'{self.prefix}/head.json')
        if found is None:
            return 0, None
        data, version = found
        return json.loads(data)['acked_through'], version
