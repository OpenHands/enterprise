"""One Slack thread, one conversation.

Drives SlackManager end to end with the thread store on real PostgreSQL. Slack,
Redis and the conversation service are faked; every identifier is synthetic.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from integrations.models import Message, SourceType
from integrations.slack.slack_errors import SlackErrorCode
from integrations.slack.slack_manager import SlackManager
from integrations.slack.slack_types import SlackTrigger
from integrations.slack.slack_view import (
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

    def __init__(self) -> None:
        self.requests: list[AppConversationStartRequest] = []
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
            yield task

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
        created_by_user_id='kc-owner',
        request=AppConversationStartRequest(),
        status=status,
        agent_server_url=AGENT_SERVER_URL if requested or ready else None,
        app_conversation_id=UUID(row.conversation_id) if ready else None,
    )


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
    starts = FakeStarts()
    manager = SlackManager(token_manager=MagicMock())
    users = {uid: (_slack_user(uid), _user_auth()) for uid in KEYCLOAK_IDS}
    start_task = AsyncMock(return_value=None)
    with (
        patch('storage.slack_conversation_store.a_session_maker', async_session_maker),
        patch(
            'integrations.slack.slack_manager.get_redis_client_async',
            return_value=redis,
        ),
        patch('integrations.slack.slack_view.slack_team_store') as team_store,
        patch('integrations.slack.slack_view.get_app_conversation_service', starts),
        patch('integrations.slack.slack_view.get_start_task', start_task),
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
    # As revision 232 leaves a thread that already had two rows: no status.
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


async def test_error_after_the_conversation_was_requested_fails_closed(harness):
    manager, starts = harness['manager'], harness['starts']
    await _open_pickers_for_parent_and_reply(harness)
    starts.script = starts.error_after_request

    await manager.receive_form_interaction(_picker_action(PARENT_TS, None, None))

    (row,) = await _rows(harness['session_maker'])
    assert row.status == SLACK_CONVERSATION_PENDING
    feedback = harness['sent'].call_args.args[0]
    assert 'may have been created' in feedback
    assert 'start a new thread' in feedback
    assert row.conversation_id not in feedback

    # Its stored start task shows the same ERROR: still no second start.
    harness['start_task'].return_value = _stored_task(row, Status.ERROR, requested=True)
    starts.script = starts.ready
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))
    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))

    assert len(starts.requests) == 1
    assert _error_codes(harness) == [
        SlackErrorCode.THREAD_CONVERSATION_STARTING,
        SlackErrorCode.THREAD_CONVERSATION_STARTING,
    ]
    harness['continue'].assert_not_awaited()
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]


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
    'stored',
    [
        None,
        (Status.STARTING_CONVERSATION, {'requested': True}),
        (Status.ERROR, {'requested': True}),
    ],
    ids=['not-found', 'still-running', 'error-after-request'],
)
async def test_unknown_outcome_never_allows_another_start(harness, stored):
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    if stored is not None:
        status, flags = stored
        harness['start_task'].return_value = _stored_task(row, status, **flags)

    await manager.receive_message(_mention(THIRD_TS, PARENT_TS))
    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == [
        SlackErrorCode.THREAD_CONVERSATION_STARTING,
        SlackErrorCode.THREAD_CONVERSATION_STARTING,
    ]
    assert [(r.id, r.status) for r in await _rows(harness['session_maker'])] == [
        (row.id, SLACK_CONVERSATION_PENDING)
    ]


async def test_unreadable_start_task_never_allows_another_start(harness):
    manager = harness['manager']
    await _start_with_unknown_outcome(harness)
    harness['start_task'].side_effect = ConnectionError('synthetic')

    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    assert len(harness['starts'].requests) == 1
    assert _error_codes(harness) == [SlackErrorCode.THREAD_CONVERSATION_STARTING]


async def test_stored_error_before_the_request_frees_the_thread_for_a_retry(harness):
    manager = harness['manager']
    row = await _start_with_unknown_outcome(harness)
    harness['start_task'].return_value = _stored_task(row, Status.ERROR)

    await manager.receive_form_interaction(_picker_action(REPLY_TS, PARENT_TS, None))

    starts = harness['starts']
    assert len(starts.requests) == 2
    (new_row,) = await _rows(harness['session_maker'])
    assert new_row.status == SLACK_CONVERSATION_ACTIVE
    assert new_row.conversation_id == starts.requests[1].conversation_id.hex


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
