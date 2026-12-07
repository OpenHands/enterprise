import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import httpx
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    PartialCredentialsError,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from google.api_core.exceptions import Forbidden, GoogleAPIError, NotFound, Unauthorized
from google.auth.exceptions import (
    DefaultCredentialsError,
    GoogleAuthError,
    RefreshError,
)
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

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
from openhands.app_server.event_callback.trajectory_ingress_outbox import (
    StoredTrajectoryIngress,
    enqueue_ingress,
    ingress_sessions,
    read_ingress,
    stage_ingress,
)
from openhands.app_server.event_callback.trajectory_lifecycle import (
    DELETION_MARKER,
    encode_deletion_marker,
    enrolled_conversations,
    register_trajectory_owners,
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
)
from openhands.app_server.user.user_context import UserContext
from openhands.app_server.user_auth.user_auth import AuthType

INGRESS_HEADER = 'X-OpenHands-Trajectory-Ingress'
EVENT_ID_HEADER = 'X-OpenHands-Trajectory-Event-ID'
TRAJECTORY_ERROR_HEADER = 'X-OpenHands-Trajectory-Error'
CAPTURE_DISABLED = 'capture-disabled'

router = APIRouter(prefix='/webhooks/trajectories')
logger = logging.getLogger(__name__)
_archive_slots = asyncio.Semaphore(16)
_recorded_enrollments: dict[tuple[str, UUID], None] = {}
_GCS_RECEIPT_BUDGET = 4.0
_GCS_STREAM_BUDGET = 10.0
_STORE_ERRORS = (BotoCoreError, ClientError, GoogleAPIError, GoogleAuthError, OSError)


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


_archive_work: ContextVar[_ArchiveWork | None] = ContextVar(
    'archive_work', default=None
)


@asynccontextmanager
async def _reserve_archive_slot(
    deadline: GCSArchiveDeadline | None,
) -> AsyncIterator[_ArchiveWork]:
    slots = _archive_slots
    if slots.locked():
        raise _retryable('Trajectory archive is busy')
    await slots.acquire()
    work = _ArchiveWork(deadline)
    token = _archive_work.set(work)
    try:
        yield work
    finally:
        _archive_work.reset(token)

        def release(worker: asyncio.Task[Any] | None) -> None:
            if worker is not None and not worker.cancelled():
                worker.exception()
            slots.release()

        if work.worker is None or work.worker.done():
            release(work.worker)
        else:
            # A cancelled await cannot stop the underlying synchronous transport.
            work.worker.add_done_callback(release)


async def reserve_archive_slot(request: Request) -> AsyncIterator[None]:
    budget = (
        _GCS_STREAM_BUDGET if 'stream' in request.path_params else _GCS_RECEIPT_BUDGET
    )
    deadline = None
    if isinstance(get_global_config().event, GoogleCloudEventServiceInjector):
        deadline = GCSArchiveDeadline(budget)
    async with _reserve_archive_slot(deadline):
        yield


async def _run_archive[T, **P](
    function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    work = _archive_work.get()
    if work is not None:
        return await work.run(function, *args, **kwargs)
    if isinstance(get_global_config().event, GoogleCloudEventServiceInjector):
        async with _reserve_archive_slot(
            GCSArchiveDeadline(_GCS_RECEIPT_BUDGET)
        ) as work:
            return await work.run(function, *args, **kwargs)
    return await asyncio.to_thread(function, *args, **kwargs)


async def enrolled_conversation(
    conversation_id: UUID,
    sandbox: Annotated[SandboxRecord, Depends(valid_sandbox)],
) -> AppConversationInfo:
    try:
        info = await sandbox_conversation(
            conversation_id, sandbox, allow_missing=False, include_deleted=True
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise _retryable('Trajectory conversation is not registered yet') from exc
        raise
    if not info.created_by_user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Trajectory owner is missing')
    if not enrolled(conversation_id):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            'Trajectory capture is disabled in Cloud',
            headers={TRAJECTORY_ERROR_HEADER: CAPTURE_DISABLED},
        )
    return info


Enrolled = Annotated[AppConversationInfo, Depends(enrolled_conversation)]
ArchiveSlot = Annotated[None, Depends(reserve_archive_slot)]
Stream = Literal['journal', 'witness']


def _store(
    info: AppConversationInfo, capture_id: UUID | None, stream: str
) -> GoogleCloudArchive | S3Archive:
    prefix = f'users/{info.created_by_user_id}/trajectory-pilot/{info.id.hex}'
    scoped = f'{capture_id.hex}/{stream}' if capture_id else stream
    return _configured_store(f'{prefix}/{scoped}' if scoped else prefix)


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
            get_gcs_archive_client().bucket(event_store.bucket_name), prefix
        )
    raise HTTPException(status.HTTP_404_NOT_FOUND, 'Trajectory storage is disabled')


def enrolled(conversation_id: UUID) -> bool:
    return conversation_id in enrolled_conversations()


def _check_capture(info: AppConversationInfo, capture_id: UUID, *, claim: bool) -> None:
    key = 'capture.json'
    expected = json.dumps(
        {'capture_id': capture_id.hex}, separators=(',', ':')
    ).encode()
    try:
        store = _store(info, None, 'lineage')
        current = store.head(key)
        if current is None:
            legacy = _store(info, None, '').child_prefixes()
            if any(
                len(child) == 32
                and all(char in '0123456789abcdef' for char in child)
                and child != capture_id.hex
                for child in legacy
            ):
                raise ValueError('Trajectory capture lineage differs')
            if claim:
                store.put(key, expected)
        elif current.data != expected:
            raise ValueError('Trajectory capture lineage differs')
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory capture lineage differs'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Trajectory archive is unavailable', exc) from exc


async def _claim_capture(info: AppConversationInfo, capture_id: UUID) -> None:
    await _run_archive(_check_capture, info, capture_id, claim=True)
    owner = info.created_by_user_id
    if not owner:
        raise _retryable('Trajectory archive owner is unavailable')
    key = (owner, info.id)
    if key in _recorded_enrollments:
        return
    try:
        sessions = await ingress_sessions()
        async with sessions.begin() as session:
            await register_trajectory_owners(
                session, [{'owner': owner, 'conversation_id': info.id}]
            )
    except SQLAlchemyError as exc:
        raise _retryable('Unable to record trajectory enrollment') from exc
    if len(_recorded_enrollments) >= 4096:
        del _recorded_enrollments[next(iter(_recorded_enrollments))]
    _recorded_enrollments[key] = None


def ingress_channel(user_context: UserContext) -> str:
    auth = getattr(user_context, 'user_auth', None)
    auth_type = auth.get_auth_type() if auth is not None else None
    if auth_type is AuthType.COOKIE:
        return 'web'
    if auth_type is AuthType.BEARER:
        return 'api'
    return 'unknown'


@dataclass(frozen=True)
class TrajectoryIngress:
    conversation_id: UUID
    owner: str | None
    reference: UUID

    def _store(self) -> GoogleCloudArchive | S3Archive:
        if not self.owner:
            raise _retryable('Trajectory ingress owner is unavailable')
        return _configured_store(
            f'users/{self.owner}/trajectory-pilot/{self.conversation_id.hex}/ingress'
        )

    def _key(self, phase: str) -> str:
        return f'{self.reference.hex}/{phase}.json'

    async def read(self, phase: str) -> dict[str, Any] | None:
        if self.owner is None:
            raise _retryable('Trajectory ingress owner is unavailable')
        try:
            return await read_ingress(
                self.owner, self.conversation_id, self.reference, phase
            )
        except SQLAlchemyError as exc:
            raise _retryable('Unable to read trajectory ingress outbox') from exc

    async def write(
        self,
        phase: str,
        evidence: dict[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        if self.owner is None:
            raise _retryable('Trajectory ingress owner is unavailable')
        try:
            args = (self.owner, self.conversation_id, self.reference, phase, evidence)
            stored = (
                await enqueue_ingress(*args)
                if session is None
                else await stage_ingress(session, *args)
            )
        except SQLAlchemyError as exc:
            raise _retryable('Unable to store trajectory ingress outbox') from exc
        if not stored:
            raise HTTPException(
                status.HTTP_409_CONFLICT, 'Trajectory ingress reference conflicts'
            )

    async def read_archive(self, phase: str) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            head = self._store().head(self._key(phase))
            return json.loads(head.data) if head is not None else None

        try:
            return await _run_archive(read)
        except (*_STORE_ERRORS, ValueError, HTTPException) as exc:
            raise _retryable('Unable to read trajectory ingress', exc) from exc

    async def write_archive(self, phase: str, evidence: dict[str, Any]) -> None:
        from openhands.agent_server.persistence.trajectory_archive import (
            ObjectUnavailable,
            _persist,
        )
        from openhands.sdk.observability.trajectory_journal import encode

        data = encode(
            {
                **evidence,
                'conversation_id': str(self.conversation_id),
                'ingress_ref': self.reference.hex,
                'phase': phase,
            }
        )
        try:
            await _run_archive(lambda: _persist(self._store(), self._key(phase), data))
        except ObjectUnavailable as exc:
            raise _retryable('Unable to verify trajectory ingress', exc) from exc
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_409_CONFLICT, 'Trajectory ingress reference conflicts'
            ) from exc
        except (*_STORE_ERRORS, HTTPException) as exc:
            raise _retryable('Unable to store trajectory ingress', exc) from exc

    async def dispatch(
        self,
        evidence: dict[str, Any],
        *,
        ensure_supported: Callable[[], Awaitable[None]] | None = None,
        idempotent: bool = False,
    ) -> bool:
        async def settled() -> bool:
            if idempotent and evidence['run_requested']:
                return await self.read('completed') is not None
            return await self.read('accepted') is not None

        await self.write('requested', evidence)
        if await settled():
            return False
        if ensure_supported is not None:
            await ensure_supported()
        try:
            await self.write('dispatched', {'claim': uuid4().hex})
        except HTTPException as exc:
            if exc.status_code != status.HTTP_409_CONFLICT:
                raise
            if await settled():
                return False
            if idempotent:
                return True
            raise self.unconfirmed() from exc
        return True

    async def ambiguous(self) -> None:
        try:
            await self.write('ambiguous', {})
        except HTTPException:
            logger.warning('Trajectory dispatch has no receipt for %s', self.reference)

    def unconfirmed(self) -> HTTPException:
        return HTTPException(
            status.HTTP_409_CONFLICT,
            f'Message acceptance is unconfirmed. Request ID: {self.reference}',
            headers={'Idempotency-Key': str(self.reference)},
        )

    async def acknowledge(
        self, evidence: dict[str, Any], response: httpx.Response
    ) -> bool:
        event_id = response.headers.get(EVENT_ID_HEADER)
        if event_id is not None:
            try:
                event_id = UUID(event_id).hex
            except ValueError:
                event_id = None
        if evidence.get('input_sha256') and event_id != self.reference.hex:
            if evidence['kind'] != 'launch' and await self.read('accepted') is not None:
                return True
            await self.ambiguous()
            return False
        accepted = {**evidence}
        if event_id:
            accepted['event_id'] = event_id
        await self.write('accepted', accepted)
        return True


async def publish_ingress(entry: StoredTrajectoryIngress) -> None:
    ingress = TrajectoryIngress(entry.conversation_id, entry.owner, entry.reference)
    if entry.phase == 'dispatched' and await ingress.read_archive('dispatched'):
        return
    await ingress.write_archive(entry.phase, entry.evidence)


async def publish_lifecycle_deletion(
    owner: str, conversation_id: UUID, deleted_at: datetime
) -> None:
    from openhands.agent_server.persistence.trajectory_archive import (
        ObjectUnavailable,
        _persist,
    )

    data = encode_deletion_marker(conversation_id, deleted_at)

    def persist() -> None:
        root = f'users/{owner}/trajectory-pilot/{conversation_id.hex}'
        _persist(_configured_store(f'{root}/lifecycle'), DELETION_MARKER, data)

    try:
        await _run_archive(persist)
    except ObjectUnavailable as exc:
        raise _retryable('Unable to verify trajectory lifecycle marker', exc) from exc
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory lifecycle marker conflicts'
        ) from exc
    except (*_STORE_ERRORS, HTTPException) as exc:
        raise _retryable('Unable to store trajectory lifecycle marker', exc) from exc


def verify_lifecycle_archive(owner: str, conversation_id: UUID) -> bool:
    from openhands.agent_server.persistence.trajectory_archive import (
        ObjectRef,
        read_seal,
    )

    root = f'users/{owner}/trajectory-pilot/{conversation_id.hex}'
    lineage = _configured_store(f'{root}/lineage').head('capture.json')
    if lineage is not None:
        capture = UUID(json.loads(lineage.data)['capture_id']).hex
    else:
        captures = [
            prefix
            for prefix in _configured_store(root).child_prefixes()
            if len(prefix) == 32 and all(ch in '0123456789abcdef' for ch in prefix)
        ]
        if len(captures) != 1:
            return False
        capture = captures[0]
    archive = _configured_store(f'{root}/{capture}/journal')
    head = archive.head(f'shadow/v1/{conversation_id}/head.json')
    if head is None:
        return False
    seal = read_seal(archive, ObjectRef.model_validate_json(head.data))
    return UUID(seal.conversation_id) == conversation_id


async def require_ingress_support(
    client: httpx.AsyncClient, server_url: str, headers: dict[str, str]
) -> None:
    try:
        response = await client.get(
            f'{server_url}/server_info', headers=headers, timeout=5.0
        )
        response.raise_for_status()
        capabilities = response.json().get('capabilities', [])
    except (httpx.HTTPError, AttributeError, ValueError) as exc:
        raise _retryable('Unable to verify sandbox trajectory ingress support') from exc
    if (
        not isinstance(capabilities, list)
        or 'trajectory_ingress_idempotency_v1' not in capabilities
    ):
        raise HTTPException(
            status.HTTP_412_PRECONDITION_FAILED,
            'Sandbox does not support trajectory ingress',
        )


def sandbox_ingress_precondition_detail(response: httpx.Response) -> str:
    if response.headers.get(TRAJECTORY_ERROR_HEADER) == CAPTURE_DISABLED:
        return 'Trajectory capture is disabled in Agent Server'
    return 'Sandbox trajectory ingress precondition failed'


def _sandbox_run_unresolved(response: httpx.Response) -> bool:
    if response.status_code != status.HTTP_409_CONFLICT:
        return False
    try:
        error = response.json()
    except ValueError:
        return False
    return isinstance(error, dict) and error.get('trajectory_run_unresolved') is True


def ingress_message_evidence(message: dict[str, Any], channel: str) -> dict[str, Any]:
    return {
        'kind': 'input',
        'channel': channel,
        'author': 'unknown',
        'input_sha256': input_checksum(message),
        'run_requested': message['run'],
    }


async def forward_ingress_message(
    client: httpx.AsyncClient,
    url: str,
    message: dict[str, Any],
    headers: dict[str, str],
    ingress: TrajectoryIngress,
    channel: str,
) -> None:
    evidence = ingress_message_evidence(message, channel)

    async def ensure_supported() -> None:
        server_url, _, _ = url.rpartition('/api/conversations/')
        await require_ingress_support(client, server_url, headers)

    if not await ingress.dispatch(
        evidence, ensure_supported=ensure_supported, idempotent=True
    ):
        return
    try:
        response = await client.post(
            url,
            json=message,
            headers={**headers, INGRESS_HEADER: ingress.reference.hex},
            timeout=30.0,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == status.HTTP_412_PRECONDITION_FAILED:
            await ingress.write('cancelled', evidence)
            raise HTTPException(
                status.HTTP_412_PRECONDITION_FAILED,
                sandbox_ingress_precondition_detail(exc.response),
            ) from exc
        await ingress.ambiguous()
        if _sandbox_run_unresolved(exc.response):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                'The saved message has an unresolved run. Review the conversation '
                f'and resume it with POST /api/conversations/{ingress.conversation_id}/run.',
                headers={'Idempotency-Key': str(ingress.reference)},
            ) from exc
        raise
    except (httpx.RequestError, asyncio.CancelledError):
        await ingress.ambiguous()
        raise
    if not await ingress.acknowledge(evidence, response):
        raise ingress.unconfirmed()
    if evidence['run_requested']:
        await ingress.write('completed', {})


class IngressReceipt(BaseModel):
    phase: Literal['requested', 'accepted', 'completed', 'cancelled']
    kind: Literal['input', 'run']
    channel: Literal['websocket', 'agent_server_api']
    input_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    run_requested: bool
    event_id: UUID | None = None
    run_id: UUID | None = None
    forwarded: bool = False

    @model_validator(mode='after')
    def validate_evidence(self) -> 'IngressReceipt':
        if self.kind == 'input':
            if not self.input_sha256 or (
                self.phase in ('accepted', 'completed') and not self.event_id
            ):
                raise ValueError(
                    'Input acceptance requires an event identity and digest'
                )
        elif self.input_sha256 or self.event_id or not self.run_requested:
            raise ValueError('Invalid run ingress evidence')
        if self.phase == 'completed' and not self.run_requested:
            raise ValueError('Completion requires a requested run')
        if self.kind == 'run' and not self.run_id:
            raise ValueError('Run ingress requires a run identity')
        if self.forwarded and (
            self.kind != 'input' or self.phase not in ('accepted', 'completed')
        ):
            raise ValueError('Forwarded inputs require acceptance or completion')
        return self


@router.put('/{conversation_id}/{capture_id}/ingress/{reference}', status_code=204)
async def store_ingress_receipt(
    capture_id: UUID,
    reference: UUID,
    receipt: IngressReceipt,
    info: Enrolled,
    _slot: ArchiveSlot,
) -> Response:
    await _claim_capture(info, capture_id)
    if receipt.event_id and receipt.event_id != reference:
        raise HTTPException(status.HTTP_409_CONFLICT, 'Input event identity conflicts')
    if receipt.kind == 'run' and receipt.run_id != reference:
        raise HTTPException(status.HTTP_409_CONFLICT, 'Run identity conflicts')
    ingress = TrajectoryIngress(info.id, info.created_by_user_id, reference)
    requested = {
        'kind': receipt.kind,
        'channel': receipt.channel,
        'author': 'unknown',
        'input_sha256': receipt.input_sha256,
        'run_requested': receipt.run_requested,
        'capture_id': capture_id.hex,
    }
    if receipt.run_id:
        requested['run_id'] = receipt.run_id.hex
    if receipt.phase == 'requested':
        await ingress.write_archive('requested', requested)
    else:
        outbox_original = await ingress.read('requested') if receipt.forwarded else None
        original = outbox_original or await ingress.read_archive('requested')
        if original is None or any(
            requested[field] != original.get(field)
            for field in ('kind', 'input_sha256', 'run_requested')
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT, 'Missing matching ingress request'
            )
        if receipt.forwarded:
            dispatched = (
                await ingress.read('dispatched')
                if outbox_original is not None
                else None
            )
            if dispatched is None:
                dispatched = await ingress.read_archive('dispatched')
            if original.get('capture_id') or dispatched is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, 'Missing forwarded ingress'
                )
        elif any(value != original.get(key) for key, value in requested.items()):
            raise HTTPException(
                status.HTTP_409_CONFLICT, 'Trajectory ingress scope conflicts'
            )
        if receipt.event_id:
            original['event_id'] = receipt.event_id.hex
        if receipt.phase == 'completed':
            accepted = await ingress.read('accepted') if receipt.forwarded else None
            if accepted is None:
                accepted = await ingress.read_archive('accepted')
            if accepted is None or (
                receipt.forwarded
                and any(
                    accepted.get(field) != original.get(field)
                    for field in (
                        'kind',
                        'channel',
                        'input_sha256',
                        'run_requested',
                        'event_id',
                    )
                )
            ):
                raise HTTPException(
                    status.HTTP_409_CONFLICT, 'Missing accepted ingress'
                )
            if receipt.forwarded:
                original = {}
        if outbox_original is not None:
            await ingress.write(receipt.phase, original)
        else:
            await ingress.write_archive(receipt.phase, original)
    return Response(status_code=204)


def input_checksum(message: dict[str, Any]) -> str:
    try:
        from openhands.sdk.observability.trajectory_journal import digest, encode
    except ModuleNotFoundError as exc:
        if exc.name != 'openhands.sdk.observability.trajectory_journal':
            raise
        raise _retryable('Trajectory capture requires a compatible SDK') from exc

    return digest(encode({'role': message['role'], 'content': message['content']}))


@router.get('/{conversation_id}/{capture_id}/{stream}')
async def get_watermark(
    capture_id: UUID,
    stream: Stream,
    info: Enrolled,
    _slot: ArchiveSlot,
    prefix: bool = False,
) -> dict[str, int | str]:
    from openhands.agent_server.persistence.trajectory_batches import (
        archive_checkpoint,
        archive_through,
    )

    await _run_archive(_check_capture, info, capture_id, claim=False)
    try:
        store = await _run_archive(_store, info, capture_id, stream)
        if prefix:
            through, checksum = await _run_archive(
                archive_checkpoint, store, str(info.id)
            )
            return {'acked_through': through, 'prefix_sha256': checksum}
        through = await _run_archive(archive_through, store, str(info.id))
    except (*_STORE_ERRORS, ValueError) as exc:
        raise _retryable('Trajectory archive is unavailable', exc) from exc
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
    prefix_sha256: Annotated[str | None, Query(pattern=r'^[0-9a-f]{64}$')] = None,
) -> dict[str, int]:
    from openhands.agent_server.persistence.trajectory_archive import ArchiveGap
    from openhands.agent_server.persistence.trajectory_batches import (
        commit_batch,
        commit_fragmented,
    )

    body = await _bounded_body(request)
    await _claim_capture(info, capture_id)
    try:
        store = await _run_archive(_store, info, capture_id, stream)
        through = await _run_archive(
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
    await _claim_capture(info, capture_id)
    try:
        store = await _run_archive(_store, info, capture_id, stream)
        ref = await _run_archive(store_fragment, store, str(info.id), checksum, body)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, 'Invalid trajectory fragment'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to stage trajectory fragment', exc) from exc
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

    await _claim_capture(info, capture_id)
    data = json.dumps(
        {'conversation_id': str(info.id), 'run_id': run_id.hex, 'origin': body.origin},
        sort_keys=True,
        separators=(',', ':'),
    ).encode()
    try:
        store = await _run_archive(_store, info, capture_id, 'admissions')
        await _run_archive(_persist, store, f'{run_id.hex}.json', data)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, 'Trajectory admission conflicts'
        ) from exc
    except _STORE_ERRORS as exc:
        raise _retryable('Unable to record trajectory admission', exc) from exc
    return Response(status_code=204)
