"""All Hands Mode: org members follow up on a service account's conversation.

An automation that runs as a service account starts conversations nobody can
sign in to. With All Hands Mode on, every member of the org may send follow-up
messages to them. A member never gets the sandbox's session key: this service
checks the member, then acts as the conversation's owner, so a follow-up runs
with the conversation's agent profile and the service account's secrets, never
the sender's.

Messages are queued here and delivered one at a time, only while the agent is
not running. Who opened the conversation and who sent what to it is recorded
in ``conversation_audit_event``.
"""

import asyncio
import time
from dataclasses import dataclass
from typing import ClassVar
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.agent_server.utils import utc_now
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversation,
    AppSendMessageRequest,
    ConversationTrigger,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    send_message_to_conversation,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.config import (
    get_app_conversation_service,
    get_db_session,
    get_event_callback_service,
    get_httpx_client,
    get_sandbox_service,
    get_user_context,
)
from openhands.app_server.event_callback.event_callback_models import (
    EventCallback,
    EventCallbackProcessor,
    EventKind,
)
from openhands.app_server.event_callback.event_callback_result_models import (
    EventCallbackResult,
)
from openhands.app_server.sandbox.sandbox_models import SandboxInfo, SandboxStatus
from openhands.app_server.sandbox.sandbox_router import resume_sandbox_for_user
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.specifiy_user_context import ADMIN, USER_CONTEXT_ATTR
from openhands.app_server.user_auth.user_auth import (
    get_for_sandbox as get_user_auth_for_sandbox,
)
from openhands.app_server.utils.docker_utils import sandbox_url_for_app_server
from openhands.app_server.utils.http_session import httpx_verify_option
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.app_server.utils.redis import get_redis_client_async
from openhands.app_server.utils.redis_lock import LockError, try_acquire_redis_lock
from openhands.sdk import ConversationExecutionStatus, Event, TextContent
from openhands.sdk.event import ConversationStateUpdateEvent
from server.auth.constants import AUTOMATION_SERVICE_URL
from server.services.feature_flag_service import feature_flag_service
from server.services.worklog_service import automations_service_key
from storage.all_hands import (
    AUDIT_MESSAGE_SENT,
    AUDIT_MESSAGE_STARTED,
    AUDIT_OPENED,
    MESSAGE_FAILED,
    MESSAGE_QUEUED,
    MESSAGE_STARTED,
    AllHandsMessage,
    ConversationAuditEvent,
)
from storage.database import a_session_maker
from storage.org import Org
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.user import ACCOUNT_TYPE_SERVICE, User

# A viewer who stops sending heartbeats is dropped after this long.
PRESENCE_TTL_SECONDS = 45

# How many follow-ups may wait on one conversation. They run one per agent
# turn, so this many are already that many turns behind.
MAX_QUEUED_MESSAGES = 10

_LOOKUP_TIMEOUT_SECONDS = 10
# Longer than one dispatch step: a lookup, a send (30 s) and a read-back.
_DISPATCH_LOCK_SECONDS = 120
# How long a new message waits for a dispatch step that is already running.
_DISPATCH_WAIT_SECONDS = 1
# What a resume or a send answers when nothing will ever deliver the queue: the
# owner can no longer act (403), or the sandbox or the conversation is gone
# (404, 410). Any other failure can pass, so the message stays queued.
_TERMINAL_STATUS_CODES = (
    status.HTTP_403_FORBIDDEN,
    status.HTTP_404_NOT_FOUND,
    status.HTTP_410_GONE,
)
_CALLBACK_EVENT_KIND = 'ConversationStateUpdateEvent'

# Keep references so the event loop does not drop a running resume wait.
_background: set[asyncio.Task] = set()


class AllHandsUnavailable(Exception):
    """The automation service could not say whether All Hands Mode is on."""


class AllHandsQueueFull(Exception):
    """The conversation already has ``MAX_QUEUED_MESSAGES`` follow-ups waiting."""


@dataclass(frozen=True)
class AllHandsConversation:
    """A conversation that a service account's automation run started."""

    conversation_id: UUID
    org_id: UUID
    owner_id: UUID
    sandbox_id: str
    automation_id: UUID
    run_id: UUID


@dataclass(frozen=True)
class AllHandsAccess:
    """Whether members may send to a conversation right now."""

    enabled: bool
    # The automation run that started the conversation has not ended: its own
    # runner still drives the conversation, so a follow-up must wait.
    run_active: bool = False


async def load_conversation(conversation_id: UUID) -> AllHandsConversation | None:
    """The conversation, if a service account's automation run started it.

    Unfiltered by caller: the callers check the caller's membership of
    ``org_id`` themselves. The automation and run ids come from the tags the
    run wrote with the service account's key.
    """
    async with a_session_maker() as session:
        row = (
            await session.execute(
                select(StoredConversationMetadata, StoredConversationMetadataSaas)
                .join(
                    StoredConversationMetadataSaas,
                    StoredConversationMetadata.conversation_id
                    == StoredConversationMetadataSaas.conversation_id,
                )
                .join(User, User.id == StoredConversationMetadataSaas.user_id)
                .where(
                    StoredConversationMetadata.conversation_id == str(conversation_id),
                    StoredConversationMetadata.conversation_version == 'V1',
                    StoredConversationMetadata.deleted_at.is_(None),
                    StoredConversationMetadata.trigger
                    == ConversationTrigger.AUTOMATION.value,
                    User.account_type == ACCOUNT_TYPE_SERVICE,
                )
            )
        ).first()
    if row is None:
        return None
    stored, saas_metadata = row
    tags = stored.tags or {}
    try:
        automation_id = UUID(tags['automationid'])
        run_id = UUID(tags['automationrunid'])
    except (KeyError, ValueError):
        return None
    if not stored.sandbox_id:
        return None
    return AllHandsConversation(
        conversation_id=conversation_id,
        org_id=saas_metadata.org_id,
        owner_id=saas_metadata.user_id,
        sandbox_id=stored.sandbox_id,
        automation_id=automation_id,
        run_id=run_id,
    )


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        verify=httpx_verify_option(), timeout=_LOOKUP_TIMEOUT_SECONDS
    )


async def get_access(conversation: AllHandsConversation) -> AllHandsAccess:
    """Whether All Hands Mode is on for the conversation, checked live.

    All three switches must be on: the instance's, which a Super Admin sets
    (the ENABLE_ALL_HANDS_MODE flag, off by default), the org's, and the
    automation's, which the automation service holds. Fails closed: an
    automation service that cannot answer raises ``AllHandsUnavailable``; one
    that has no such setting yet (404) means off.
    """
    if not await feature_flag_service.resolve('ENABLE_ALL_HANDS_MODE'):
        return AllHandsAccess(enabled=False)
    async with a_session_maker() as session:
        org_enabled = (
            await session.execute(
                select(Org.enable_all_hands_mode).where(Org.id == conversation.org_id)
            )
        ).scalar_one_or_none()
    service_key = automations_service_key()
    if not org_enabled or not AUTOMATION_SERVICE_URL or not service_key:
        return AllHandsAccess(enabled=False)
    try:
        async with _http_client() as client:
            response = await client.get(
                f'{AUTOMATION_SERVICE_URL.rstrip("/")}/v1/service/all-hands',
                params={
                    'org_id': str(conversation.org_id),
                    'automation_id': str(conversation.automation_id),
                    'run_id': str(conversation.run_id),
                },
                headers={'X-Service-API-Key': service_key},
            )
        if response.status_code == status.HTTP_404_NOT_FOUND:
            return AllHandsAccess(enabled=False)
        response.raise_for_status()
        answer = response.json()
        # The conversation must belong to the identity the automation runs as.
        enabled = (
            answer['enabled'] is True
            and UUID(answer['run_as_user_id']) == conversation.owner_id
        )
        return AllHandsAccess(
            enabled=enabled, run_active=enabled and answer['run_active'] is True
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning(
            'all_hands:automation_lookup_failed',
            extra={
                'conversation_id': str(conversation.conversation_id),
                'error': type(exc).__name__,
            },
        )
        raise AllHandsUnavailable('Could not reach the automation service') from exc


async def get_sandbox(conversation: AllHandsConversation) -> SandboxInfo | None:
    """The conversation's sandbox, whoever owns it."""
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_sandbox_service(state) as sandboxes:
        return await sandboxes.get_sandbox(conversation.sandbox_id)


def is_archived(sandbox: SandboxInfo | None) -> bool:
    """Whether the conversation can take no more messages: its sandbox is gone,
    or in the error state, which is terminal."""
    return sandbox is None or sandbox.status in (
        SandboxStatus.MISSING,
        SandboxStatus.ERROR,
    )


# --- Presence and the audit log ---


async def touch_presence(conversation_id: UUID, user_id: str) -> tuple[list[str], bool]:
    """Mark the user as viewing the conversation.

    Returns the ids of everyone viewing it now, and whether the user just
    arrived (was not viewing it within the last ``PRESENCE_TTL_SECONDS``).
    """
    redis = get_redis_client_async()
    key = f'all-hands:presence:{conversation_id.hex}'
    now = time.time()
    previous = await redis.zscore(key, user_id)
    await redis.zadd(key, {user_id: now})
    await redis.zremrangebyscore(key, '-inf', now - PRESENCE_TTL_SECONDS)
    await redis.expire(key, PRESENCE_TTL_SECONDS)
    members = await redis.zrange(key, 0, -1)
    viewer_ids = [m.decode() if isinstance(m, bytes) else m for m in members]
    arrived = previous is None or previous < now - PRESENCE_TTL_SECONDS
    return viewer_ids, arrived


async def user_emails(user_ids: list[UUID]) -> dict[UUID, str | None]:
    """Each user's email, for showing who a viewer or a sender is."""
    if not user_ids:
        return {}
    async with a_session_maker() as session:
        rows = await session.execute(
            select(User.id, User.email).where(User.id.in_(user_ids))
        )
        return {row.id: row.email for row in rows}


async def _add_audit_event(
    session: AsyncSession,
    conversation: AllHandsConversation,
    event_type: str,
    user_id: UUID,
    message_id: UUID | None = None,
    event_id: str | None = None,
) -> None:
    email = (
        await session.execute(select(User.email).where(User.id == user_id))
    ).scalar_one_or_none()
    session.add(
        ConversationAuditEvent(
            conversation_id=str(conversation.conversation_id),
            org_id=conversation.org_id,
            event_type=event_type,
            user_id=user_id,
            user_email=email,
            message_id=message_id,
            event_id=event_id,
        )
    )


async def record_opened(conversation: AllHandsConversation, user_id: UUID) -> None:
    """Record that the user opened the conversation."""
    async with a_session_maker() as session:
        await _add_audit_event(session, conversation, AUDIT_OPENED, user_id)
        await session.commit()


async def list_audit_events(
    conversation_id: UUID, limit: int, offset: int
) -> list[ConversationAuditEvent]:
    """The conversation's audit events, oldest first; one more than ``limit``
    when there is a next page."""
    async with a_session_maker() as session:
        rows = await session.execute(
            select(ConversationAuditEvent)
            .where(ConversationAuditEvent.conversation_id == str(conversation_id))
            .order_by(ConversationAuditEvent.created_at, ConversationAuditEvent.id)
            .offset(offset)
            .limit(limit + 1)
        )
        return list(rows.scalars())


# --- The follow-up queue ---


async def list_messages(conversation_id: UUID) -> list[AllHandsMessage]:
    """Every follow-up members sent to the conversation, oldest first."""
    async with a_session_maker() as session:
        rows = await session.execute(
            select(AllHandsMessage)
            .where(AllHandsMessage.conversation_id == str(conversation_id))
            .order_by(AllHandsMessage.created_at, AllHandsMessage.id)
        )
        return list(rows.scalars())


async def enqueue_message(
    conversation: AllHandsConversation, user_id: UUID, text: str
) -> AllHandsMessage:
    """Queue a member's follow-up and record who sent it.

    The caller has checked that the member may send. The message is delivered
    by ``dispatch``, now or when the agent is free. Raises
    ``AllHandsQueueFull`` when ``MAX_QUEUED_MESSAGES`` are already waiting.
    """
    async with a_session_maker() as session:
        queued = await session.scalar(
            select(func.count())
            .select_from(AllHandsMessage)
            .where(
                AllHandsMessage.conversation_id == str(conversation.conversation_id),
                AllHandsMessage.status == MESSAGE_QUEUED,
            )
        )
        if (queued or 0) >= MAX_QUEUED_MESSAGES:
            raise AllHandsQueueFull()
        message = AllHandsMessage(
            conversation_id=str(conversation.conversation_id),
            org_id=conversation.org_id,
            user_id=user_id,
            status=MESSAGE_QUEUED,
            content=text,
        )
        session.add(message)
        await session.flush()
        await _add_audit_event(
            session, conversation, AUDIT_MESSAGE_SENT, user_id, message_id=message.id
        )
        await session.commit()
        await session.refresh(message)

    # Deliver the next message when an agent turn ends, with nobody viewing.
    # The id is derived from the conversation, so this registers it once.
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_event_callback_service(state) as callbacks:
        await callbacks.save_event_callback(
            EventCallback(
                id=uuid5(NAMESPACE_URL, f'all-hands:{conversation.conversation_id}'),
                conversation_id=conversation.conversation_id,
                processor=AllHandsQueueCallbackProcessor(),
                event_kind=_CALLBACK_EVENT_KIND,
            )
        )
    return message


async def dispatch(conversation: AllHandsConversation, *, wait: bool = False) -> None:
    """Deliver the oldest queued follow-up, if the agent is free to take it.

    One short step, safe to call at any time and from several places at once:
    after a new message, when an agent turn ends, on a viewer's heartbeat. A
    paused sandbox is resumed as its owner and the step returns; a later call
    delivers once it runs. A message that cannot be delivered yet stays queued.

    A step that finds another one running leaves. With ``wait`` it first waits
    for it, briefly. A new message asks for that: the running step may have
    read the queue before the message was in it, and with an idle agent
    nothing else would deliver the message until the next heartbeat.
    """
    key = f'all-hands:dispatch:{conversation.conversation_id.hex}'
    give_up_at = time.monotonic() + (_DISPATCH_WAIT_SECONDS if wait else 0)
    while (lock := await try_acquire_redis_lock(key, _DISPATCH_LOCK_SECONDS)) is None:
        if time.monotonic() >= give_up_at:
            return
        await asyncio.sleep(0.05)
    try:
        await _dispatch_locked(conversation)
    except HTTPException as exc:
        if exc.status_code in _TERMINAL_STATUS_CODES:
            await _fail_queued(conversation)
        logger.warning(
            'all_hands:dispatch_failed',
            extra={
                'conversation_id': str(conversation.conversation_id),
                'status_code': exc.status_code,
            },
        )
    finally:
        try:
            await lock.release()
        except LockError:
            pass


async def _dispatch_locked(conversation: AllHandsConversation) -> None:
    async with a_session_maker() as session:
        message = (
            await session.execute(
                select(AllHandsMessage)
                .where(
                    AllHandsMessage.conversation_id
                    == str(conversation.conversation_id),
                    AllHandsMessage.status == MESSAGE_QUEUED,
                )
                .order_by(AllHandsMessage.created_at, AllHandsMessage.id)
                .limit(1)
            )
        ).scalar_one_or_none()
    if message is None or message.content is None:
        return

    sandbox = await get_sandbox(conversation)
    if sandbox is None or is_archived(sandbox):
        await _fail_queued(conversation)
        return
    if sandbox.status == SandboxStatus.STARTING:
        return

    # Act as the conversation's owner, in the org it was launched in. This is
    # what keeps the sender's own profile, secrets and git identity out of it.
    owner_state = InjectorState()
    setattr(
        owner_state,
        USER_CONTEXT_ATTR,
        AuthUserContext(user_auth=await get_user_auth_for_sandbox(sandbox)),
    )
    async with (
        get_app_conversation_service(owner_state) as conversations,
        get_sandbox_service(owner_state) as sandboxes,
        get_httpx_client(owner_state) as httpx_client,
    ):
        if sandbox.status == SandboxStatus.PAUSED:
            async with (
                get_db_session(owner_state) as db_session,
                get_user_context(owner_state) as owner,
            ):
                restoration = await resume_sandbox_for_user(
                    sandbox.id, owner, sandboxes, db_session
                )
            task = asyncio.create_task(
                _dispatch_when_running(conversation, restoration)
            )
            _background.add(task)
            task.add_done_callback(_background.discard)
            return

        live = await conversations.get_app_conversation(conversation.conversation_id)
        if live is None or live.execution_status == ConversationExecutionStatus.RUNNING:
            # A turn is running: the callback delivers this when it ends.
            return
        await send_message_to_conversation(
            conversation.conversation_id,
            AppSendMessageRequest(content=[TextContent(text=message.content)]),
            app_conversation_service=conversations,
            sandbox_service=sandboxes,
            httpx_client=httpx_client,
        )
        event_id = await _delivered_event_id(live, message.content, httpx_client)

    async with a_session_maker() as session:
        await session.execute(
            update(AllHandsMessage)
            .where(AllHandsMessage.id == message.id)
            .values(
                status=MESSAGE_STARTED,
                started_at=utc_now(),
                event_id=event_id,
                content=None,
            )
        )
        await _add_audit_event(
            session,
            conversation,
            AUDIT_MESSAGE_STARTED,
            message.user_id,
            message_id=message.id,
            event_id=event_id,
        )
        await session.commit()


async def _delivered_event_id(
    live: AppConversation, text: str, httpx_client: httpx.AsyncClient
) -> str | None:
    """The id of the conversation event the message just became.

    Read back from the agent server, which answers a send with no id. Messages
    are delivered one at a time, so the newest user message is this one; its
    text is compared in case the automation wrote one at the same moment.
    Best effort: the message is delivered either way.
    """
    if not live.conversation_url:
        return None
    try:
        response = await httpx_client.get(
            f'{sandbox_url_for_app_server(live.conversation_url)}/events/search',
            params={
                'kind': 'MessageEvent',
                'source': 'user',
                'sort_order': 'TIMESTAMP_DESC',
                'limit': 1,
            },
            headers=(
                {'X-Session-API-Key': live.session_api_key}
                if live.session_api_key
                else {}
            ),
            timeout=_LOOKUP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        event = response.json()['items'][0]
        if event['llm_message']['content'][0]['text'] == text:
            return event['id']
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        pass
    logger.warning(
        'all_hands:delivered_event_not_found',
        extra={'conversation_id': str(live.id)},
    )
    return None


async def _dispatch_when_running(
    conversation: AllHandsConversation, restoration: asyncio.Task[None] | None
) -> None:
    """Deliver once a resumed sandbox runs, even with nobody viewing."""
    try:
        if restoration is not None:
            await restoration
        state = InjectorState()
        setattr(state, USER_CONTEXT_ATTR, ADMIN)
        async with (
            get_sandbox_service(state) as sandboxes,
            get_httpx_client(state) as httpx_client,
        ):
            await sandboxes.wait_for_sandbox_running(
                conversation.sandbox_id, httpx_client=httpx_client
            )
    except Exception:
        logger.warning(
            'all_hands:resume_wait_failed',
            extra={'conversation_id': str(conversation.conversation_id)},
            exc_info=True,
        )
        return
    await dispatch(conversation)


async def _fail_queued(conversation: AllHandsConversation) -> None:
    async with a_session_maker() as session:
        await session.execute(
            update(AllHandsMessage)
            .where(
                AllHandsMessage.conversation_id == str(conversation.conversation_id),
                AllHandsMessage.status == MESSAGE_QUEUED,
            )
            .values(status=MESSAGE_FAILED, content=None)
        )
        await session.commit()


class AllHandsQueueCallbackProcessor(EventCallbackProcessor):
    """Delivers the next queued follow-up when an agent turn ends."""

    event_kind: ClassVar[EventKind] = _CALLBACK_EVENT_KIND

    async def __call__(
        self,
        conversation_id: UUID,
        callback: EventCallback,
        event: Event,
    ) -> EventCallbackResult | None:
        if (
            isinstance(event, ConversationStateUpdateEvent)
            and event.key == 'execution_status'
            and event.value != ConversationExecutionStatus.RUNNING.value
        ):
            conversation = await load_conversation(conversation_id)
            if conversation is not None:
                await dispatch(conversation)
        return None
