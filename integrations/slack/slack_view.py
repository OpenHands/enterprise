import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import NamedTuple, NoReturn
from uuid import UUID, uuid4

import httpx
from jinja2 import Environment
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError, SlackClientError

from integrations.mentioned_repositories import MentionedRepositories, join_names
from integrations.models import Message
from integrations.resolver_context import ResolverUserContext
from integrations.resolver_org_router import (
    org_note_for_reply,
    resolve_org_for_repo,
    resolve_org_for_user,
)
from integrations.slack.slack_attachments import collect_message_attachment_content
from integrations.slack.slack_errors import SlackError, SlackErrorCode
from integrations.slack.slack_types import (
    SlackMessageView,
    SlackTrigger,
    SlackViewInterface,
    StartingConvoException,
)
from integrations.slack.slack_v1_callback_processor import SlackV1CallbackProcessor
from integrations.utils import (
    CONVERSATION_URL,
)
from openhands.app_server.app_conversation.additional_repositories import (
    AdditionalRepositoryRequest,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
    ConversationTrigger,
    SendMessageRequest,
)
from openhands.app_server.config import get_app_conversation_service
from openhands.app_server.integrations.provider import ProviderHandler
from openhands.app_server.integrations.service_types import Repository
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR
from openhands.app_server.user_auth.user_auth import UserAuth
from openhands.app_server.utils.async_utils import GENERAL_TIMEOUT
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.app_server.utils.slack_config import (
    SlackContextMode,
    get_slack_context_mode,
)
from openhands.sdk import ImageContent, TextContent
from openhands.sdk.utils.redact import redact_api_key_literals, redact_text_secrets
from server.services.daily_sandbox_quota_service import DailySandboxLimitReached
from storage.slack_conversation import SlackConversation
from storage.slack_conversation_store import (
    SlackConversationStore,
    SlackThreadLookup,
    SlackThreadState,
)
from storage.slack_team_store import SlackTeamStore
from storage.slack_user import SlackUser

# =================================================
# SECTION: Slack view types
# =================================================


HISTORY_LIMIT = 20
SLACK_HISTORY_TIMEOUT = 5
SLACK_CONTEXT_MODE = get_slack_context_mode()
slack_conversation_store = SlackConversationStore.get_instance()
slack_team_store = SlackTeamStore.get_instance()


def get_slack_bot_id(blocks: list[dict]) -> str | None:
    # Older pending states lack the bot user ID from the event authorization.
    for block in blocks:
        if block.get('type') in ('rich_text', 'rich_text_section'):
            bot_id = get_slack_bot_id(block.get('elements') or [])
            if bot_id:
                return bot_id
        if block.get('type') == 'user':
            return block.get('user_id')
    return None


def _exact_message(messages: list[dict], message_ts: str, user_id: str) -> dict | None:
    return next(
        (
            message
            for message in messages
            if message.get('ts') == message_ts and message.get('user') == user_id
        ),
        None,
    )


def _earlier_messages(messages: list[dict], message_ts: str) -> list[dict]:
    cutoff = Decimal(message_ts)
    earlier: dict[Decimal, dict] = {}
    for message in messages:
        try:
            timestamp = Decimal(message.get('ts', ''))
        except (InvalidOperation, TypeError):
            continue
        if timestamp.is_finite() and timestamp < cutoff:
            earlier.setdefault(timestamp, message)
    return [earlier[timestamp] for timestamp in sorted(earlier)]


async def fetch_exact_message(
    bot_access_token: str,
    channel_id: str,
    message_ts: str,
    thread_ts: str | None,
    slack_user_id: str,
) -> dict | None:
    """Recover the exact mention for a pending request created before upgrade."""
    client = WebClient(token=bot_access_token, timeout=SLACK_HISTORY_TIMEOUT)
    fetch = client.conversations_replies if thread_ts else client.conversations_history
    thread = {'ts': message_ts} if thread_ts else {}
    try:
        result = await asyncio.to_thread(
            fetch,
            channel=channel_id,
            oldest=message_ts,
            latest=message_ts,
            inclusive=True,
            limit=1,
            **thread,
        )
    except (SlackClientError, OSError):
        logger.info('slack_exact_message_unavailable')
        return None
    return _exact_message(result.get('messages') or [], message_ts, slack_user_id)


def thread_routing_error(state: SlackThreadState) -> SlackError:
    """The requester-only error for a thread that cannot take a new conversation."""
    code = {
        SlackThreadState.MAPPED: SlackErrorCode.THREAD_HAS_CONVERSATION,
        SlackThreadState.DUPLICATE: SlackErrorCode.THREAD_MAPPING_CONFLICT,
        SlackThreadState.UNCONFIRMED: SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED,
    }.get(state, SlackErrorCode.THREAD_CONVERSATION_STARTING)
    return SlackError(code, log_context={'thread_state': state.value})


# How often a start holding a thread's pending row shows it is alive. Well
# under SLACK_CLAIM_STALE_AFTER, so a live start is never taken to be gone.
SLACK_CLAIM_HEARTBEAT_SECONDS = 30.0


class SlackStartOutcome(Enum):
    """What a start task proves about the conversation it was starting."""

    # READY was emitted for this conversation: it exists.
    STARTED = 'started'
    # The start stopped before asking the agent server to create a
    # conversation: none exists.
    NOT_STARTED = 'not_started'
    # Anything else, including a start that is still running.
    UNKNOWN = 'unknown'


def slack_start_outcome(
    task: AppConversationStartTask, conversation_id: str, *, stopped: bool
) -> SlackStartOutcome:
    """Classify a start task for the conversation ``conversation_id``.

    The start service sets ``agent_server_url`` and saves the task as
    STARTING_CONVERSATION before it asks the agent server to create the
    conversation, and sets ``app_conversation_id`` only when it emits READY.
    Both survive a later ERROR. So ERROR is not proof that nothing exists:
    only a stopped start that never got an ``agent_server_url`` is. A start that
    errored after asking for the conversation (whether or not the app record
    was saved) stays UNKNOWN.

    ``stopped`` means the start will not continue: it ended in ERROR, or its
    generator raised.

    Whether the start was allowed to create the conversation is recorded in
    the database (``create_started_at``), which is stronger: see
    ``settle_starting_thread``.
    """
    if task.app_conversation_id is not None:
        if task.app_conversation_id.hex == conversation_id:
            return SlackStartOutcome.STARTED
        return SlackStartOutcome.UNKNOWN
    if stopped and task.agent_server_url is None:
        return SlackStartOutcome.NOT_STARTED
    return SlackStartOutcome.UNKNOWN


async def get_start_task(task_id: UUID) -> AppConversationStartTask | None:
    """A start task, or None if it cannot be found."""
    from openhands.app_server.config import get_app_conversation_start_task_service
    from openhands.app_server.user.specifiy_user_context import ADMIN

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_app_conversation_start_task_service(state) as service:
        return await service.get_app_conversation_start_task(task_id)


async def get_conversation_owner(conversation_id: str) -> str | None:
    """Who created the app conversation ``conversation_id``, or None if the app
    server has no record of it.

    The record is saved only after the agent server accepted the create
    request, so it proves the conversation exists. Its absence proves nothing:
    the agent server may have created the conversation before the record was
    saved.
    """
    from openhands.app_server.config import get_app_conversation_info_service
    from openhands.app_server.user.specifiy_user_context import ADMIN

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_app_conversation_info_service(state) as service:
        info = await service.get_app_conversation_info(UUID(conversation_id))
    if info is None:
        return None
    return info.created_by_user_id or ''


# Callbacks are read as one page. A conversation registers a few, so a longer
# list cannot be read completely and proves nothing.
SLACK_CALLBACK_PAGE_LIMIT = 100


class SlackCallbackRef(NamedTuple):
    """A Slack callback saved for a conversation, whatever its status."""

    channel_id: str | None
    parent_id: str | None
    active: bool


async def get_slack_callbacks(conversation_id: str) -> list[SlackCallbackRef]:
    """Every Slack callback saved for the conversation ``conversation_id``.

    Reads all of the conversation's callbacks, of every event kind and status,
    and keeps the Slack ones. Raises when they cannot all be read in one page,
    or one cannot be parsed, so an empty list always comes from a complete read.

    The start service commits each callback before it emits READY, and its
    ERROR ends the start after every callback was registered. So once the start
    task ended in ERROR without READY, an empty list proves that no Slack
    callback can reply to any thread from this conversation.
    """
    from openhands.app_server.config import get_event_callback_service
    from openhands.app_server.event_callback.event_callback_models import (
        EventCallbackStatus,
    )
    from openhands.app_server.user.specifiy_user_context import ADMIN

    state = InjectorState()
    setattr(state, USER_CONTEXT_ATTR, ADMIN)
    async with get_event_callback_service(state) as service:
        page = await service.search_event_callbacks(
            conversation_id__eq=UUID(conversation_id),
            limit=SLACK_CALLBACK_PAGE_LIMIT,
        )
    if page.next_page_id is not None:
        raise RuntimeError('Too many callbacks to read completely')
    callbacks = []
    for callback in page.items:
        processor = callback.processor
        if not isinstance(processor, SlackV1CallbackProcessor):
            continue
        data = processor.slack_view_data
        callbacks.append(
            SlackCallbackRef(
                channel_id=data.get('channel_id') or None,
                parent_id=data.get('thread_ts') or data.get('message_ts') or None,
                active=callback.status is EventCallbackStatus.ACTIVE,
            )
        )
    return callbacks


class SlackCreateEvidence(Enum):
    """What is proven about a start that was allowed to create its conversation."""

    # The owner's app record and an active Slack callback that replies to the
    # row's thread are both saved: route the thread to the conversation.
    ROUTABLE = 'routable'
    # The row's own start task ended in ERROR without READY, and no Slack
    # callback exists for its conversation. A conversation may exist on the
    # agent server, but nothing links it to Slack: the thread may start again.
    RETRYABLE = 'retryable'
    # Read, but neither: the thread stays linked.
    UNPROVEN = 'unproven'
    # Could not be read: the thread stays linked.
    UNREADABLE = 'unreadable'


def start_failed_before_ready(task: AppConversationStartTask | None) -> bool:
    """The start task ended in ERROR without ever emitting READY."""
    return (
        task is not None
        and task.status is AppConversationStartTaskStatus.ERROR
        and task.app_conversation_id is None
    )


async def created_start_evidence(
    claim: SlackConversation, task: AppConversationStartTask | None
) -> SlackCreateEvidence:
    """Classify a pending row whose start was allowed to create its conversation.

    ``task`` is the row's own start task (None if unknown). The same rules
    serve the holder that sees the start end and any later mention:

    - ROUTABLE needs an active Slack callback for this conversation that
      replies to the row's thread, and the owner's app record. An error after
      both were saved does not change that.
    - RETRYABLE needs a complete read showing no Slack callback at all for the
      conversation, whatever its app record says, and a start task that ended
      in ERROR without READY. Any Slack callback that cannot be shown to route
      here (inactive, another thread, incomplete data) keeps the thread.
    - A failed or incomplete read is UNREADABLE, never RETRYABLE.
    """
    try:
        callbacks = await asyncio.wait_for(
            get_slack_callbacks(claim.conversation_id), timeout=GENERAL_TIMEOUT
        )
    except Exception:
        logger.warning('slack_thread_callbacks_unavailable', exc_info=True)
        return SlackCreateEvidence.UNREADABLE
    thread = (claim.channel_id, claim.parent_id)
    if any(c.active and (c.channel_id, c.parent_id) == thread for c in callbacks):
        try:
            owner = await asyncio.wait_for(
                get_conversation_owner(claim.conversation_id),
                timeout=GENERAL_TIMEOUT,
            )
        except Exception:
            logger.warning('slack_thread_conversation_unavailable', exc_info=True)
            return SlackCreateEvidence.UNREADABLE
        if owner == claim.keycloak_user_id:
            return SlackCreateEvidence.ROUTABLE
        if owner is not None:
            # Never link a thread to someone else's conversation.
            logger.warning('slack_thread_conversation_owner_mismatch')
        return SlackCreateEvidence.UNPROVEN
    if callbacks:
        logger.warning('slack_thread_conversation_callback_unproven')
        return SlackCreateEvidence.UNPROVEN
    if start_failed_before_ready(task):
        return SlackCreateEvidence.RETRYABLE
    logger.info('slack_thread_conversation_callback_missing')
    return SlackCreateEvidence.UNPROVEN


async def release_failed_start(
    claim: SlackConversation, task: AppConversationStartTask
) -> bool:
    """Release a RETRYABLE row; True once it is gone.

    The delete matches the row's id, conversation and start task, so it never
    removes another start's row. A row already gone was released by another
    worker on the same proof.
    """
    try:
        if await slack_conversation_store.release_failed_claim(
            claim.id, claim.conversation_id, task.id
        ):
            return True
        assert claim.parent_id is not None
        lookup = await slack_conversation_store.lookup_thread(
            claim.channel_id, claim.parent_id
        )
    except Exception:
        logger.warning('slack_thread_release_failed', exc_info=True)
        return False
    if lookup.state is SlackThreadState.NONE:
        return True
    return lookup.conversation is not None and lookup.conversation.id != claim.id


async def _read_start_task(
    claim: SlackConversation,
) -> tuple[AppConversationStartTask | None, bool]:
    """The start task of a pending row, and whether it could be read.

    Not readable only when reading failed; a task never recorded or no longer
    stored (old tasks are cleaned up) reads as None.
    """
    if claim.start_task_id is None:
        return None, True
    try:
        task = await asyncio.wait_for(
            get_start_task(claim.start_task_id), timeout=GENERAL_TIMEOUT
        )
    except Exception:
        logger.warning('slack_thread_start_task_unavailable', exc_info=True)
        return None, False
    return task, True


async def _reread(claim: SlackConversation, outcome: str) -> SlackThreadLookup:
    logger.info('slack_thread_start_settled', extra={'outcome': outcome})
    assert claim.parent_id is not None
    return await slack_conversation_store.lookup_thread(
        claim.channel_id, claim.parent_id
    )


async def settle_starting_thread(lookup: SlackThreadLookup) -> SlackThreadLookup:
    """Settle a thread whose conversation is still starting, if its start has.

    - A start task that emitted READY for the row's conversation maps the
      thread.
    - A start never allowed to create its conversation (no
      ``create_started_at``) is released once it stopped or its holder went
      quiet: nothing was created, and the release fences a paused holder.
    - A start that was allowed to create is classified by
      ``created_start_evidence``: mapped when ROUTABLE, released when its
      start task ended in ERROR and no Slack callback exists (RETRYABLE).
      Otherwise, once the start stopped or its holder went quiet, the thread
      is UNCONFIRMED: it stays linked and no second conversation starts, but
      the requester is told to use OpenHands directly instead of "still
      starting".
    - Anything else (a live start, a start task or record that cannot be
      read) leaves the thread starting.
    """
    claim = lookup.conversation
    if lookup.state is not SlackThreadState.STARTING or claim is None:
        return lookup
    task, task_readable = await _read_start_task(claim)
    stopped = task is not None and task.status is AppConversationStartTaskStatus.ERROR
    outcome = (
        slack_start_outcome(task, claim.conversation_id, stopped=stopped)
        if task is not None
        else SlackStartOutcome.UNKNOWN
    )
    if outcome is SlackStartOutcome.STARTED:
        await slack_conversation_store.promote_claim(claim.id, claim.conversation_id)
        return await _reread(claim, outcome.value)

    if claim.create_started_at is None:
        if stopped or lookup.holder_stale:
            # Re-read either way: if the release lost a race, the row was
            # settled or allowed to create meanwhile.
            await slack_conversation_store.release_abandoned_claim(
                claim.id, claim.conversation_id, start_stopped=stopped
            )
            return await _reread(claim, 'abandoned_before_create')
        return lookup

    evidence = await created_start_evidence(claim, task)
    if evidence is SlackCreateEvidence.ROUTABLE:
        await slack_conversation_store.promote_claim(claim.id, claim.conversation_id)
        return await _reread(claim, evidence.value)
    if evidence is SlackCreateEvidence.RETRYABLE:
        assert task is not None
        # Re-read either way: another worker may have released the row
        # already, and the thread may hold its replacement by now.
        await release_failed_start(claim, task)
        return await _reread(claim, evidence.value)
    if evidence is SlackCreateEvidence.UNREADABLE or not task_readable:
        return lookup
    if stopped or lookup.holder_stale:
        logger.warning(
            'slack_thread_start_unconfirmed',
            extra={
                'channel_id': claim.channel_id,
                'parent_id': claim.parent_id,
                'conversation_id': claim.conversation_id,
                'start_stopped': stopped,
            },
        )
        return SlackThreadLookup(SlackThreadState.UNCONFIRMED, claim)
    return lookup


async def keep_claim_alive(claim: SlackConversation) -> None:
    """Refresh the claim's heartbeat until cancelled or the claim is gone."""
    while True:
        await asyncio.sleep(SLACK_CLAIM_HEARTBEAT_SECONDS)
        try:
            alive = await slack_conversation_store.heartbeat_claim(
                claim.id, claim.conversation_id
            )
        except Exception:
            logger.warning('slack_thread_heartbeat_failed', exc_info=True)
            continue
        if not alive:
            # Settled, or released because this start stalled. begin_create
            # will refuse it too.
            logger.info('slack_thread_heartbeat_stopped')
            return


async def _close_start(starts: object) -> None:
    """Close a start generator that will not be resumed again.

    A start paused at a checkpoint is never resumed after this, so closing it
    cannot create a conversation.
    """
    aclose = getattr(starts, 'aclose', None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:
        logger.debug('slack_start_close_failed', exc_info=True)


async def raise_for_stopped_start(
    claim: SlackConversation,
    task: AppConversationStartTask,
    *,
    ready: bool,
    create_requested: bool,
    settle: Callable[..., Awaitable[None]],
) -> NoReturn:
    """Raise the requester's error for a start that ended in ERROR.

    ``settle`` is the view's ``_settle_claim``; it maps the thread when the
    conversation turns out to exist. The service saved ``task`` before
    yielding it, so a later mention classifies the same stored task the same
    way.
    """
    started_message = (
        f'The conversation started, but a later step failed: {task.detail}\n'
        'Mention me again in this thread to continue it.'
    )
    if ready:
        logger.error(f'V1 conversation failed after starting: {task.detail}')
        raise StartingConvoException(started_message)
    if not create_requested:
        # Stopped at or before its checkpoint: nothing was requested, and the
        # caller frees the thread.
        if isinstance(task._startup_error, DailySandboxLimitReached):
            raise task._startup_error
        logger.error(f'Failed to start V1 conversation: {task.detail}')
        raise StartingConvoException(f'Failed to start the conversation: {task.detail}')
    evidence = await created_start_evidence(claim, task)
    if evidence is SlackCreateEvidence.ROUTABLE:
        # The conversation and this thread's Slack callback were saved before
        # a later step failed: the thread is linked to it.
        await asyncio.shield(settle(claim, started=True))
        logger.error(f'V1 conversation failed after creation: {task.detail}')
        raise StartingConvoException(started_message)
    if evidence is SlackCreateEvidence.RETRYABLE and await asyncio.shield(
        release_failed_start(claim, task)
    ):
        # Nothing links a conversation to this thread; one the agent server
        # may have created is left alone.
        logger.error(f'V1 conversation start failed before Slack: {task.detail}')
        raise StartingConvoException(
            f'Failed to start the conversation: {task.detail}\n'
            'Mention me again in this thread to try again.'
        )
    # A conversation may exist: keep the thread linked to it.
    logger.error(f'V1 conversation start failed after the request: {task.detail}')
    raise StartingConvoException(
        f'Failed to start the conversation: {task.detail}\n'
        'It may have been created, so this thread stays linked to it and will '
        'not start another. If it appears in OpenHands, continue it there; '
        'otherwise start a new thread.'
    )


async def resolve_slack_thread(channel_id: str, parent_id: str) -> SlackThreadLookup:
    """What a Slack thread is linked to, settling a finished start first."""
    lookup = await slack_conversation_store.lookup_thread(channel_id, parent_id)
    return await settle_starting_thread(lookup)


@dataclass
class SlackNewConversationView(SlackViewInterface):
    bot_access_token: str
    user_msg: str
    slack_user_id: str
    slack_to_openhands_user: SlackUser
    saas_user_auth: UserAuth
    channel_id: str
    message_ts: str
    thread_ts: str | None
    selected_repo: str | None
    should_extract: bool
    send_summary_instruction: bool
    conversation_id: str
    team_id: str
    attachment_image_urls: list[str] = field(default_factory=list, init=False)
    # Verified repositories cloned beside selected_repo, mentions that could
    # not be accessed, and verified mentions beyond the per-conversation limit.
    additional_repos: list[Repository] = field(default_factory=list, init=False)
    inaccessible_repos: list[str] = field(default_factory=list, init=False)
    skipped_repos: list[str] = field(default_factory=list, init=False)
    # Names the conversation's org in the reply when the user belongs to several.
    org_note: str = field(default='', init=False)

    trigger: SlackTrigger | None = field(default=None, kw_only=True)

    def _get_initial_prompt(self, text: str, blocks: list[dict]) -> str:
        bot_id = get_slack_bot_id(blocks)
        return text.replace(f'<@{bot_id}>', '').strip()

    def _process_attachment_content_for_message(self, message: dict) -> list[str]:
        attachment_content = collect_message_attachment_content(
            WebClient(token=self.bot_access_token),
            self.bot_access_token,
            message,
        )
        self.attachment_image_urls.extend(attachment_content.image_urls)
        return attachment_content.descriptions

    def _format_slack_message_context(self, message: dict) -> str:
        return message.get('text') or ''

    def _build_message_content(self, text: str) -> list[TextContent | ImageContent]:
        content: list[TextContent | ImageContent] = [TextContent(text=text)]
        if self.attachment_image_urls:
            content.append(ImageContent(image_urls=self.attachment_image_urls))
        return content

    async def _get_history(self) -> list[dict]:
        mode = SLACK_CONTEXT_MODE
        if mode == SlackContextMode.MENTION_ONLY or (
            mode == SlackContextMode.REQUESTER_ONLY and not self.thread_ts
        ):
            return []

        client = WebClient(token=self.bot_access_token, timeout=SLACK_HISTORY_TIMEOUT)
        fetch = (
            client.conversations_replies
            if self.thread_ts
            else client.conversations_history
        )
        thread = {'ts': self.thread_ts} if self.thread_ts else {}
        try:
            result = await asyncio.to_thread(
                fetch,
                channel=self.channel_id,
                latest=self.message_ts,
                inclusive=mode == SlackContextMode.LEGACY,
                limit=HISTORY_LIMIT + 1,
                **thread,
            )
        except (SlackClientError, OSError) as exc:
            missing_scope = (
                isinstance(exc, SlackApiError)
                and exc.response.get('error') == 'missing_scope'
            )
            if mode == SlackContextMode.LEGACY:
                if missing_scope:
                    raise SlackError(SlackErrorCode.MISSING_SLACK_SCOPES) from exc
                raise
            if missing_scope:
                logger.warning(
                    'slack_history_missing_scope', extra={'mode': mode.value}
                )
            else:
                logger.info('slack_history_unavailable', extra={'mode': mode.value})
            return []
        return result.get('messages') or []

    def get_trigger(self) -> SlackTrigger:
        return self.trigger or SlackTrigger(text=self.user_msg)

    async def _get_trigger_prompt(self) -> str:
        self.attachment_image_urls = []
        trigger = self.get_trigger()
        text = trigger.text
        if trigger.bot_user_id:
            text = text.replace(f'<@{trigger.bot_user_id}>', '')
        text = text.strip()
        if trigger.file_ids:
            descriptions = await asyncio.to_thread(
                self._process_attachment_content_for_message,
                {'files': [{'id': file_id} for file_id in trigger.file_ids]},
            )
            if descriptions:
                text = text or 'Please review the attached Slack file(s).'
                text += (
                    '\n\nSlack attachments included with this message:\n'
                    + '\n'.join(descriptions)
                )
        return text

    async def _get_instructions(self, jinja_env: Environment) -> tuple[str, str]:
        """Build the initial user message and any legacy system instructions."""
        messages = await self._get_history()
        user_message = await self._get_trigger_prompt()
        earlier = _earlier_messages(messages, self.message_ts)
        mode = SLACK_CONTEXT_MODE

        if mode == SlackContextMode.REQUESTER_ONLY:
            earlier = [
                message
                for message in earlier
                if message.get('user') == self.slack_user_id
                and not message.get('bot_id')
                and not message.get('app_id')
                and message.get('subtype') in (None, 'thread_broadcast', 'file_share')
                and message.get('thread_ts') in (None, self.thread_ts)
                and (message.get('text') or '').strip()
            ]
        context_messages = [
            text
            for message in earlier
            if (text := self._format_slack_message_context(message))
        ][-HISTORY_LIMIT:]
        logger.info(
            'slack_context_selected',
            extra={
                'mode': mode.value,
                'history_count': len(messages),
                'included_count': len(context_messages),
            },
        )
        if mode == SlackContextMode.LEGACY and not context_messages:
            return user_message, ''

        if mode == SlackContextMode.REQUESTER_ONLY and context_messages:
            attributed = '\n'.join(
                f'Slack user {self.slack_user_id}: {text}' for text in context_messages
            )
            user_message += f'\n\nEarlier messages in this thread:\n{attributed}'

        template = jinja_env.get_template('user_message_conversation_instructions.j2')
        return user_message, template.render(
            messages=context_messages if mode == SlackContextMode.LEGACY else [],
            username=self.slack_to_openhands_user.slack_display_name,
            conversation_url=CONVERSATION_URL,
        )

    def _verify_necessary_values_are_set(self):
        if not self.selected_repo:
            raise ValueError(
                'Attempting to start conversation without confirming selected repo from user'
            )

    @property
    def thread_parent_id(self) -> str:
        # Conversations can start in a thread reply too; a thread is always
        # identified by its parent (root level) message.
        return self.thread_ts or self.message_ts

    async def _claim_thread(self) -> SlackConversation:
        """Claim this thread for the conversation about to start.

        Raises the requester-only SlackError when the thread already has a
        conversation, has one starting, or has several.
        """
        user_info: SlackUser = self.slack_to_openhands_user
        # A claim can only be lost to a row that then disappears (its start
        # failed); try again a bounded number of times.
        for _ in range(3):
            lookup = await slack_conversation_store.claim_thread(
                channel_id=self.channel_id,
                parent_id=self.thread_parent_id,
                conversation_id=self.conversation_id,
                keycloak_user_id=user_info.keycloak_user_id,
                org_id=user_info.org_id,
            )
            if lookup.state is SlackThreadState.CLAIMED:
                assert lookup.conversation is not None
                logger.info(
                    'slack_thread_claimed',
                    extra={
                        'channel_id': self.channel_id,
                        'conversation_id': self.conversation_id,
                        'keycloak_user_id': user_info.keycloak_user_id,
                        'org_id': user_info.org_id,
                        'parent_id': self.thread_parent_id,
                    },
                )
                return lookup.conversation
            lookup = await settle_starting_thread(lookup)
            if lookup.state is not SlackThreadState.NONE:
                logger.info(
                    'slack_thread_claim_lost',
                    extra={
                        'channel_id': self.channel_id,
                        'parent_id': self.thread_parent_id,
                        'thread_state': lookup.state.value,
                    },
                )
                raise thread_routing_error(lookup.state)
        raise thread_routing_error(SlackThreadState.STARTING)

    async def _settle_claim(self, claim: SlackConversation, started: bool) -> None:
        """Promote the claim of a started conversation, or release a failed one.

        Failures are logged, not raised: a claim left pending is settled later
        from its start task's status.
        """
        try:
            if started:
                settled = await slack_conversation_store.promote_claim(
                    claim.id, claim.conversation_id
                )
            else:
                settled = await slack_conversation_store.release_claim(
                    claim.id, claim.conversation_id
                )
        except Exception:
            logger.exception(
                'slack_thread_claim_settle_failed', extra={'started': started}
            )
            return
        if not settled:
            logger.warning('slack_thread_claim_missing', extra={'started': started})

    async def _record_start_task(self, claim: SlackConversation, task_id: UUID):
        try:
            await slack_conversation_store.record_start_task(
                claim.id, claim.conversation_id, task_id
            )
        except Exception:
            logger.exception('slack_thread_start_task_record_failed')

    async def _begin_create(self, claim: SlackConversation) -> None:
        """Take the thread's permission to create the conversation.

        Called with the start paused at its STARTING_CONVERSATION checkpoint,
        before it is resumed to ask the agent server. Raises when the claim is
        no longer this start's (it stalled and was released, so another start
        may hold the thread) or the permission cannot be recorded; the start
        must then not be resumed.
        """
        if await slack_conversation_store.begin_create(claim.id, claim.conversation_id):
            return
        logger.warning(
            'slack_thread_start_superseded',
            extra={
                'channel_id': self.channel_id,
                'parent_id': self.thread_parent_id,
                'conversation_id': claim.conversation_id,
            },
        )
        raise SlackError(SlackErrorCode.THREAD_START_SUPERSEDED)

    def _create_slack_v1_callback_processor(self) -> SlackV1CallbackProcessor:
        """Create a SlackV1CallbackProcessor for V1 conversation handling."""
        return SlackV1CallbackProcessor(
            slack_view_data={
                'channel_id': self.channel_id,
                'message_ts': self.message_ts,
                'thread_ts': self.thread_ts,
                'team_id': self.team_id,
                'slack_user_id': self.slack_user_id,
            }
        )

    async def create_or_update_conversation(self, jinja: Environment) -> str:
        """Create a new conversation."""
        self._verify_necessary_values_are_set()

        provider_tokens = await self.saas_user_auth.get_provider_tokens()

        self._resolved_git_provider = None
        if self.selected_repo and provider_tokens:
            provider_handler = ProviderHandler(provider_tokens)
            repository = await provider_handler.verify_repo_provider(self.selected_repo)
            self._resolved_git_provider = repository.git_provider

        keycloak_user_id = self.slack_to_openhands_user.keycloak_user_id
        if self._resolved_git_provider and self.selected_repo:
            self.resolved_org_id = await resolve_org_for_repo(
                provider=self._resolved_git_provider.value,
                full_repo_name=self.selected_repo,
                keycloak_user_id=keycloak_user_id,
            )
        else:
            self.resolved_org_id = await resolve_org_for_user(keycloak_user_id)
        self.org_note = await org_note_for_reply(keycloak_user_id, self.resolved_org_id)

        await self._create_v1_conversation(jinja)
        return self.conversation_id

    async def _create_v1_conversation(self, jinja: Environment) -> None:
        """Create conversation using the new V1 app conversation system."""
        user_instructions, conversation_instructions = await self._get_instructions(
            jinja
        )

        initial_message = SendMessageRequest(
            role='user', content=self._build_message_content(user_instructions)
        )

        slack_callback_processor = self._create_slack_v1_callback_processor()

        git_provider = self._resolved_git_provider

        injector_state = InjectorState()

        self.conversation_id = uuid4().hex
        start_request = AppConversationStartRequest(
            conversation_id=UUID(self.conversation_id),
            system_message_suffix=conversation_instructions,
            initial_message=initial_message,
            selected_repository=self.selected_repo,
            git_provider=git_provider,
            # Cloned beside the primary; a failed clone is reported on the
            # conversation and does not stop the start (require_all stays off).
            additional_repositories=[
                AdditionalRepositoryRequest(
                    repository=repo.full_name, git_provider=repo.git_provider
                )
                for repo in self.additional_repos
            ]
            or None,
            title=f'Slack conversation from {self.slack_to_openhands_user.slack_display_name}',
            trigger=ConversationTrigger.SLACK,
            processors=[slack_callback_processor],
        )

        slack_user_context = ResolverUserContext(
            saas_user_auth=self.saas_user_auth,
            resolver_org_id=self.resolved_org_id,
        )
        setattr(injector_state, USER_CONTEXT_ATTR, slack_user_context)

        # Claimed only now, as the start begins, so a picker left open claims
        # nothing. Every start for this thread across workers goes through the
        # claim; only its holder starts a conversation.
        claim = await self._claim_thread()
        heartbeat = asyncio.create_task(keep_claim_alive(claim))
        last_task: AppConversationStartTask | None = None
        ready = False
        # Set once the start has been resumed past its STARTING_CONVERSATION
        # checkpoint, i.e. allowed to ask the agent server for the
        # conversation. Until then no conversation can exist.
        create_requested = False
        try:
            async with get_app_conversation_service(
                injector_state
            ) as app_conversation_service:
                starts = app_conversation_service.start_app_conversation(start_request)
                try:
                    async for task in starts:
                        if last_task is None:
                            await self._record_start_task(claim, task.id)
                        last_task = task
                        stopped = task.status == AppConversationStartTaskStatus.ERROR
                        outcome = slack_start_outcome(
                            task, self.conversation_id, stopped=stopped
                        )
                        if outcome is SlackStartOutcome.STARTED and not ready:
                            # Map the thread as soon as the conversation
                            # exists; an error or a cancellation after READY
                            # never unmaps it.
                            ready = True
                            await asyncio.shield(
                                self._settle_claim(claim, started=True)
                            )
                        if stopped:
                            await raise_for_stopped_start(
                                claim,
                                task,
                                ready=ready,
                                create_requested=create_requested,
                                settle=self._settle_claim,
                            )
                        if not create_requested and task.agent_server_url is not None:
                            # The service saved this task (STARTING_CONVERSATION)
                            # and is paused; it asks the agent server for the
                            # conversation only when resumed. Resume only with
                            # the thread's permission, so a start whose claim
                            # was released never creates one.
                            await self._begin_create(claim)
                            create_requested = True
                finally:
                    await _close_start(starts)
        except BaseException:
            # Includes cancellation. A start never resumed past its checkpoint
            # created nothing, so its claim is freed, shielded from a further
            # cancellation. A start that may have asked keeps the thread.
            if not create_requested and not ready:
                await asyncio.shield(self._settle_claim(claim, started=False))
            raise
        finally:
            heartbeat.cancel()

        if not ready:
            if not create_requested:
                # The start ended before its checkpoint without an error.
                await self._settle_claim(claim, started=False)
                raise StartingConvoException(
                    'Failed to start the conversation. Please try again.'
                )
            logger.warning(
                'slack_thread_start_unfinished',
                extra={'conversation_id': self.conversation_id},
            )
            raise StartingConvoException(
                'The conversation did not finish starting. '
                'Mention me again in this thread in a moment.'
            )

        logger.info(f'[Slack V1]: Created new conversation: {self.conversation_id}')

    def get_response_msg(self) -> str:
        user_info: SlackUser = self.slack_to_openhands_user
        conversation_link = CONVERSATION_URL.format(self.conversation_id)
        # Name the repos so the user can confirm we picked the right ones.
        if self.selected_repo:
            prefix = f"I'm on it in {self.selected_repo}"
            if self.additional_repos:
                prefix += f', together with {join_names([r.full_name for r in self.additional_repos])}'
            prefix += '!'
        else:
            prefix = "I'm on it!"
        message = f'{prefix} {user_info.slack_display_name} can [track my progress here]({conversation_link}){self.org_note}.'
        message += MentionedRepositories(
            inaccessible=self.inaccessible_repos, skipped=self.skipped_repos
        ).notes()
        return message


@dataclass
class SlackNewConversationFromRepoFormView(SlackNewConversationView):
    # Repositories picked after the first one, in selection order.
    requested_additional_repos: list[str] = field(default_factory=list)

    def _verify_necessary_values_are_set(self):
        # Exclude selected repo check from parent
        # User can start conversations without a repo when specified via the repo selection form
        return


@dataclass
class SlackUpdateExistingConversationView(SlackNewConversationView):
    slack_conversation: SlackConversation

    async def _get_instructions(self, jinja_env: Environment) -> tuple[str, str]:
        self.attachment_image_urls = []
        client = WebClient(token=self.bot_access_token)
        try:
            result = client.conversations_replies(
                channel=self.channel_id,
                ts=self.message_ts,
                inclusive=True,
                latest=self.message_ts,
                limit=1,  # Get exact user message, in future we can be smarter with collecting additional context
            )
        except SlackApiError as e:
            if e.response.get('error') == 'missing_scope':
                raise SlackError(SlackErrorCode.MISSING_SLACK_SCOPES) from e
            raise

        slack_message = result['messages'][0]
        user_message = self._get_initial_prompt(
            slack_message['text'], slack_message['blocks']
        )
        attachment_descriptions = self._process_attachment_content_for_message(
            slack_message
        )
        if attachment_descriptions:
            user_message = user_message or 'Please review the attached Slack file(s).'
            user_message = (
                f'{user_message}\n\nSlack attachments included with this message:\n'
                + '\n'.join(attachment_descriptions)
            )

        return user_message, ''

    async def send_message_to_v1_conversation(self, jinja: Environment):
        """Send a message to a v1 conversation using the agent server API."""
        # Import services within the method to avoid circular imports
        from openhands.agent_server.models import SendMessageRequest
        from openhands.app_server.config import (
            get_app_conversation_info_service,
            get_db_session,
            get_httpx_client,
            get_sandbox_service,
        )
        from openhands.app_server.event_callback.util import (
            agent_server_error_detail,
            ensure_conversation_found,
            get_agent_server_url_from_sandbox,
        )
        from openhands.app_server.sandbox.sandbox_router import (
            resume_sandbox_for_user,
        )
        from openhands.app_server.services.injector import InjectorState
        from openhands.app_server.user.auth_user_context import AuthUserContext
        from openhands.app_server.user.specifiy_user_context import (
            ADMIN,
            USER_CONTEXT_ATTR,
        )

        state = InjectorState()
        setattr(state, USER_CONTEXT_ATTR, ADMIN)

        async with (
            get_app_conversation_info_service(state) as app_conversation_info_service,
            get_sandbox_service(state) as sandbox_service,
            get_httpx_client(state) as httpx_client,
        ):
            app_conversation_info = ensure_conversation_found(
                await app_conversation_info_service.get_app_conversation_info(
                    UUID(self.conversation_id)
                ),
                UUID(self.conversation_id),
            )

            sandbox = await sandbox_service.get_sandbox(
                app_conversation_info.sandbox_id
            )

            if sandbox and sandbox.status == SandboxStatus.PAUSED:
                logger.info('[Slack V1]: Attempting to resume paused sandbox')
                if self.saas_user_auth is None:
                    # Never resume without an authenticated actor: the
                    # injector context here is ADMIN (OHE-4328).
                    raise StartingConvoException(
                        'Could not resume this conversation: your OpenHands '
                        'account could not be verified.'
                    )
                # The same lifecycle as the HTTP and webhook resume (OHE-4328):
                # relay lease revoked on a pod change, credentials restored
                # for the Slack user who sent this message. The restoration
                # finishes before the message reaches the agent.
                async with get_db_session(state) as db_session:
                    restore_task = await resume_sandbox_for_user(
                        app_conversation_info.sandbox_id,
                        AuthUserContext(user_auth=self.saas_user_auth),
                        sandbox_service,
                        db_session,
                    )
                if restore_task is not None:
                    await restore_task

            running_sandbox = await sandbox_service.wait_for_sandbox_running(
                app_conversation_info.sandbox_id,
                timeout=120,
                poll_interval=2,
                httpx_client=httpx_client,
            )

            assert running_sandbox.session_api_key is not None, (
                f'No session API key for sandbox: {running_sandbox.id}'
            )

            agent_server_url = get_agent_server_url_from_sandbox(running_sandbox)

            user_msg, _ = await self._get_instructions(jinja)

            send_message_request = SendMessageRequest(
                role='user', content=self._build_message_content(user_msg), run=True
            )

            url = f'{agent_server_url.rstrip("/")}/api/conversations/{UUID(self.conversation_id)}/events'

            headers = {'X-Session-API-Key': running_sandbox.session_api_key}
            payload = send_message_request.model_dump()

            try:
                response = await httpx_client.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=30.0,
                )
                response.raise_for_status()

            except httpx.HTTPStatusError as e:
                detail = redact_text_secrets(
                    redact_api_key_literals(agent_server_error_detail(e))
                )
                logger.exception(
                    '[Slack V1] Failed to send message to conversation %s: %s',
                    self.conversation_id,
                    detail,
                    stack_info=True,
                )
                raise StartingConvoException(
                    f'Failed to send your message to the conversation: {detail}'
                ) from e

            except Exception as e:
                logger.exception(
                    '[Slack V1] Failed to send message to conversation %s: %s',
                    self.conversation_id,
                    str(e),
                    stack_info=True,
                )
                raise Exception('Failed to send message to v1 conversation') from e

    async def create_or_update_conversation(self, jinja: Environment) -> str:
        """Send new user message to conversation."""
        user_info: SlackUser = self.slack_to_openhands_user

        user_id = user_info.keycloak_user_id

        # Org management in the future will get rid of this
        # For now, only user that created the conversation can send follow up messages to it
        if user_id != self.slack_conversation.keycloak_user_id:
            raise StartingConvoException(
                f'{user_info.slack_display_name} is not authorized to send messages to this conversation.'
            )

        # All conversations use V1 app conversation system
        await self.send_message_to_v1_conversation(jinja)

        return self.conversation_id

    def get_response_msg(self):
        user_info: SlackUser = self.slack_to_openhands_user
        conversation_link = CONVERSATION_URL.format(self.conversation_id)
        return f"I'm on it! {user_info.slack_display_name} can [continue tracking my progress here]({conversation_link})."


class SlackFactory:
    @staticmethod
    def did_user_select_repo_from_form(message: Message):
        payload = message.message
        return 'selected_repo' in payload

    @staticmethod
    async def resolve_thread(message: Message) -> SlackThreadLookup:
        """What the message's thread is linked to.

        Top-level mentions, replies, OAuth replays and picker submissions are
        all looked up by the same key: the channel and the thread's parent
        message (thread_ts for a reply, the message itself at top level).
        """
        payload = message.message
        parent_id = payload.get('thread_ts') or payload['message_ts']
        return await resolve_slack_thread(payload['channel_id'], parent_id)

    @staticmethod
    async def create_slack_view_from_payload(
        message: Message, slack_user: SlackUser | None, saas_user_auth: UserAuth | None
    ):
        payload = message.message
        slack_user_id = payload['slack_user_id']
        channel_id = payload.get('channel_id')
        message_ts = payload.get('message_ts')
        thread_ts = payload.get('thread_ts')
        team_id = payload['team_id']
        trigger_data = payload.get('trigger')
        trigger = SlackTrigger.model_validate(trigger_data) if trigger_data else None
        user_msg = trigger.text if trigger else payload.get('user_msg')

        bot_access_token = await slack_team_store.get_team_bot_token(team_id)
        if not bot_access_token:
            logger.error(
                'Did not find slack team',
                extra={
                    'slack_user_id': slack_user_id,
                    'channel_id': channel_id,
                },
            )
            raise Exception('Did not find slack team')

        # Determine if this is a known slack user by openhands
        # Return SlackMessageView (not SlackViewInterface) for unauthenticated users
        if not slack_user or not saas_user_auth or not channel_id or not message_ts:
            return SlackMessageView(
                bot_access_token=bot_access_token,
                slack_user_id=slack_user_id,
                channel_id=channel_id or '',
                message_ts=message_ts or '',
                thread_ts=thread_ts,
                team_id=team_id,
            )

        if not isinstance(user_msg, str) or (not user_msg and trigger is None):
            raise ValueError('user_msg is required but was not provided in payload')
        assert channel_id is not None
        assert message_ts is not None

        thread = await asyncio.wait_for(
            SlackFactory.resolve_thread(message),
            timeout=GENERAL_TIMEOUT,
        )
        if thread.state in (
            SlackThreadState.DUPLICATE,
            SlackThreadState.STARTING,
            SlackThreadState.UNCONFIRMED,
        ) or (
            thread.state is SlackThreadState.MAPPED
            and SlackFactory.did_user_select_repo_from_form(message)
        ):
            # A duplicate, still-starting or unconfirmed thread is not routed
            # at all. A picker answered after the thread got its conversation
            # is not run, and its repository choice is not used: the requester
            # is asked to mention again to continue the existing conversation.
            raise thread_routing_error(thread.state)

        conversation = thread.conversation
        if conversation:
            logger.info(
                'Found existing slack conversation',
                extra={
                    'conversation_id': conversation.conversation_id,
                    'parent_id': conversation.parent_id,
                },
            )
            return SlackUpdateExistingConversationView(
                bot_access_token=bot_access_token,
                user_msg=user_msg,
                slack_user_id=slack_user_id,
                slack_to_openhands_user=slack_user,
                saas_user_auth=saas_user_auth,
                channel_id=channel_id,
                message_ts=message_ts,
                thread_ts=thread_ts,
                selected_repo=None,
                should_extract=True,
                send_summary_instruction=True,
                conversation_id=conversation.conversation_id,
                slack_conversation=conversation,
                team_id=team_id,
            )

        elif SlackFactory.did_user_select_repo_from_form(message):
            return SlackNewConversationFromRepoFormView(
                bot_access_token=bot_access_token,
                user_msg=user_msg,
                trigger=trigger,
                slack_user_id=slack_user_id,
                slack_to_openhands_user=slack_user,
                saas_user_auth=saas_user_auth,
                channel_id=channel_id,
                message_ts=message_ts,
                thread_ts=thread_ts,
                selected_repo=payload['selected_repo'],
                should_extract=True,
                send_summary_instruction=True,
                conversation_id='',
                team_id=team_id,
                requested_additional_repos=payload.get('additional_repos') or [],
            )

        else:
            return SlackNewConversationView(
                bot_access_token=bot_access_token,
                user_msg=user_msg,
                trigger=trigger,
                slack_user_id=slack_user_id,
                slack_to_openhands_user=slack_user,
                saas_user_auth=saas_user_auth,
                channel_id=channel_id,
                message_ts=message_ts,
                thread_ts=thread_ts,
                selected_repo=None,
                should_extract=True,
                send_summary_instruction=True,
                conversation_id='',
                team_id=team_id,
            )


# Type alias for all authenticated Slack view types that can start conversations
SlackViewType = (
    SlackNewConversationView
    | SlackNewConversationFromRepoFormView
    | SlackUpdateExistingConversationView
)
