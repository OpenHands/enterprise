"""Receive trajectory journal batches from sandboxes."""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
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

SessionKey = Annotated[
    str, Depends(APIKeyHeader(name='X-Session-API-Key', auto_error=False))
]


def _gone(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_410_GONE, detail)


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail,
        headers={'Retry-After': _RETRY_AFTER},
    )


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
    config: StorageConfig,
) -> CaptureStore:
    sandbox = await valid_sandbox(request, session_api_key)
    try:
        info = await sandbox_conversation(conversation_id, sandbox, allow_missing=False)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise _unavailable('Conversation is not registered yet') from exc
        raise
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
) -> dict[str, int]:
    async with _receiver_slot() as config:
        capture = await _capture(
            request, conversation_id, capture_id, session_api_key, config
        )
        return {'acked_through': await _store(capture.acked_through)}


@router.post('/{conversation_id}/{capture_id}')
async def post_rows(
    request: Request,
    conversation_id: UUID,
    capture_id: UUID,
    first: Annotated[int, Query(ge=1)],
    session_api_key: SessionKey,
) -> JSONResponse:
    async with _receiver_slot() as config:
        capture = await _capture(
            request, conversation_id, capture_id, session_api_key, config
        )
        body = await _read_batch(request)
        ack = await _store(capture.append, first, body)
    return JSONResponse(
        {'acked_through': ack.acked_through},
        status_code=status.HTTP_200_OK if ack.stored else status.HTTP_409_CONFLICT,
    )
