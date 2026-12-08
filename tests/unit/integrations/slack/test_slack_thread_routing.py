"""One Slack thread, one conversation.

Drives SlackManager end to end with the thread store on real PostgreSQL. Slack,
Redis and the conversation service are faked; every identifier is synthetic.

The fake start service pauses at STARTING_CONVERSATION like the real one, and
counts a conversation as created only when it is resumed past that checkpoint
(where the real service asks the agent server).
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from integrations.models import Message, SourceType
from integrations.slack.slack_errors import SlackErrorCode
from integrations.slack.slack_manager import SlackManager
from integrations.slack.slack_types import SlackTrigger
from integrations.slack.slack_view import (
    SlackCallbackRef,
    SlackNewConversationView,
    SlackUpdateExistingConversationView,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
)
from openhands.app_server.user_auth.user_auth import UserAuth
from storage.slack_conversation import (
    SLACK_CONVERSATION_ACTIVE,
    SLACK_CONVERSATION_PENDING,
    SlackConversation,
)
from storage.slack_conversation_store import SlackConversationStore
from storage.slack_user import SlackUser

TEAM = 'T0SYNTH'
CHANNEL = 'C0SYNTH'
PARENT_TS = '1700000000.000100'
REPLY_TS = '1700000000.000200'
THIRD_TS = '1700000000.000300'
OWNER = 'U0OWNER'
OTHER = 'U0OTHER'
KEYCLOAK_IDS = {OWNER: 'kc-owner', OTHER: 'kc-other'}

Status = AppConversationStartTaskStatus
AGENT_SERVER_URL = 'http://agent-server.invalid'


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return None
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def getdel(self, key):
        return self.values.pop(key, None)


class FakeStarts:
    """Stands in for get_app_conversation_service; records each start."""

    def __init__(self, session_maker: async_sessionmaker) -> None:
        self.session_maker = session_maker
        self.requests: list[AppConversationStartRequest] = []
        # Conversations whose start was resumed past STARTING_CONVERSATION,
        # i.e. that the agent server was asked to create.
        self.created: list[UUID] = []
        # Whether the thread's row recorded permission to create when each of
        # those starts was resumed.
        self.allowed_when_created: list[bool] = []
        self.script: Callable[
            [AppConversationStartRequest], AsyncIterator[AppConversationStartTask]
        ] = self.ready

    def __call__(self, _state):
        return self._context()

    @asynccontextmanager
    async def _context(self):
        yield self

    async def start_app_conversation(self, request):
        self.requests.append(request)
        async for task in self.script(request):
            checkpoint = task.status is Status.STARTING_CONVERSATION
            yield task
            if checkpoint:
                self.created.append(request.conversation_id)
                self.allowed_when_created.append(
                    await self._create_allowed(request.conversation_id.hex)
                )

    async def _create_allowed(self, conversation_id: str) -> bool:
        async with self.session_maker() as session:
            allowed = await session.scalar(
                select(SlackConversation.create_started_at.is_not(None)).where(
                    SlackConversation.conversation_id == conversation_id
                )
            )
        return bool(allowed)

    @staticmethod
    def task(request, status: Status) -> AppConversationStartTask:
        return AppConversationStartTask(
            created_by_user_id='kc-owner', request=request, status=status
        )

    @staticmethod
    def _requesting_conversation(task: AppConversationStartTask):
        # As the service does just before it asks the agent server to create
        # the conversation.
        task.status = Status.STARTING_CONVERSATION
        task.agent_server_url = AGENT_SERVER_URL

    @staticmethod
    def _ready(task: AppConversationStartTask, request):
        task.status = Status.READY
        task.app_conversation_id = request.conversation_id

    @staticmethod
    def _error(task: AppConversationStartTask):
        task.status = Status.ERROR
        task.detail = 'synthetic failure.'

    async def ready(self, request):
        task = self.task(request, Status.WORKING)
        yield task
        self._requesting_conversation(task)
        yield task
        self._ready(task, request)
        yield task

    async def error(self, request):
        """ERROR before the conversation was requested."""
        task = self.task(request, Status.WORKING)
        yield task
        self._error(task)
        yield task

    async def fails_before_task(self, request):
        if request is not None:
            raise RuntimeError('synthetic failure before the start task')
        yield self.task(request, Status.WORKING)  # pragma: no cover

    async def raises_before_request(self, request):
        """The generator raises after its start task but before the request."""
        yield self.task(request, Status.WORKING)
        raise RuntimeError('synthetic failure before the request')

    async def error_after_request(self, request):
        """ERROR once the conversation was requested; it may exist."""
        task = self.task(request, Status.WORKING)
        yield task
        self._requesting_conversation(task)
        yield task
        self._error(task)
        yield task

    async def error_after_ready(self, request):
        """ERROR after READY, e.g. while processing queued messages."""
        task = self.task(request, Status.WORKING)
        yield task
        self._requesting_conversation(task)
        yield task
        self._ready(task, request)
        yield task
        self._error(task)
        yield task

    async def lost_after_request(self, request):
        task = self.task(request, Status.WORKING)
        yield task
        self._requesting_conversation(task)
        yield task
        raise RuntimeError('synthetic outcome unknown')


def _stored_task(
    row: SlackConversation,
    status: Status,
    *,
    requested: bool = False,
    ready: bool = False,
) -> AppConversationStartTask:
    """The start task of a pending row, as the start-task store returns it."""
    return AppConversationStartTask(
        id=row.start_task_id or uuid4(),
        created_by_user_id='kc-owner',
        request=AppConversationStartRequest(),
        status=status,
        agent_server_url=AGENT_SERVER_URL if requested or ready else None,
        app_conversation_id=UUID(row.conversation_id) if ready else None,
    )


def _callback(
    channel_id: str | None = CHANNEL,
    parent_id: str | None = PARENT_TS,
    *,
    active: bool = True,
) -> SlackCallbackRef:
    """A Slack callback saved for the conversation; by default, one that replies
    to the thread under test."""
    return SlackCallbackRef(channel_id, parent_id, active)


def _slack_user(slack_user_id: str) -> SlackUser:
    user = SlackUser()
    user.slack_user_id = slack_user_id
    user.keycloak_user_id = KEYCLOAK_IDS[slack_user_id]
    user.slack_display_name = f'Synthetic {slack_user_id}'
    user.org_id = None
    return user


def _user_auth() -> UserAuth:
    auth = MagicMock(spec=UserAuth)
    auth.get_provider_tokens = AsyncMock(return_value={})
    return auth


@pytest.fixture
def harness(async_session_maker: async_sessionmaker) -> Iterator[dict]:
    redis = FakeRedis()
    starts = FakeStarts(async_session_maker)
    manager = SlackManager(token_manager=MagicMock())
    users = {uid: (_slack_user(uid), _user_auth()) for uid in KEYCLOAK_IDS}
    start_task = AsyncMock(return_value=None)
    # The app server's record of a conversation, and the Slack callbacks saved
    # for it: none unless a test adds them.
    conversation_owner = AsyncMock(return_value=None)
    slack_callbacks = AsyncMock(return_value=[])
    with (
        patch('storage.slack_conversation_store.a_session_maker', async_session_maker),
        patch(
            'integrations.slack.slack_manager.get_redis_client_async',
            return_value=redis,
        ),
        patch('integrations.slack.slack_view.slack_team_store') as team_store,
        patch('integrations.slack.slack_view.get_app_conversation_service', starts),
        patch('integrations.slack.slack_view.get_start_task', start_task),
        patch(
            'integrations.slack.slack_view.get_conversation_owner', conversation_owner
        ),
        patch(
            'integrations.slack.slack_view.get_slack_callbacks',
            slack_callbacks,
        ),
        patch.object(
            SlackNewConversationView,
            '_get_instructions',
            AsyncMock(return_value=('synthetic request', '')),
        ),
        patch.object(
            SlackUpdateExistingConversationView,
            'send_message_to_v1_conversation',
            new_callable=AsyncMock,
        ) as continue_conversation,
        patch.object(
            manager,
            'authenticate_user',
            AsyncMock(side_effect=lambda slack_user_id: users[slack_user_id]),
        ),
        patch.object(manager, 'send_message', new_callable=AsyncMock) as sent,
        patch.object(manager, 'handle_slack_error', new_callable=AsyncMock) as errors,
        patch.object(manager, '_replace_repo_selection_form', new_callable=AsyncMock),
    ):
        team_store.get_team_bot_token = AsyncMock(return_value='xoxb-synthetic')
        yield {
            'manager': manager,
            'starts': starts,
            'redis': redis,
            'continue': continue_conversation,
            'sent': sent,
            'errors': errors,
            'start_task': start_task,
            'conversation_owner': conversation_owner,
            'slack_callbacks': slack_callbacks,
            'session_maker': async_session_maker,
        }


def _mention(message_ts: str, thread_ts: str | None, user: str = OWNER) -> Message:
    trigger = SlackTrigger(text='please help with this')
    return Message(
        source=SourceType.SLACK,
        message={
            'team_id': TEAM,
            'channel_id': CHANNEL,
            'slack_user_id': user,
            'message_ts': message_ts,
            'thread_ts': thread_ts,
            'user_msg': trigger.text,
            'trigger': trigger.model_dump(),
        },
    )


def _picker_action(
    message_ts: str, thread_ts: str | None, repo: str | None, user: str = OWNER
) -> dict:
    """The Start (with ``repo``) or No Repository click on a mention's picker."""
    suffix = f'{message_ts}:{thread_ts}'
    payload: dict = {
        'type': 'block_actions',
        'user': {'id': user},
        'container': {'channel_id': CHANNEL},
        'team': {'id': TEAM},
        'response_url': 'https://hooks.slack.invalid/actions/synthetic',
    }
    if repo is None:
        payload['actions'] = [{'action_id': f'no_repository:{suffix}', 'value': '-'}]
    else:
        payload['actions'] = [
            {'action_id': f'start_with_repositories:{suffix}', 'value': '-'}
        ]
        payload['state'] = {
            'values': {
                'block': {
                    f'repositories_select:{suffix}': {
                        'selected_options': [{'value': repo}]
                    }
                }
            }
        }
    return payload


async def _rows(session_maker, parent_ts: str = PARENT_TS) -> list[SlackConversation]:
    async with session_maker() as session:
        result = await session.execute(
            select(SlackConversation)
            .where(
                SlackConversation.channel_id == CHANNEL,
                SlackConversation.parent_id == parent_ts,
            )
            .order_by(SlackConversation.id)
        )
        return list(result.scalars().all())


def _error_codes(harness) -> list[SlackErrorCode]:
    return [call.args[1].code for call in harness['errors'].call_args_list]


async def _age_heartbeat(session_maker, row_id: int) -> None:
    """As if the row's holder had not shown it is alive for an hour."""
    async with session_maker() as session:
        await session.execute(
            text(
                'UPDATE slack_conversation SET heartbeat_at = now() - '
                "interval '1 hour' WHERE id = :row_id"
            ),
            {'row_id': row_id},
        )
        await session.commit()


async def _open_pickers_for_parent_and_reply(harness) -> None:
    manager = harness['manager']
    # A top-level mention and a reply in its thread, neither naming a repo.
    await manager.receive_message(_mention(PARENT_TS, None))
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    assert harness['starts'].requests == []
    assert await _rows(harness['session_maker']) == []


async def test_reply_picker_then_parent_picker_then_mention_uses_one_conversation(
    harness,
):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)

    # The reply's picker is answered first and starts the conversation.
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))
    assert len(starts.requests) == 1
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE
    assert row.conversation_id == starts.requests[0].conversation_id.hex
    assert row.keycloak_user_id == 'kc-owner'

    # The parent's delayed picker does not start a second one, and its
    # repository choice is reported as unused.
    await manager.receive_form_interaction(
        _picker_action(PARENT_TS, None, 'synthetic-org/synthetic-repo')
    )
    assert len(starts.requests) == 1
    assert _error_codes(harness) == [SlackErrorCode.THREAD_HAS_CONVERSATION]
    message = harness['errors'].call_args.args[1].get_user_message()
    assert 'repository selection was not used' in message
    assert 'synthetic-org/synthetic-repo' not in message

    # A third mention in the thread continues the single conversation.
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))
    harness['continue'].assert_awaited_once()
    assert len(starts.requests) == 1
    assert [r.conversation_id for r in await _rows(harness['session_maker'])] == [
        row.conversation_id
    ]
    assert _error_codes(harness) == [SlackErrorCode.THREAD_HAS_CONVERSATION]


async def test_sequential_mentions_on_one_mapping_keep_working(harness):
    manager = harness['manager']
    await manager.receive_message(_mention(PARENT_TS, None))
    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    for ts in ('1700000000.000400', '1700000000.000500', '1700000000.000600'):
        await manager.receive_message(_mention(ts, PARENT_TS))

    assert harness['continue'].await_count == 3
    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == []


async def test_concurrent_picker_starts_launch_one_conversation(harness):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)

    await asyncio.gather(
        manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None)),
        manager.receive_form_interaction(_picker_action(PARENT_TS, None, None)),
    )

    assert len(starts.requests) == 1
    assert len(await _rows(harness['session_maker'])) == 1
    assert _error_codes(harness) in (
        [SlackErrorCode.THREAD_HAS_CONVERSATION],
        [SlackErrorCode.THREAD_CONVERSATION_STARTING],
    )


async def test_start_while_another_is_in_flight_is_refused(harness):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    in_flight, finish = asyncio.Event(), asyncio.Event()

    async def slow(request):
        task = starts.task(request, Status.WORKING)
        yield task
        in_flight.set()
        await finish.wait()
        starts._requesting_conversation(task)
        yield task
        starts._ready(task, request)
        yield task

    starts.script = slow
    first = asyncio.create_task(
        manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))
    )
    await in_flight.wait()

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]
    assert len(starts.requests) == 1
    finish.set()
    await first
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE


async def test_owner_continues_and_non_owner_is_refused(harness):
    manager = harness['manager']
    await manager.receive_message(_mention(PARENT_TS, None))
    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    (row,) = await _rows(harness['session_maker'])

    await manager.receive_message(_mention(REPLY_TS, PARENT_TS, user=OTHER))

    harness['continue'].assert_not_awaited()
    refusal = harness['sent'].call_args.args[0]
    assert 'not authorized' in refusal
    assert row.conversation_id not in refusal
    assert len(harness['starts'].requests) == 1

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS, user=OWNER))
    harness['continue'].assert_awaited_once()
    assert [r.id for r in await _rows(harness['session_maker'])] == [row.id]


async def test_non_owner_delayed_picker_is_not_run(harness):
    manager = harness['manager']
    await manager.receive_message(_mention(PARENT_TS, None, user=OTHER))
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS, user=OWNER))
    await manager.receive_form_interaction(
        _picker_action(REPLY_TS, PARENT_TS, None, user=OWNER)
    )

    await manager.receive_form_interaction(
        _picker_action(PARENT_TS, None, None, user=OTHER)
    )

    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == [SlackErrorCode.THREAD_HAS_CONVERSATION]
    harness['continue'].assert_not_awaited()


async def test_oauth_replay_into_a_mapped_thread_continues_it(harness):
    manager = harness['manager']
    await manager.receive_message(_mention(PARENT_TS, None))
    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    identity = f'{TEAM}:{CHANNEL}:{OWNER}:{REPLY_TS}:{PARENT_TS}'
    harness['redis'].values[f'slack_pending_trigger:oauth:{identity}'] = SlackTrigger(
        text='please continue'
    ).model_dump_json()

    await manager.replay_linked_mention(
        {
            'team_id': TEAM,
            'channel_id': CHANNEL,
            'slack_user_id': OWNER,
            'message_ts': REPLY_TS,
            'thread_ts': PARENT_TS,
            'pending_trigger': True,
        }
    )

    harness['continue'].assert_awaited_once()
    assert len(harness['starts'].requests) == 1


async def test_already_duplicated_thread_fails_closed_and_keeps_its_rows(harness):
    manager, session_maker = harness['manager'], harness['session_maker']
    # The parent's picker is open when the thread turns out to be duplicated.
    await manager.receive_message(_mention(PARENT_TS, None))
    # As revision 233 leaves a thread that already had two rows: no status.
    async with session_maker() as session:
        for conversation_id in ('conv-old-1', 'conv-old-2'):
            await session.execute(
                text(
                    'INSERT INTO slack_conversation (conversation_id, channel_id, '
                    'keycloak_user_id, parent_id, v1_enabled, status) '
                    "VALUES (:conversation_id, :channel_id, 'kc-owner', "
                    ':parent_id, true, NULL)'
                ),
                {
                    'conversation_id': conversation_id,
                    'channel_id': CHANNEL,
                    'parent_id': PARENT_TS,
                },
            )
        await session.commit()
    before = [(r.id, r.conversation_id, r.status) for r in await _rows(session_maker)]

    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    assert _error_codes(harness) == [SlackErrorCode.THREAD_MAPPING_CONFLICT] * 2
    message = harness['errors'].call_args.args[1].get_user_message()
    assert 'start a new thread' in message
    assert 'administrator' in message
    assert 'conv-old' not in message
    harness['continue'].assert_not_awaited()
    assert harness['starts'].requests == []
    after = [(r.id, r.conversation_id, r.status) for r in await _rows(session_maker)]
    assert after == before


@pytest.mark.parametrize(
    'failure', ['error', 'fails_before_task', 'raises_before_request']
)
async def test_definite_start_failure_frees_the_thread_for_a_retry(harness, failure):
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))
    starts.script = getattr(starts, failure)

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    assert await _rows(harness['session_maker']) == []
    assert _error_codes(harness) == []

    starts.script = starts.ready
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(starts.requests) == 2
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE
    assert row.conversation_id == starts.requests[1].conversation_id.hex


async def test_error_after_ready_keeps_the_mapping_and_continues(harness):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    starts.script = starts.error_after_ready

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE
    assert row.conversation_id == starts.requests[0].conversation_id.hex
    assert 'Mention me again in this thread' in harness['sent'].call_args.args[0]

    starts.script = starts.ready
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    assert len(starts.requests) == 1
    assert _error_codes(harness) == [SlackErrorCode.THREAD_HAS_CONVERSATION]
    harness['continue'].assert_awaited_once()


async def test_error_after_request_without_slack_callback_allows_one_retry(harness):
    """The start ended in ERROR after asking for its conversation, and no Slack
    callback was saved for it: the requester is told to mention again, and the
    retry starts exactly one new conversation. The first one may exist on the
    agent server; it is left alone and nothing links it to the thread."""
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    starts.script = starts.error_after_request
    # Its app record may exist; that alone does not keep the thread.
    harness['conversation_owner'].return_value = 'kc-owner'

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    feedback = harness['sent'].call_args.args[0]
    assert 'Mention me again in this thread to try again' in feedback
    assert 'may have been created' not in feedback
    assert starts.requests[0].conversation_id.hex not in feedback
    assert await _rows(harness['session_maker']) == []
    assert _error_codes(harness) == []

    starts.script = starts.ready
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(starts.requests) == 2
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE
    assert row.conversation_id == starts.requests[1].conversation_id.hex
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))
    harness['continue'].assert_awaited_once()


async def test_concurrent_retries_after_a_failed_start_claim_once(harness):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    starts.script = starts.error_after_request
    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    assert await _rows(harness['session_maker']) == []
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    starts.script = starts.ready
    await asyncio.gather(
        manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None)),
        manager.receive_form_interaction(_picker_action(THIRD_TS, PARENT_TS, None)),
    )

    assert len(starts.requests) == 2
    (row,) = await _rows(harness['session_maker'])
    assert row.conversation_id == starts.requests[1].conversation_id.hex
    assert _error_codes(harness) in (
        [SlackErrorCode.THREAD_HAS_CONVERSATION],
        [SlackErrorCode.THREAD_CONVERSATION_STARTING],
    )


async def _start_with_unknown_outcome(harness) -> SlackConversation:
    """The parent's start is lost after requesting its conversation; the
    reply's picker is still open."""
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    starts.script = starts.lost_after_request
    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    starts.script = starts.ready
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_PENDING
    assert row.start_task_id is not None
    return row


@pytest.mark.parametrize(
    'stored,stale,expected',
    [
        (None, False, SlackErrorCode.THREAD_CONVERSATION_STARTING),
        (
            (Status.STARTING_CONVERSATION, {'requested': True}),
            False,
            SlackErrorCode.THREAD_CONVERSATION_STARTING,
        ),
        (None, True, SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED),
        (
            (Status.STARTING_CONVERSATION, {'requested': True}),
            True,
            SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED,
        ),
    ],
    ids=[
        'not-found',
        'still-running',
        'not-found-holder-gone',
        'running-holder-gone',
    ],
)
async def test_unknown_outcome_never_allows_another_start(
    harness, stored, stale, expected
):
    """Once a start was allowed to create, a start task that has not ended
    proves nothing: a live start reads as starting, a vanished one (stale, or
    lost without a stored ERROR) as unconfirmed."""
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    if stored is not None:
        status, flags = stored
        harness['start_task'].return_value = _stored_task(row, status, **flags)
    if stale:
        await _age_heartbeat(harness['session_maker'], row.id)

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == [expected, expected]
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]


@pytest.mark.parametrize(
    'failing', ['start_task', 'conversation_owner', 'slack_callbacks']
)
async def test_unreadable_evidence_never_allows_another_start(harness, failing):
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    await _age_heartbeat(harness['session_maker'], row.id)
    harness['start_task'].return_value = _stored_task(row, Status.ERROR, requested=True)
    harness['conversation_owner'].return_value = 'kc-owner'
    if failing == 'conversation_owner':
        # The owner is read only for a callback that replies to this thread.
        harness['slack_callbacks'].return_value = [_callback()]
    harness[failing].side_effect = ConnectionError('synthetic')

    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]


@pytest.mark.parametrize('status', [Status.READY, Status.ERROR])
async def test_stored_ready_maps_an_unknown_outcome_and_continues_it(harness, status):
    """READY, or an ERROR after READY, both name this conversation."""
    manager = harness['manager']
    pending = await _start_with_unknown_outcome(harness)
    harness['start_task'].return_value = _stored_task(pending, status, ready=True)

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    harness['continue'].assert_awaited_once()
    assert len(harness['starts'].requests) == 1
    (row,) = await _rows(harness['session_maker'])
    assert (row.id, row.status) == (pending.id, SLACK_CONVERSATION_ACTIVE)


# ---------------------------------------------------------------------------
# Recovery of stalled starts (OHE-4332 follow-up)
# ---------------------------------------------------------------------------


async def _wait_until(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=5)


async def test_start_asks_for_its_conversation_only_with_the_threads_permission(
    harness,
):
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    assert starts.created == [starts.requests[0].conversation_id]
    assert starts.allowed_when_created == [True]
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE
    assert row.create_started_at is not None


async def _leave_claim_as_killed_worker(
    harness, *, record_task: bool
) -> SlackConversation:
    """A pending row whose worker died before its create checkpoint."""
    lookup = await SlackConversationStore().claim_thread(
        channel_id=CHANNEL,
        parent_id=PARENT_TS,
        conversation_id=uuid4().hex,
        keycloak_user_id='kc-owner',
        org_id=None,
    )
    assert lookup.conversation is not None
    if record_task:
        await SlackConversationStore().record_start_task(
            lookup.conversation.id, lookup.conversation.conversation_id, uuid4()
        )
    (row,) = await _rows(harness['session_maker'])
    return row


@pytest.mark.parametrize(
    'record_task', [False, True], ids=['task-never-recorded', 'task-not-found']
)
async def test_killed_worker_before_create_frees_the_thread_once_it_is_stale(
    harness, record_task
):
    manager, starts = harness['manager'], harness['starts']
    row = await _leave_claim_as_killed_worker(harness, record_task=record_task)

    # Its holder may still be alive: the thread is starting.
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]

    await _age_heartbeat(harness['session_maker'], row.id)
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(THIRD_TS, PARENT_TS, None))

    assert len(starts.requests) == 1
    assert starts.created == [starts.requests[0].conversation_id]
    (new_row,) = await _rows(harness['session_maker'])
    assert new_row.status == SLACK_CONVERSATION_ACTIVE
    assert new_row.conversation_id == starts.requests[0].conversation_id.hex
    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]


async def test_stopped_start_before_create_frees_the_thread_without_waiting(harness):
    manager, starts = harness['manager'], harness['starts']
    row = await _leave_claim_as_killed_worker(harness, record_task=True)
    harness['start_task'].return_value = _stored_task(row, Status.ERROR)

    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(starts.requests) == 1
    (new_row,) = await _rows(harness['session_maker'])
    assert new_row.conversation_id == starts.requests[0].conversation_id.hex
    assert _error_codes(harness) == []


async def test_cancelled_before_create_frees_the_thread(harness):
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))
    stalled = asyncio.Event()

    async def stall_before_request(request):
        yield starts.task(request, Status.WORKING)
        stalled.set()
        await asyncio.Event().wait()
        yield starts.task(request, Status.STARTING_CONVERSATION)  # pragma: no cover

    starts.script = stall_before_request
    first = asyncio.create_task(
        manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    )
    await _wait_until(stalled)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert await _rows(harness['session_maker']) == []
    assert starts.created == []

    starts.script = starts.ready
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))
    assert starts.created == [starts.requests[1].conversation_id]
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE


async def test_cancelled_after_create_was_requested_keeps_the_thread(harness):
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))
    requesting = asyncio.Event()

    async def stall_in_request(request):
        task = starts.task(request, Status.WORKING)
        yield task
        starts._requesting_conversation(task)
        yield task
        # Resumed: the create request is in flight.
        requesting.set()
        await asyncio.Event().wait()
        yield task  # pragma: no cover

    starts.script = stall_in_request
    first = asyncio.create_task(
        manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    )
    await _wait_until(requesting)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_PENDING
    assert row.create_started_at is not None
    assert starts.created == [starts.requests[0].conversation_id]

    # Not yet known to be gone: starting. Gone without a record: unconfirmed.
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    await _age_heartbeat(harness['session_maker'], row.id)
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))
    assert _error_codes(harness) == [
        SlackErrorCode.THREAD_CONVERSATION_STARTING,
        SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED,
    ]

    # Its app record alone is not enough: still unconfirmed.
    harness['conversation_owner'].return_value = 'kc-owner'
    await manager.receive_message(_mention('1700000000.000400', PARENT_TS))
    harness['continue'].assert_not_awaited()
    assert _error_codes(harness)[-1] is SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED

    # Its Slack callback for this thread is saved too: the thread continues it.
    harness['slack_callbacks'].return_value = [_callback()]
    await manager.receive_message(_mention('1700000000.000500', PARENT_TS))
    harness['continue'].assert_awaited_once()
    assert len(starts.requests) == 1
    (mapped,) = await _rows(harness['session_maker'])
    assert (mapped.id, mapped.status) == (row.id, SLACK_CONVERSATION_ACTIVE)


async def test_cancelled_after_ready_keeps_the_mapping(harness):
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))
    ready = asyncio.Event()

    async def stall_after_ready(request):
        task = starts.task(request, Status.WORKING)
        yield task
        starts._requesting_conversation(task)
        yield task
        starts._ready(task, request)
        yield task
        # Processing queued messages.
        ready.set()
        await asyncio.Event().wait()

    starts.script = stall_after_ready
    first = asyncio.create_task(
        manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    )
    await _wait_until(ready)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    harness['continue'].assert_awaited_once()


async def test_stalled_holder_is_fenced_when_a_newer_start_takes_over(harness):
    """A start that stalls before its checkpoint loses the thread; when it
    resumes, it is refused permission and never asks for a conversation."""
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    stalled, resume = asyncio.Event(), asyncio.Event()

    async def stall_then_request(request):
        task = starts.task(request, Status.WORKING)
        yield task
        stalled.set()
        await resume.wait()
        starts._requesting_conversation(task)
        yield task
        starts._ready(task, request)  # pragma: no cover
        yield task  # pragma: no cover

    starts.script = stall_then_request
    old = asyncio.create_task(
        manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    )
    await _wait_until(stalled)
    (old_row,) = await _rows(harness['session_maker'])
    await _age_heartbeat(harness['session_maker'], old_row.id)

    # The reply's picker takes the stale claim over and starts.
    starts.script = starts.ready
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))
    (new_row,) = await _rows(harness['session_maker'])
    assert new_row.status == SLACK_CONVERSATION_ACTIVE
    assert new_row.conversation_id == starts.requests[1].conversation_id.hex

    # The old holder wakes at its checkpoint and is refused.
    resume.set()
    await old

    assert starts.created == [starts.requests[1].conversation_id]
    assert starts.allowed_when_created == [True]
    assert _error_codes(harness) == [SlackErrorCode.THREAD_START_SUPERSEDED]
    message = harness['errors'].call_args.args[1].get_user_message()
    assert 'nothing was started' in message
    assert old_row.conversation_id not in message
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (new_row.id, SLACK_CONVERSATION_ACTIVE)
    ]


async def test_live_holder_keeps_its_claim_with_heartbeats(harness):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    stalled, resume = asyncio.Event(), asyncio.Event()

    async def slow(request):
        task = starts.task(request, Status.WORKING)
        yield task
        stalled.set()
        await resume.wait()
        starts._requesting_conversation(task)
        yield task
        starts._ready(task, request)
        yield task

    starts.script = slow
    with patch('integrations.slack.slack_view.SLACK_CLAIM_HEARTBEAT_SECONDS', 0.01):
        first = asyncio.create_task(
            manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
        )
        await _wait_until(stalled)
        (row,) = await _rows(harness['session_maker'])
        await _age_heartbeat(harness['session_maker'], row.id)
        store = SlackConversationStore()
        for _ in range(200):
            if not (await store.lookup_thread(CHANNEL, PARENT_TS)).holder_stale:
                break
            await asyncio.sleep(0.01)

        await manager.receive_form_interaction(
            _picker_action(REPLY_TS, PARENT_TS, None)
        )
        assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]

        resume.set()
        await first

    assert len(starts.requests) == 1
    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_ACTIVE


@pytest.mark.parametrize('callback', [True, False], ids=['callback', 'record-only'])
async def test_error_after_request_maps_a_conversation_with_its_callback(
    harness, callback
):
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))
    starts.script = starts.error_after_request
    harness['conversation_owner'].return_value = 'kc-owner'
    if callback:
        harness['slack_callbacks'].return_value = [_callback()]

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    rows = await _rows(harness['session_maker'])
    feedback = harness['sent'].call_args.args[0]
    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    if callback:
        assert [r.status for r in rows] == [SLACK_CONVERSATION_ACTIVE]
        assert 'later step failed' in feedback
        harness['continue'].assert_awaited_once()
        assert _error_codes(harness) == []
    else:
        # No Slack callback was saved: nothing links the app record to the
        # thread, so it is freed; the mention opens a new picker.
        assert 'Mention me again in this thread to try again' in feedback
        harness['continue'].assert_not_awaited()
        assert _error_codes(harness) == []
        assert await _rows(harness['session_maker']) == []
    assert len(starts.requests) == 1


@pytest.mark.parametrize(
    'owner,threads,result',
    [
        ('kc-owner', [_callback()], 'mapped'),
        ('kc-owner', [], 'released'),
        (None, [], 'released'),
        ('kc-owner', [_callback(CHANNEL, REPLY_TS), _callback('C0OTHER')], 'kept'),
        ('kc-owner', [_callback(active=False)], 'kept'),
        ('kc-owner', [_callback(None, None)], 'kept'),
        ('kc-other', [_callback()], 'kept'),
        ('', [_callback()], 'kept'),
        (None, [_callback()], 'kept'),
    ],
    ids=[
        'owner',
        'no-callback',
        'no-callback-no-record',
        'other-thread',
        'inactive-callback',
        'malformed-callback',
        'other-user',
        'no-owner',
        'no-record',
    ],
)
async def test_errored_start_is_classified_from_its_stored_evidence(
    harness, owner, threads, result
):
    """The stored start task ended in ERROR after the request. Only the
    owner's conversation whose active Slack callback replies to this thread is
    routed to; only a conversation with no Slack callback at all frees the
    thread; any other Slack callback keeps it linked."""
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    harness['start_task'].return_value = _stored_task(row, Status.ERROR, requested=True)
    harness['conversation_owner'].return_value = owner
    harness['slack_callbacks'].return_value = threads

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    assert len(harness['starts'].requests) == 1
    after = await _rows(harness['session_maker'])
    if result == 'mapped':
        harness['continue'].assert_awaited_once()
        assert [(r.id, r.status) for r in after] == [
            (row.id, SLACK_CONVERSATION_ACTIVE)
        ]
        assert _error_codes(harness) == []
    elif result == 'released':
        # The mention opened a picker; answering it starts one conversation.
        assert after == []
        assert _error_codes(harness) == []
        await harness['manager'].receive_form_interaction(
            _picker_action(THIRD_TS, PARENT_TS, None)
        )
        assert len(harness['starts'].requests) == 2
        (new,) = await _rows(harness['session_maker'])
        assert new.conversation_id == harness['starts'].requests[1].conversation_id.hex
    else:
        harness['continue'].assert_not_awaited()
        assert [(r.id, r.status) for r in after] == [
            (row.id, SLACK_CONVERSATION_PENDING)
        ]
        assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED]


@pytest.mark.parametrize(
    'stored',
    [None, Status.STARTING_CONVERSATION, Status.READY],
    ids=['no-terminal-task', 'still-running', 'other-ready'],
)
async def test_no_terminal_error_never_frees_a_thread_without_callbacks(
    harness, stored
):
    """Without a stored ERROR for the row's own start, no callback proves
    nothing: a stale or vanished start keeps the thread."""
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    await _age_heartbeat(harness['session_maker'], row.id)
    if stored is not None:
        task = _stored_task(row, stored, requested=True)
        if stored is Status.READY:
            # READY for a different conversation is no proof either way.
            task.app_conversation_id = uuid4()
        harness['start_task'].return_value = task

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED]
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]


async def test_errored_task_of_another_start_never_frees_the_thread(harness):
    """A stored ERROR proves nothing unless it is the row's own start task."""
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    task = _stored_task(row, Status.ERROR, requested=True)
    task.id = uuid4()
    harness['start_task'].return_value = task

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    assert len(harness['starts'].requests) == 1
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]
    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]


async def test_record_saved_before_slack_callback_is_not_routed_to(harness):
    """The start service saves the app record before it registers the Slack
    callback. In between, a follow-up is never routed to the conversation,
    even once the holder looks gone; READY then maps the thread."""
    manager, starts = harness['manager'], harness['starts']
    await manager.receive_message(_mention(PARENT_TS, None))
    recorded, register = asyncio.Event(), asyncio.Event()

    async def record_then_callback(request):
        task = starts.task(request, Status.WORKING)
        yield task
        starts._requesting_conversation(task)
        yield task
        # Created; the app record is saved, the callbacks are not yet.
        harness['conversation_owner'].return_value = 'kc-owner'
        recorded.set()
        await register.wait()
        harness['slack_callbacks'].return_value = [_callback()]
        starts._ready(task, request)
        yield task

    starts.script = record_then_callback
    first = asyncio.create_task(
        manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))
    )
    await _wait_until(recorded)
    (row,) = await _rows(harness['session_maker'])

    await manager.receive_message(_mention(REPLY_TS, PARENT_TS))
    await _age_heartbeat(harness['session_maker'], row.id)
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    assert _error_codes(harness) == [
        SlackErrorCode.THREAD_CONVERSATION_STARTING,
        SlackErrorCode.THREAD_CONVERSATION_UNCONFIRMED,
    ]
    harness['continue'].assert_not_awaited()
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]

    register.set()
    await first

    (mapped,) = await _rows(harness['session_maker'])
    assert (mapped.id, mapped.status) == (row.id, SLACK_CONVERSATION_ACTIVE)
    await manager.receive_message(_mention('1700000000.000400', PARENT_TS))
    harness['continue'].assert_awaited_once()
    assert len(starts.requests) == 1
