"""Pause agents between turns and wake them for queued messages.

A conversation started with ``pause_when_idle`` has its sandbox paused as soon as
its agent ends a turn. Messages sent with the queue-message route go into the
``pending_messages`` table first. Delivery resumes the sandbox if needed and
hands the messages to the agent server in order.

A subagent (tag ``subagentof``) queues its last message to the conversation that
started it each time it ends a turn, which wakes that conversation.

A per-conversation Postgres advisory lock keeps a pause and a delivery from
running at the same time, so a pause never starts while messages are waiting.
"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Coroutine
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text

from openhands.agent_server.models import ImageContent, TextContent
from openhands.app_server.app_conversation.app_conversation_models import (
    PAUSE_WHEN_IDLE_TAG_KEY,
    SUBAGENT_OF_TAG_KEY,
    AppConversationInfo,
)
from openhands.app_server.config import (
    get_app_conversation_info_service,
    get_db_session,
    get_httpx_client,
    get_pending_message_service,
    get_sandbox_service,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import (
    USER_CONTEXT_ATTR,
    SpecifyUserContext,
)
from openhands.app_server.utils.docker_utils import sandbox_url_for_app_server
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.sdk.conversation.state import ConversationExecutionStatus

# Statuses that end a turn.
TURN_ENDED_STATUSES = frozenset(
    {
        ConversationExecutionStatus.FINISHED,
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
        ConversationExecutionStatus.ERROR,
        ConversationExecutionStatus.STUCK,
    }
)
_LOCK_NAMESPACE = 0x0A57  # first key of pg_advisory_xact_lock(int, int)
_WAKE_TIMEOUT_SECONDS = 1800
_AGENT_READY_TIMEOUT_SECONDS = 120

# Running background tasks, kept so they are not garbage collected mid-run.
_tasks: set[asyncio.Task] = set()


def spawn(coro: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _state(user_id: str | None) -> InjectorState:
    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, SpecifyUserContext(user_id=user_id))
    return state


@contextlib.asynccontextmanager
async def _conversation_lock(conversation_id: UUID) -> AsyncIterator[None]:
    """Hold the conversation's advisory lock until the block ends."""
    async with get_db_session(InjectorState()) as session:
        await session.execute(
            text('SELECT pg_advisory_xact_lock(:ns, hashtext(:cid))'),
            {'ns': _LOCK_NAMESPACE, 'cid': str(conversation_id)},
        )
        yield


def _agent_url(sandbox: SandboxInfo) -> str | None:
    for exposed_url in sandbox.exposed_urls or []:
        if exposed_url.name == AGENT_SERVER:
            return sandbox_url_for_app_server(exposed_url.url).rstrip('/')
    return None


async def _get_info(
    conversation_id: UUID, user_id: str | None
) -> AppConversationInfo | None:
    async with get_app_conversation_info_service(_state(user_id)) as info_service:
        return await info_service.get_app_conversation_info(conversation_id)


async def _get_sandbox(sandbox_id: str, user_id: str | None) -> SandboxInfo | None:
    async with get_sandbox_service(_state(user_id)) as sandbox_service:
        return await sandbox_service.get_sandbox(sandbox_id)


async def _running_sandbox(sandbox_id: str, user_id: str | None) -> SandboxInfo:
    """Resume the sandbox if it is paused, and wait until it runs."""
    deadline = time.monotonic() + _WAKE_TIMEOUT_SECONDS
    while True:
        sandbox = await _get_sandbox(sandbox_id, user_id)
        if sandbox is None or sandbox.status in (
            SandboxStatus.MISSING,
            SandboxStatus.ERROR,
        ):
            raise RuntimeError(f'Sandbox {sandbox_id} cannot be woken')
        if (
            sandbox.status == SandboxStatus.RUNNING
            and sandbox.session_api_key
            and _agent_url(sandbox)
        ):
            return sandbox
        if sandbox.status == SandboxStatus.PAUSED:
            # The provider waits for a free slot when the cluster is full.
            async with get_sandbox_service(_state(user_id)) as sandbox_service:
                await sandbox_service.resume_sandbox(sandbox_id)
        if time.monotonic() > deadline:
            raise TimeoutError(f'Sandbox {sandbox_id} did not start')
        await asyncio.sleep(0.5)


async def _wait_for_agent(
    client: httpx.AsyncClient, url: str, conversation_id: UUID, key: str
) -> None:
    deadline = time.monotonic() + _AGENT_READY_TIMEOUT_SECONDS
    while True:
        try:
            response = await client.get(
                f'{url}/api/conversations/{conversation_id}',
                headers={'X-Session-API-Key': key},
                timeout=10,
            )
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f'Agent server for {conversation_id} did not answer')
        await asyncio.sleep(0.25)


async def _recent_events(
    client: httpx.AsyncClient, url: str, conversation_id: UUID, key: str
) -> list[dict[str, Any]]:
    """The agent server's latest events, newest first."""
    response = await client.get(
        f'{url}/api/conversations/{conversation_id}/events/search',
        params={'sort_order': 'TIMESTAMP_DESC', 'limit': 50},
        headers={'X-Session-API-Key': key},
        timeout=10,
    )
    response.raise_for_status()
    return response.json().get('items') or []


def _message_text(event: dict[str, Any]) -> str | None:
    """The text an agent or user message event carries, if any."""
    kind = event.get('kind')
    if kind == 'ActionEvent':
        action = event.get('action') or {}
        if action.get('kind') == 'FinishAction':
            return action.get('message') or ''
        return None
    if kind == 'MessageEvent':
        content = (event.get('llm_message') or {}).get('content') or []
        return '\n'.join(
            part.get('text', '') for part in content if part.get('type') == 'text'
        )
    return None


def _last_agent_message(events: list[dict[str, Any]]) -> str:
    for event in events:
        if event.get('source') == 'agent':
            message = _message_text(event)
            if message is not None:
                return message
    return '(no final message)'


def _has_unanswered_message(events: list[dict[str, Any]]) -> bool:
    """Whether a user message arrived after the agent's last action or reply."""
    for event in events:
        source = event.get('source')
        if source == 'user' and event.get('kind') == 'MessageEvent':
            return True
        if source == 'agent' and event.get('kind') in ('ActionEvent', 'MessageEvent'):
            return False
    return False


async def queue_message(
    conversation_id: UUID,
    user_id: str | None,
    content: list[TextContent | ImageContent],
    role: str = 'user',
) -> int:
    """Store a message and start delivering it. Returns its queue position."""
    async with get_pending_message_service(_state(user_id)) as pending:
        response = await pending.add_message(str(conversation_id), content, role)
    spawn(deliver(conversation_id, user_id))
    return response.position


async def deliver(conversation_id: UUID, user_id: str | None) -> None:
    """Wake the conversation if needed and hand it its queued messages."""
    try:
        async with _conversation_lock(conversation_id):
            await _deliver_locked(conversation_id, user_id)
    except Exception:
        logger.exception(f'auto_pause: delivery to {conversation_id} failed')


async def _deliver_locked(conversation_id: UUID, user_id: str | None) -> None:
    async with get_pending_message_service(_state(user_id)) as pending:
        messages = await pending.get_pending_messages(str(conversation_id))
    if not messages:
        return
    info = await _get_info(conversation_id, user_id)
    if info is None or info.sandbox_id is None:
        raise RuntimeError(f'Conversation {conversation_id} not found')
    started = time.monotonic()
    sandbox = await _running_sandbox(info.sandbox_id, user_id)
    url = _agent_url(sandbox)
    key = sandbox.session_api_key
    assert url and key
    async with get_httpx_client(_state(user_id)) as client:
        await _wait_for_agent(client, url, conversation_id, key)
        woke_s = time.monotonic() - started
        headers = {'X-Session-API-Key': key}
        for message in messages:
            response = await client.post(
                f'{url}/api/conversations/{conversation_id}/events',
                json={
                    'role': message.role,
                    'content': [item.model_dump() for item in message.content],
                    'run': False,
                },
                headers=headers,
                # The agent server holds this call while a step is running.
                timeout=300,
            )
            response.raise_for_status()
            async with get_pending_message_service(_state(user_id)) as pending:
                await pending.delete_message(message.id)
        response = await client.post(
            f'{url}/api/conversations/{conversation_id}/run',
            headers=headers,
            timeout=30,
        )
        if response.status_code not in (200, 409):
            response.raise_for_status()
    logger.info(
        'auto_pause: delivered',
        extra={
            'conversation_id': str(conversation_id),
            'messages': len(messages),
            'wake_seconds': round(woke_s, 2),
        },
    )


async def on_turn_ended(conversation_id: UUID, user_id: str | None) -> None:
    """Report a subagent's result, then pause the sandbox unless work is waiting."""
    wake_self = False
    report_to: UUID | None = None
    try:
        async with _conversation_lock(conversation_id):
            wake_self, report_to = await _on_turn_ended_locked(conversation_id, user_id)
    except Exception:
        logger.exception(f'auto_pause: idle handling for {conversation_id} failed')
    if report_to is not None:
        spawn(deliver(report_to, user_id))
    if wake_self:
        spawn(deliver(conversation_id, user_id))


async def _on_turn_ended_locked(
    conversation_id: UUID, user_id: str | None
) -> tuple[bool, UUID | None]:
    info = await _get_info(conversation_id, user_id)
    if info is None or info.sandbox_id is None:
        return False, None
    if info.tags.get(PAUSE_WHEN_IDLE_TAG_KEY) != 'true':
        return False, None
    sandbox = await _get_sandbox(info.sandbox_id, user_id)
    if sandbox is None or sandbox.status != SandboxStatus.RUNNING:
        return False, None
    url = _agent_url(sandbox)
    key = sandbox.session_api_key
    if not url or not key:
        return False, None

    async with get_httpx_client(_state(user_id)) as client:
        response = await client.get(
            f'{url}/api/conversations/{conversation_id}',
            headers={'X-Session-API-Key': key},
            timeout=10,
        )
        response.raise_for_status()
        status = ConversationExecutionStatus(response.json()['execution_status'])
        if status not in TURN_ENDED_STATUSES:
            return False, None
        events = await _recent_events(client, url, conversation_id, key)
        if _has_unanswered_message(events):
            # A message reached the agent after its last step. Run it again.
            await client.post(
                f'{url}/api/conversations/{conversation_id}/run',
                headers={'X-Session-API-Key': key},
                timeout=30,
            )
            return False, None

    report_to: UUID | None = None
    orchestrator = info.tags.get(SUBAGENT_OF_TAG_KEY)
    if orchestrator:
        report_to = UUID(orchestrator)
        report = (
            f'Subagent "{info.title}" (conversation {conversation_id}) ended its '
            f'turn with status {status.value}. Its last message:\n\n'
            f'{_last_agent_message(events)}'
        )
        async with get_pending_message_service(_state(user_id)) as pending:
            await pending.add_message(str(report_to), [TextContent(text=report)])

    async with get_pending_message_service(_state(user_id)) as pending:
        if await pending.count_pending_messages(str(conversation_id)):
            return True, report_to

    started = time.monotonic()
    async with get_sandbox_service(_state(user_id)) as sandbox_service:
        await sandbox_service.pause_sandbox(info.sandbox_id)
    logger.info(
        'auto_pause: paused',
        extra={
            'conversation_id': str(conversation_id),
            'pause_call_seconds': round(time.monotonic() - started, 2),
        },
    )
    return False, report_to
