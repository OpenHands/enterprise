"""Receive trajectory journal batches from sandboxes."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from time import monotonic
from typing import Annotated, Any
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError

from openhands.app_server.config import get_global_config
from openhands.app_server.event.aws_event_service import AwsEventServiceInjector
from openhands.app_server.event.google_cloud_event_service import (
    GoogleCloudEventServiceInjector,
)
from openhands.app_server.event_callback.webhook_router import (
    sandbox_conversation,
    valid_sandbox,
)
from openhands.app_server.sandbox.sandbox_store import CALLBACK_KEY_HEADER
from openhands.app_server.trajectory_archive import (
    CaptureStore,
    SegmentConflict,
    StorageConfig,
    UnsupportedStorage,
    trajectory_capture_enabled,
)

router = APIRouter(prefix='/webhooks/trajectories')
logger = logging.getLogger(__name__)

_SLOTS = 8
_slots = asyncio.Semaphore(_SLOTS)
_executor = ThreadPoolExecutor(_SLOTS, thread_name_prefix='trajectory-store')
_MAX_BATCH_BYTES = 4 * 2**20
_MAX_ROW_BYTES = 32 * 2**20
_MAX_BATCH_ROWS = 1000
_BODY_TIMEOUT = 60
_RETRY_AFTER = '5'
_STORAGE_ERRORS = (BotoCoreError, ClientError, GoogleAPIError, GoogleAuthError, OSError)
_ROW_KEYS = frozenset({'v', 'seq', 'id', 'kind', 'time', 'run_id', 'data', 'payloads'})
_ENVELOPE_KEYS = _ROW_KEYS - {'data', 'payloads'}
_MILESTONES = frozenset({'capture_start', 'capture_gap', 'capture_end'})
# Parsing costs up to ~24 bytes of memory per byte, so larger rows get an envelope check.
_PARSED_ROW_BYTES = 256 * 2**10
_ENVELOPE_BYTES = 4096
# Rows can arrive before the start or the lifecycle webhook saves the conversation.
_UNREGISTERED_SECONDS = 600
_MAX_UNREGISTERED = 10_000
_unregistered: dict[UUID, float] = {}

SessionKey = Annotated[
    str, Depends(APIKeyHeader(name='X-Session-API-Key', auto_error=False))
]
CallbackKey = Annotated[
    str, Depends(APIKeyHeader(name=CALLBACK_KEY_HEADER, auto_error=False))
]


def _gone(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_410_GONE, detail)


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail,
        headers={'Retry-After': _RETRY_AFTER},
    )


def _not_registered(conversation_id: UUID) -> HTTPException:
    now = monotonic()
    first_seen = _unregistered.setdefault(conversation_id, now)
    if len(_unregistered) > _MAX_UNREGISTERED:
        del _unregistered[next(iter(_unregistered))]
    if now - first_seen >= _UNREGISTERED_SECONDS:
        return _gone('Conversation was never registered')
    return _unavailable('Conversation is not registered yet')


def _too_large() -> HTTPException:
    return HTTPException(
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, 'Trajectory batch is too large'
    )


def _storage_config() -> StorageConfig:
    event = get_global_config().event
    if isinstance(event, AwsEventServiceInjector):
        return StorageConfig('s3', event.bucket_name, event.endpoint_url)
    if isinstance(event, GoogleCloudEventServiceInjector):
        return StorageConfig('gcs', event.bucket_name)
    raise _gone('Trajectory storage is unsupported')


@asynccontextmanager
async def _receiver_slot() -> AsyncIterator[StorageConfig]:
    if not trajectory_capture_enabled():
        raise _gone('Trajectory capture is disabled')
    config = _storage_config()
    if _slots.locked():
        raise _unavailable('Trajectory receiver is busy')
    async with _slots:
        yield config


async def _capture(
    request: Request,
    conversation_id: UUID,
    capture_id: UUID,
    session_api_key: str,
    callback_key: str,
    config: StorageConfig,
) -> CaptureStore:
    sandbox = await valid_sandbox(request, session_api_key, callback_key)
    try:
        info = await sandbox_conversation(conversation_id, sandbox, allow_missing=False)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise _not_registered(conversation_id) from exc
        raise
    _unregistered.pop(conversation_id, None)
    if not info.created_by_user_id:
        raise _gone('Conversation has no owner')
    prefix = (
        f'users/{info.created_by_user_id}/trajectories/'
        f'{conversation_id.hex}/{capture_id.hex}'
    )
    return CaptureStore(config, prefix)


async def _read_batch(request: Request) -> bytes:
    body = bytearray()
    try:
        async with asyncio.timeout(_BODY_TIMEOUT):
            async for chunk in request.stream():
                body += chunk
                if len(body) > _MAX_ROW_BYTES:
                    raise _too_large()
    except TimeoutError as exc:
        raise _unavailable('Trajectory batch upload timed out') from exc
    rows = body.count(b'\n')
    if rows > _MAX_BATCH_ROWS or (rows > 1 and len(body) > _MAX_BATCH_BYTES):
        raise _too_large()
    if not body.endswith(b'\n') or body.startswith(b'\n') or b'\n\n' in body:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            'Trajectory batch must be newline-terminated rows',
        )
    return bytes(body)


def _not_json(constant: str) -> None:
    raise ValueError(f'{constant} is not JSON')


def _is_row(row: Any, seq: int) -> bool:
    return (
        type(row) is dict
        and row.keys() == _ROW_KEYS
        and type(row['v']) is int
        and row['v'] == 1
        and type(row['seq']) is int
        and row['seq'] == seq
        and all(
            isinstance(row[key], str) and row[key] for key in ('id', 'kind', 'time')
        )
        and (row['run_id'] is None or isinstance(row['run_id'], str))
        and isinstance(row['data'], dict)
        and isinstance(row['payloads'], dict)
    )


def _load_row(body: bytes, start: int, end: int) -> Any:
    if end - start <= _PARSED_ROW_BYTES:
        return json.loads(body[start:end], parse_constant=_not_json)
    data = body.find(b',"data":{', start, start + _ENVELOPE_BYTES)
    if (
        data < 0
        or body.rfind(b',"payloads":{', data, end) < 0
        or not body.endswith(b'}}', start, end)
    ):
        raise ValueError('Trajectory row has no v1 envelope')
    envelope = json.loads(body[start:data] + b'}', parse_constant=_not_json)
    if type(envelope) is not dict or envelope.keys() != _ENVELOPE_KEYS:
        raise ValueError('Trajectory row has no v1 envelope')
    return {**envelope, 'data': {}, 'payloads': {}}


class _NotJournalRows(Exception):
    pass


def _check_batch(
    body: bytes, first: int, conversation: str, capture: str
) -> list[dict[str, Any]]:
    """Check the rows; return the capture_start, capture_gap and capture_end rows."""
    milestones = []
    start, seq = 0, first
    while start < len(body):
        end = body.index(b'\n', start)
        try:
            row = _load_row(body, start, end)
        except (ValueError, RecursionError) as exc:
            raise _NotJournalRows(
                f'Trajectory row {seq} is not a v1 journal row'
            ) from exc
        if not _is_row(row, seq):
            raise _NotJournalRows(f'Trajectory row {seq} is not a v1 journal row')
        if (row['kind'] == 'capture_start') != (seq == 1):
            raise _NotJournalRows(
                'Trajectory capture_start must be row 1, and only row 1'
            )
        named = (row['data'].get('conversation_id'), row['data'].get('capture_id'))
        if seq == 1 and named != (conversation, capture):
            raise _NotJournalRows('Trajectory capture_start names another capture')
        if row['kind'] in _MILESTONES:
            milestones.append(row)
        start, seq = end + 1, seq + 1
    return milestones


async def _check_rows(
    body: bytes, first: int, conversation_id: UUID, capture_id: UUID
) -> list[dict[str, Any]]:
    try:
        return await asyncio.get_running_loop().run_in_executor(
            _executor, _check_batch, body, first, conversation_id.hex, capture_id.hex
        )
    except _NotJournalRows as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


def _text(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    return value[:64] if isinstance(value, str) else None


def _log_milestones(
    milestones: list[dict[str, Any]], conversation_id: UUID, capture_id: UUID
) -> None:
    for row in milestones:
        data = row['data']
        extra = {
            'conversation_id': conversation_id.hex,
            'capture_id': capture_id.hex,
            'trajectory_row': row['kind'],
            'trajectory_seq': row['seq'],
        }
        if row['kind'] == 'capture_gap':
            extra['gap_kind'] = _text(data, 'kind')
            extra['gap_error_type'] = _text(data, 'error_type')
            logger.warning('trajectory:capture_gap', extra=extra)
        else:
            if row['kind'] == 'capture_start':
                extra['capture_reason'] = _text(data, 'reason')
                extra['sdk_version'] = _text(data, 'sdk_version')
            logger.info('trajectory:%s', row['kind'], extra=extra)


async def _store[T](call: Callable[..., T], *args: Any) -> T:
    try:
        return await asyncio.get_running_loop().run_in_executor(_executor, call, *args)
    except SegmentConflict as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            'Trajectory rows differ from the stored range',
        ) from exc
    except UnsupportedStorage as exc:
        logger.error('Trajectory storage rejects conditional writes')
        raise _gone('Trajectory storage is unsupported') from exc
    except _STORAGE_ERRORS as exc:
        logger.warning('Trajectory storage failed: %s', type(exc).__name__)
        raise _unavailable('Trajectory storage is unavailable') from exc


@router.get('/{conversation_id}/{capture_id}')
async def get_acked_through(
    request: Request,
    conversation_id: UUID,
    capture_id: UUID,
    session_api_key: SessionKey,
    callback_key: CallbackKey,
) -> dict[str, int]:
    async with _receiver_slot() as config:
        capture = await _capture(
            request, conversation_id, capture_id, session_api_key, callback_key, config
        )
        return {'acked_through': await _store(capture.acked_through)}


@router.post('/{conversation_id}/{capture_id}')
async def post_rows(
    request: Request,
    conversation_id: UUID,
    capture_id: UUID,
    first: Annotated[int, Query(ge=1)],
    session_api_key: SessionKey,
    callback_key: CallbackKey,
) -> JSONResponse:
    async with _receiver_slot() as config:
        capture = await _capture(
            request, conversation_id, capture_id, session_api_key, callback_key, config
        )
        body = await _read_batch(request)
        milestones = await _check_rows(body, first, conversation_id, capture_id)
        ack = await _store(capture.append, first, body)
    if ack.stored:
        _log_milestones(milestones, conversation_id, capture_id)
    return JSONResponse(
        {'acked_through': ack.acked_through},
        status_code=status.HTTP_200_OK if ack.stored else status.HTTP_409_CONFLICT,
    )
