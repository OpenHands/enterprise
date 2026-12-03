import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from pydantic import BaseModel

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
    _get_shared_storage_client,
)
from openhands.app_server.event_callback.webhook_router import (
    sandbox_conversation,
    valid_sandbox,
)
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.trajectory_archive import (
    GoogleCloudArchive,
    S3Archive,
    require_s3_conditional_writes,
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user_auth.user_auth import AuthType

router = APIRouter(prefix='/webhooks/trajectories')
logger = logging.getLogger(__name__)
_archive_slots = asyncio.Semaphore(16)
_STORE_ERRORS = (BotoCoreError, ClientError, GoogleAPIError, GoogleAuthError, OSError)


def _retryable(detail: str) -> HTTPException:
    return HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE, detail, headers={'Retry-After': '2'}
    )


async def reserve_archive_slot() -> AsyncIterator[None]:
    if _archive_slots.locked():
        raise _retryable('Trajectory archive is busy')
    async with _archive_slots:
        yield


async def enrolled_conversation(
    conversation_id: UUID,
    sandbox: Annotated[SandboxRecord, Depends(valid_sandbox)],
) -> AppConversationInfo:
    if not enrolled(conversation_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Trajectory capture is disabled')
    try:
        info = await sandbox_conversation(conversation_id, sandbox, allow_missing=False)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise _retryable('Trajectory conversation is not registered yet') from exc
        raise
    if not info.created_by_user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Trajectory owner is missing')
    return info


Enrolled = Annotated[AppConversationInfo, Depends(enrolled_conversation)]
ArchiveSlot = Annotated[None, Depends(reserve_archive_slot)]
Stream = Literal['journal', 'witness']


def _store(
    info: AppConversationInfo, capture_id: UUID, stream: str
) -> GoogleCloudArchive | S3Archive:
    prefix = f'users/{info.created_by_user_id}/trajectory-pilot/{info.id.hex}/{capture_id.hex}/{stream}'
    return _configured_store(prefix)


def _configured_store(prefix: str) -> GoogleCloudArchive | S3Archive:
    event_store = get_global_config().event
    if isinstance(event_store, AwsEventServiceInjector):
        client = _get_shared_s3_client(event_store.endpoint_url)
        require_s3_conditional_writes(client, event_store.bucket_name)
        return S3Archive(
            client,
            event_store.bucket_name,
            prefix,
        )
    if isinstance(event_store, GoogleCloudEventServiceInjector):
        return GoogleCloudArchive(
            _get_shared_storage_client().bucket(event_store.bucket_name), prefix
        )
    raise HTTPException(status.HTTP_404_NOT_FOUND, 'Trajectory storage is disabled')


def enrolled(conversation_id: UUID) -> bool:
    return str(conversation_id) in os.environ.get(
        'OPENHANDS_TRAJECTORY_CLOUD_IDS', ''
    ).split(',')


def ingress_channel(user_context: UserContext) -> str:
    auth = getattr(user_context, 'user_auth', None)
    auth_type = auth.get_auth_type() if auth is not None else None
    if auth_type is AuthType.COOKIE:
        return 'web'
    if auth_type is AuthType.BEARER:
        return 'api'
    return 'unknown'


async def record_ingress(
    conversation_id: UUID,
    owner: str | None,
    reference: UUID,
    evidence: dict[str, Any],
    *,
    accepted: bool = False,
) -> None:
    from openhands.agent_server.persistence.trajectory_archive import _persist
    from openhands.sdk.observability.trajectory_journal import encode

    if not owner:
        raise _retryable('Trajectory ingress owner is unavailable')
    prefix = f'users/{owner}/trajectory-pilot/{conversation_id.hex}/ingress'
    phase = 'accepted' if accepted else 'requested'
    data = encode(
        {
            **evidence,
            'conversation_id': str(conversation_id),
            'ingress_ref': reference.hex,
            'phase': phase,
        }
    )
    try:
        store = await asyncio.to_thread(_configured_store, prefix)
        await asyncio.to_thread(_persist, store, f'{reference.hex}/{phase}.json', data)
    except (*_STORE_ERRORS, ValueError, HTTPException) as exc:
        if not accepted:
            raise _retryable('Unable to record trajectory ingress') from exc
        logger.warning('Trajectory acceptance receipt unavailable for %s', reference)


def input_checksum(message: dict[str, Any]) -> str:
    from openhands.sdk.observability.trajectory_journal import digest, encode

    return digest(encode({'role': message['role'], 'content': message['content']}))


@router.get('/{conversation_id}/{capture_id}/{stream}')
async def get_watermark(
    capture_id: UUID, stream: Stream, info: Enrolled, _slot: ArchiveSlot
) -> dict[str, int]:
    from openhands.agent_server.persistence.trajectory_batches import archive_through

    try:
        store = await asyncio.to_thread(_store, info, capture_id, stream)
        through = await asyncio.to_thread(archive_through, store, str(info.id))
    except (*_STORE_ERRORS, ValueError) as exc:
        raise _retryable('Trajectory archive is unavailable') from exc
    return {'acked_through': through}


@router.post('/{conversation_id}/{capture_id}/{stream}')
async def post_batch(
    request: Request,
    capture_id: UUID,
    stream: Stream,
    info: Enrolled,
    _slot: ArchiveSlot,
    first: Annotated[int, Query(ge=1)],
    fragmented: bool = False,
) -> dict[str, int]:
    from openhands.agent_server.persistence.trajectory_archive import ArchiveGap
    from openhands.agent_server.persistence.trajectory_batches import (
        commit_batch,
        commit_fragmented,
    )

    body = await _bounded_body(request)
    try:
        store = await asyncio.to_thread(_store, info, capture_id, stream)
        through = await asyncio.to_thread(
            commit_fragmented if fragmented else commit_batch,
            store,
            str(info.id),
            first,
            body,
        )
    except ArchiveGap as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory range conflicts'
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Invalid trajectory batch'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to store trajectory batch') from exc
    return {'acked_through': through}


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


@router.put('/{conversation_id}/{capture_id}/{stream}/fragments/{checksum}')
async def put_fragment(
    request: Request,
    capture_id: UUID,
    stream: Stream,
    checksum: str,
    info: Enrolled,
    _slot: ArchiveSlot,
) -> dict:
    from openhands.agent_server.persistence.trajectory_batches import store_fragment

    body = await _bounded_body(request)
    try:
        store = await asyncio.to_thread(_store, info, capture_id, stream)
        ref = await asyncio.to_thread(
            store_fragment, store, str(info.id), checksum, body
        )
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Invalid trajectory fragment'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to stage trajectory fragment') from exc
    return ref.model_dump()


class RunAdmission(BaseModel):
    origin: Literal['interactive', 'automation', 'evaluation', 'unknown']


@router.post('/{conversation_id}/{capture_id}/admissions/{run_id}', status_code=204)
async def register_run(
    capture_id: UUID,
    run_id: UUID,
    info: Enrolled,
    _slot: ArchiveSlot,
    body: RunAdmission,
) -> Response:
    from openhands.agent_server.persistence.trajectory_archive import _persist

    data = json.dumps(
        {'conversation_id': str(info.id), 'run_id': run_id.hex, 'origin': body.origin},
        sort_keys=True,
        separators=(',', ':'),
    ).encode()
    try:
        store = await asyncio.to_thread(_store, info, capture_id, 'admissions')
        await asyncio.to_thread(_persist, store, f'{run_id.hex}.json', data)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory admission conflicts'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to record trajectory admission') from exc
    return Response(status_code=204)
