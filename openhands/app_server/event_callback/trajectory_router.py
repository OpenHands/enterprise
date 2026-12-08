import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    PartialCredentialsError,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from google.api_core.exceptions import Forbidden, GoogleAPIError, NotFound, Unauthorized
from google.auth.exceptions import (
    DefaultCredentialsError,
    GoogleAuthError,
    RefreshError,
)

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.config import get_global_config
from openhands.app_server.event.aws_event_service import (
    AwsEventServiceInjector,
    _get_shared_s3_client,
)
from openhands.app_server.event.google_cloud_event_service import (
    GoogleCloudEventServiceInjector,
)
from openhands.app_server.event_callback.webhook_router import (
    sandbox_conversation,
    valid_sandbox,
)
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.trajectory_archive import (
    GCSArchiveDeadline,
    GoogleCloudArchive,
    S3Archive,
    S3ConditionalWritesUnsupported,
    gcs_archive_deadline,
    get_gcs_archive_client,
    require_s3_conditional_writes,
    trajectory_capture_enabled,
)

TRAJECTORY_ERROR_HEADER = 'X-OpenHands-Trajectory-Error'
CAPTURE_DISABLED = 'capture-disabled'

router = APIRouter(prefix='/webhooks/trajectories')
logger = logging.getLogger(__name__)
_archive_slots = asyncio.Semaphore(16)
_GCS_BUDGET = 10.0
_STORE_ERRORS = (BotoCoreError, ClientError, GoogleAPIError, GoogleAuthError, OSError)


def _capture_disabled(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_404_NOT_FOUND,
        detail,
        headers={TRAJECTORY_ERROR_HEADER: CAPTURE_DISABLED},
    )


def _retryable(detail: str, cause: Exception | None = None) -> HTTPException:
    retry_after = 2
    if isinstance(cause, S3ConditionalWritesUnsupported):
        retry_after = cause.retry_after
    elif isinstance(cause, RefreshError):
        logger.warning('Trajectory archive storage credential refresh failed.')
        detail = 'Trajectory archive storage credentials unavailable'
    elif isinstance(
        cause,
        (
            Forbidden,
            Unauthorized,
            DefaultCredentialsError,
            NoCredentialsError,
            PartialCredentialsError,
        ),
    ) or (
        isinstance(cause, ClientError)
        and cause.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
        in (401, 403)
    ):
        logger.warning(
            'Trajectory archive storage denied access. Check backend credentials and permissions.'
        )
        detail = 'Trajectory archive storage access denied'
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail,
        headers={'Retry-After': str(retry_after)},
    )


@dataclass
class _ArchiveWork:
    deadline: GCSArchiveDeadline | None
    worker: asyncio.Task[Any] | None = None

    async def run[T, **P](
        self, function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
    ) -> T:
        deadline = self.deadline
        if deadline is None:
            return await asyncio.to_thread(function, *args, **kwargs)

        def call() -> T:
            token = gcs_archive_deadline.set(deadline)
            try:
                deadline.remaining()
                return function(*args, **kwargs)
            finally:
                gcs_archive_deadline.reset(token)

        try:
            async with asyncio.timeout(deadline.remaining()):
                worker = self.worker = asyncio.create_task(asyncio.to_thread(call))
                await asyncio.wait((worker,))
            deadline.remaining()
            return worker.result()
        except TimeoutError as exc:
            deadline.cancel()
            raise _retryable('Trajectory archive request deadline exhausted') from exc
        except asyncio.CancelledError:
            deadline.cancel()
            raise


async def reserve_archive_slot() -> AsyncIterator[_ArchiveWork]:
    deadline = None
    if isinstance(get_global_config().event, GoogleCloudEventServiceInjector):
        deadline = GCSArchiveDeadline(_GCS_BUDGET)
    slots = _archive_slots
    if slots.locked():
        raise _retryable('Trajectory archive is busy')
    await slots.acquire()
    work = _ArchiveWork(deadline)
    try:
        yield work
    finally:

        def release(worker: asyncio.Task[Any] | None) -> None:
            if worker is not None and not worker.cancelled():
                worker.exception()
            slots.release()

        if work.worker is None or work.worker.done():
            release(work.worker)
        else:
            # A cancelled await cannot stop the underlying synchronous transport.
            work.worker.add_done_callback(release)


async def capture_conversation(
    conversation_id: UUID,
    sandbox: Annotated[SandboxRecord, Depends(valid_sandbox)],
) -> AppConversationInfo:
    if not trajectory_capture_enabled():
        raise _capture_disabled('Trajectory capture is disabled in Cloud')
    try:
        info = await sandbox_conversation(conversation_id, sandbox, allow_missing=False)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise _retryable('Trajectory conversation is not registered yet') from exc
        raise
    if not info.created_by_user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Trajectory owner is missing')
    return info


Conversation = Annotated[AppConversationInfo, Depends(capture_conversation)]
ArchiveSlot = Annotated[_ArchiveWork, Depends(reserve_archive_slot)]


def _root(info: AppConversationInfo) -> str:
    return f'users/{info.created_by_user_id}/trajectories/{info.id.hex}'


def _store(
    info: AppConversationInfo, capture_id: UUID
) -> GoogleCloudArchive | S3Archive:
    return _configured_store(f'{_root(info)}/{capture_id.hex}/journal')


def _configured_store(prefix: str) -> GoogleCloudArchive | S3Archive:
    event_store = get_global_config().event
    if isinstance(event_store, AwsEventServiceInjector):
        client = _get_shared_s3_client(event_store.endpoint_url)
        require_s3_conditional_writes(client, event_store.bucket_name)
        return S3Archive(client, event_store.bucket_name, prefix)
    if isinstance(event_store, GoogleCloudEventServiceInjector):
        return GoogleCloudArchive(
            get_gcs_archive_client().bucket(event_store.bucket_name), prefix
        )
    raise _capture_disabled('Trajectory storage is disabled')


def _check_capture(info: AppConversationInfo, capture_id: UUID, *, claim: bool) -> None:
    expected = json.dumps(
        {'capture_id': capture_id.hex}, separators=(',', ':')
    ).encode()
    try:
        lineage = _configured_store(f'{_root(info)}/lineage')
        current = lineage.head('capture.json')
        if current is None:
            if claim:
                lineage.put('capture.json', expected)
        elif current.data != expected:
            raise ValueError('Trajectory capture lineage differs')
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory capture lineage differs'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Trajectory archive is unavailable', exc) from exc


async def _bounded_body(request: Request) -> bytes:
    from openhands.agent_server.persistence.trajectory_batches import MAX_BATCH_BYTES

    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_BATCH_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                'Trajectory upload is too large',
            )
        body.extend(part)
    return bytes(body)


@router.get('/{conversation_id}/{capture_id}/journal')
async def get_watermark(
    capture_id: UUID,
    info: Conversation,
    slot: ArchiveSlot,
    prefix: bool = False,
) -> dict[str, int | str]:
    from openhands.agent_server.persistence.trajectory_batches import (
        archive_checkpoint,
        archive_through,
    )

    await slot.run(_check_capture, info, capture_id, claim=False)
    try:
        store = await slot.run(_store, info, capture_id)
        if prefix:
            through, checksum = await slot.run(archive_checkpoint, store, str(info.id))
            return {'acked_through': through, 'prefix_sha256': checksum}
        through = await slot.run(archive_through, store, str(info.id))
    except (*_STORE_ERRORS, ValueError) as exc:
        raise _retryable('Trajectory archive is unavailable', exc) from exc
    return {'acked_through': through}


@router.post('/{conversation_id}/{capture_id}/journal')
async def post_batch(
    request: Request,
    capture_id: UUID,
    info: Conversation,
    slot: ArchiveSlot,
    first: Annotated[int, Query(ge=1)],
    fragmented: bool = False,
    prefix_sha256: Annotated[str | None, Query(pattern=r'^[0-9a-f]{64}$')] = None,
) -> dict[str, int]:
    from openhands.agent_server.persistence.trajectory_archive import ArchiveGap
    from openhands.agent_server.persistence.trajectory_batches import (
        commit_batch,
        commit_fragmented,
    )

    body = await _bounded_body(request)
    await slot.run(_check_capture, info, capture_id, claim=True)
    try:
        store = await slot.run(_store, info, capture_id)
        through = await slot.run(
            commit_fragmented if fragmented else commit_batch,
            store,
            str(info.id),
            first,
            body,
            expected_prefix=prefix_sha256,
            require_prefix=True,
        )
    except ArchiveGap as exc:
        cause = exc.__cause__
        if isinstance(cause, FileNotFoundError):
            cause = cause.__cause__
        if isinstance(cause, NotFound) or (
            isinstance(cause, ClientError)
            and cause.response.get('ResponseMetadata', {}).get('HTTPStatusCode') == 404
        ):
            raise _retryable('Trajectory archive is unavailable', cause) from exc
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory range conflicts'
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Invalid trajectory batch'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to store trajectory batch', exc) from exc
    return {'acked_through': through}


@router.put('/{conversation_id}/{capture_id}/journal/fragments/{checksum}')
async def put_fragment(
    request: Request,
    capture_id: UUID,
    checksum: str,
    info: Conversation,
    slot: ArchiveSlot,
) -> dict:
    from openhands.agent_server.persistence.trajectory_batches import store_fragment

    body = await _bounded_body(request)
    await slot.run(_check_capture, info, capture_id, claim=True)
    try:
        store = await slot.run(_store, info, capture_id)
        ref = await slot.run(store_fragment, store, str(info.id), checksum, body)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Invalid trajectory fragment'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to stage trajectory fragment', exc) from exc
    return ref.model_dump()
