"""All Hands Mode routes against a real PostgreSQL database.

Org members follow up on the conversation of an automation that runs as a
service account. The routes, the queue and the audit log are real. Faked: Redis
(fakeredis), the Super Admin's instance flag, the automation service (a mock
HTTP transport, so the real client code runs) and the conversation's sandbox
with its agent server (``Sandbox``), which records every message it is given
and who the server acted as.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import fakeredis.aioredis
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

import server.services.all_hands_service as all_hands_service
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR
from openhands.app_server.user_auth import get_user_id, reject_service_account
from openhands.sdk import ConversationExecutionStatus
from openhands.sdk.event import ConversationStateUpdateEvent
from server.routes.all_hands import all_hands_router
from storage.org import Org
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.user import User

SERVICE_KEY = 'all-hands-routes-service-key'
AUTOMATION_URL = 'https://automation.test'
MEMBER_ID = uuid.uuid4()
TEAMMATE_ID = uuid.uuid4()
AUTOMATION_ID = uuid.uuid4()
RUN_ID = uuid.uuid4()


class AutomationService:
    """The automation service's ``GET /v1/service/all-hands``."""

    def __init__(self, run_as_user_id: uuid.UUID) -> None:
        self.enabled = True
        self.run_as_user_id = run_as_user_id
        self.run_active = False
        self.status = 200

    def respond(self, request: httpx.Request) -> httpx.Response:
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(
            200,
            json={
                'enabled': self.enabled,
                'run_as_user_id': str(self.run_as_user_id) if self.enabled else None,
                'run_active': self.run_active,
            },
        )


class Sandbox:
    """The conversation's sandbox, and the agent server inside it.

    ``status``, ``agent`` and ``gone_on_resume`` are what a test sets;
    ``delivered`` is every message the agent was given, in order; ``acted_as``
    and ``resumed_as`` are the identities the server used for it.
    """

    def __init__(self, sandbox_id: str, owner_id: uuid.UUID) -> None:
        self.id = sandbox_id
        self.owner_id = owner_id
        self.status = SandboxStatus.RUNNING
        self.agent = ConversationExecutionStatus.FINISHED
        # The sandbox is removed after it was looked up and before it resumes.
        self.gone_on_resume = False
        self.delivered: list[str] = []
        self.acted_as: list[str] = []
        self.resumed_as: list[str] = []

    # The sandbox service.
    async def get_sandbox(self, sandbox_id: str):
        return SimpleNamespace(id=self.id, status=self.status)

    async def wait_for_sandbox_running(self, sandbox_id: str, **kwargs):
        return await self.get_sandbox(sandbox_id)

    async def resume(self, sandbox_id, user_context, sandbox_service, db_session):
        if self.gone_on_resume:
            raise HTTPException(404)
        self.resumed_as.append(user_context.user_auth.user_id)
        self.status = SandboxStatus.RUNNING
        return None

    # The conversation service.
    async def get_app_conversation(self, conversation_id: uuid.UUID):
        return SimpleNamespace(
            id=conversation_id,
            execution_status=self.agent,
            conversation_url=f'http://sandbox/api/conversations/{conversation_id.hex}',
            session_api_key='session-key',
        )

    async def send(self, conversation_id, request, **services) -> None:
        self.delivered.append(request.content[0].text)
        # The agent starts on the message.
        self.agent = ConversationExecutionStatus.RUNNING

    # The agent server's event search, read back after a send.
    def respond(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                'items': [
                    {
                        'id': f'event-{len(self.delivered)}',
                        'llm_message': {
                            'content': [{'type': 'text', 'text': self.delivered[-1]}]
                        },
                    }
                ]
            },
        )


def _providing(value):
    """A ``get_x(state)`` stand-in whose context manager yields ``value``."""

    @asynccontextmanager
    async def context(state):
        yield value

    return context


@pytest.fixture
def org(create_org) -> Org:
    """An org whose admin turned All Hands Mode on. It is off by default."""
    return create_org(enable_all_hands_mode=True)


@pytest.fixture(autouse=True)
def instance_flag(monkeypatch) -> AsyncMock:
    """The Super Admin's All Hands Mode (beta) flag: on, unless a test turns
    it off with ``instance_flag.return_value = False``."""
    flag = AsyncMock(return_value=True)
    monkeypatch.setattr(all_hands_service.feature_flag_service, 'resolve', flag)
    return flag


@pytest.fixture
def people(org, session_maker) -> SimpleNamespace:
    """The service account the automation runs as, and two members of the org."""
    service_account = User(
        id=uuid.uuid4(),
        current_org_id=org.id,
        account_type='service',
        display_name='nightly-triage',
    )
    member = User(id=MEMBER_ID, current_org_id=org.id, email='dev@example.com')
    teammate = User(id=TEAMMATE_ID, current_org_id=org.id, email='lead@example.com')
    with session_maker() as session:
        session.add_all([service_account, member, teammate])
        session.commit()
        return SimpleNamespace(service_account_id=service_account.id)


def _add_conversation(session_maker, org, owner_id: uuid.UUID) -> uuid.UUID:
    """A conversation an automation run started, owned by ``owner_id``."""
    conversation_id = uuid.uuid4()
    with session_maker() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id=str(conversation_id),
                conversation_version='V1',
                sandbox_id='sandbox-1',
                trigger='automation',
                tags={
                    'automationid': str(AUTOMATION_ID),
                    'automationrunid': str(RUN_ID),
                },
            )
        )
        session.add(
            StoredConversationMetadataSaas(
                conversation_id=str(conversation_id), user_id=owner_id, org_id=org.id
            )
        )
        session.commit()
    return conversation_id


@pytest.fixture
def conversation_id(session_maker, org, people) -> uuid.UUID:
    """The conversation of a service account automation run."""
    return _add_conversation(session_maker, org, people.service_account_id)


@pytest.fixture
def automation(people, monkeypatch) -> AutomationService:
    automation = AutomationService(people.service_account_id)
    monkeypatch.setenv('AUTOMATIONS_SERVICE_KEY', SERVICE_KEY)
    with (
        patch.object(all_hands_service, 'AUTOMATION_SERVICE_URL', AUTOMATION_URL),
        patch.object(
            all_hands_service,
            '_http_client',
            lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(automation.respond)
            ),
        ),
    ):
        yield automation


@pytest.fixture
def callbacks() -> dict:
    """The event callbacks the server registered, by id."""
    return {}


@pytest.fixture
def sandbox(people, callbacks) -> Sandbox:
    sandbox = Sandbox('sandbox-1', people.service_account_id)

    async def owner_auth(sandbox_info):
        return SimpleNamespace(user_id=str(sandbox.owner_id))

    def conversation_service(state):
        sandbox.acted_as.append(getattr(state, USER_CONTEXT_ATTR).user_auth.user_id)
        return _providing(sandbox)(state)

    async def save_event_callback(callback):
        callbacks[callback.id] = callback

    with patch.multiple(
        all_hands_service,
        get_sandbox_service=_providing(sandbox),
        get_app_conversation_service=conversation_service,
        get_httpx_client=_providing(
            httpx.AsyncClient(transport=httpx.MockTransport(sandbox.respond))
        ),
        get_db_session=_providing(None),
        get_user_context=lambda state: _providing(getattr(state, USER_CONTEXT_ATTR))(
            state
        ),
        get_user_auth_for_sandbox=owner_auth,
        resume_sandbox_for_user=sandbox.resume,
        send_message_to_conversation=sandbox.send,
        get_event_callback_service=_providing(
            SimpleNamespace(save_event_callback=save_event_callback)
        ),
        sandbox_url_for_app_server=lambda url: url,
    ):
        yield sandbox


@pytest.fixture(autouse=True)
def backing_stores(async_session_maker):
    redis = fakeredis.aioredis.FakeRedis()
    with (
        patch.object(all_hands_service, 'a_session_maker', async_session_maker),
        patch.object(all_hands_service, 'get_redis_client_async', lambda: redis),
        patch(
            'openhands.app_server.utils.redis_lock.get_redis_client_async',
            lambda: redis,
        ),
    ):
        yield


@pytest.fixture
def caller() -> SimpleNamespace:
    """Who is calling and their role in the org, changeable per test. A role of
    None: not a member."""
    return SimpleNamespace(user_id=MEMBER_ID, role='member')


@pytest.fixture
async def client(caller, automation, sandbox):
    async def get_role(user_id, org_id):
        return SimpleNamespace(name=caller.role) if caller.role else None

    app = FastAPI()
    app.include_router(all_hands_router)
    app.dependency_overrides[get_user_id] = lambda: str(caller.user_id)
    app.dependency_overrides[reject_service_account] = lambda: None
    with patch(
        'server.routes.all_hands.get_user_org_role', AsyncMock(side_effect=get_role)
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url='http://test'
        ) as client:
            yield client


def _url(conversation_id: uuid.UUID, action: str) -> str:
    return f'/api/all-hands/conversations/{conversation_id}/{action}'


async def _end_turn(sandbox: Sandbox, callbacks: dict, conversation_id: uuid.UUID):
    """The agent finishes its turn, and the sandbox reports it."""
    sandbox.agent = ConversationExecutionStatus.FINISHED
    finished = ConversationStateUpdateEvent(key='execution_status', value='finished')
    for callback in callbacks.values():
        await callback.processor(conversation_id, callback, finished)


# --- Who the routes are for ---


@pytest.mark.parametrize('case', ['runs-as-a-person', 'unknown', 'not-a-member'])
async def test_heartbeat_is_404_for_a_conversation_the_caller_cannot_follow_up_on(
    client, caller, session_maker, org, conversation_id, case
):
    if case == 'runs-as-a-person':
        conversation_id = _add_conversation(session_maker, org, MEMBER_ID)
    elif case == 'unknown':
        conversation_id = uuid.uuid4()
    else:
        caller.role = None

    response = await client.post(_url(conversation_id, 'heartbeat'))

    assert response.status_code == 404


@pytest.mark.parametrize('action', ['heartbeat', 'messages', 'audit'])
def test_every_route_rejects_service_accounts(action):
    route = next(
        route for route in all_hands_router.routes if route.path.endswith(f'/{action}')
    )

    assert reject_service_account in [d.call for d in route.dependant.dependencies]


# --- Presence and the state a viewer sees ---


async def test_heartbeat_lists_everyone_who_has_the_conversation_open(
    client, caller, conversation_id
):
    await client.post(_url(conversation_id, 'heartbeat'))
    caller.user_id = TEAMMATE_ID

    response = await client.post(_url(conversation_id, 'heartbeat'))

    assert response.status_code == 200
    assert sorted(v['email'] for v in response.json()['viewers']) == [
        'dev@example.com',
        'lead@example.com',
    ]


@pytest.mark.parametrize(
    ('case', 'blocked_reason'),
    [
        ('on', None),
        ('instance-flag-off', 'disabled'),
        ('org-switch-off', 'disabled'),
        ('automation-switch-off', 'disabled'),
        ('runs-as-someone-else', 'disabled'),
        ('automation-service-down', 'disabled'),
        ('run-still-going', 'run_active'),
        ('sandbox-gone', 'archived'),
    ],
)
async def test_heartbeat_says_whether_the_caller_can_send_and_why_not(
    client,
    session_maker,
    org,
    instance_flag,
    automation,
    sandbox,
    conversation_id,
    case,
    blocked_reason,
):
    if case == 'instance-flag-off':
        instance_flag.return_value = False
    elif case == 'org-switch-off':
        with session_maker() as session:
            session.execute(
                update(Org).where(Org.id == org.id).values(enable_all_hands_mode=False)
            )
            session.commit()
    elif case == 'automation-switch-off':
        automation.enabled = False
    elif case == 'runs-as-someone-else':
        automation.run_as_user_id = uuid.uuid4()
    elif case == 'automation-service-down':
        automation.status = 503
    elif case == 'run-still-going':
        automation.run_active = True
    elif case == 'sandbox-gone':
        sandbox.status = SandboxStatus.MISSING

    response = await client.post(_url(conversation_id, 'heartbeat'))

    assert response.status_code == 200
    state = response.json()
    assert state['blocked_reason'] == blocked_reason
    assert state['can_send'] is (blocked_reason is None)
    assert state['enabled'] is (blocked_reason != 'disabled')


# --- Sending a follow-up ---


async def test_message_runs_as_the_service_account_when_the_agent_is_free(
    client, sandbox, conversation_id
):
    response = await client.post(
        _url(conversation_id, 'messages'), json={'text': 'Open a PR for finding 2'}
    )

    assert response.status_code == 201
    assert sandbox.delivered == ['Open a PR for finding 2']
    # Never the sender: the conversation keeps its owner's profile and secrets.
    assert sandbox.acted_as == [str(sandbox.owner_id)]
    state = (await client.post(_url(conversation_id, 'heartbeat'))).json()
    assert [
        (m['email'], m['status'], m['event_id'], m['content'])
        for m in state['messages']
    ] == [('dev@example.com', 'started', 'event-1', None)]


@pytest.mark.parametrize(
    ('case', 'status_code'),
    [
        ('instance-flag-off', 403),
        ('automation-switch-off', 403),
        ('run-still-going', 409),
        ('sandbox-gone', 410),
        ('automation-service-down', 503),
    ],
)
async def test_message_is_refused_when_the_caller_cannot_send(
    client, instance_flag, automation, sandbox, conversation_id, case, status_code
):
    if case == 'instance-flag-off':
        instance_flag.return_value = False
    elif case == 'automation-switch-off':
        automation.enabled = False
    elif case == 'run-still-going':
        automation.run_active = True
    elif case == 'sandbox-gone':
        sandbox.status = SandboxStatus.MISSING
    else:
        automation.status = 503

    response = await client.post(_url(conversation_id, 'messages'), json={'text': 'Hi'})

    assert response.status_code == status_code
    assert sandbox.delivered == []
    automation.status = 200
    state = (await client.post(_url(conversation_id, 'heartbeat'))).json()
    assert state['messages'] == []


async def test_message_is_refused_while_the_queue_is_full(
    client, sandbox, conversation_id
):
    sandbox.agent = ConversationExecutionStatus.RUNNING
    for number in range(all_hands_service.MAX_QUEUED_MESSAGES):
        await client.post(
            _url(conversation_id, 'messages'), json={'text': f'follow-up {number}'}
        )

    response = await client.post(
        _url(conversation_id, 'messages'), json={'text': 'one too many'}
    )

    assert response.status_code == 429
    state = (await client.post(_url(conversation_id, 'heartbeat'))).json()
    assert len(state['messages']) == all_hands_service.MAX_QUEUED_MESSAGES


async def test_message_is_delivered_when_another_dispatch_step_is_just_ending(
    client, sandbox, conversation_id
):
    # Another step still holds the lock, having found nothing to deliver.
    lock = all_hands_service.get_redis_client_async().lock(
        f'all-hands:dispatch:{conversation_id.hex}', timeout=60
    )
    await lock.acquire()

    async def end_step():
        await asyncio.sleep(0.2)
        await lock.release()

    ending = asyncio.create_task(end_step())

    response = await client.post(_url(conversation_id, 'messages'), json={'text': 'Hi'})
    await ending

    assert response.status_code == 201
    assert sandbox.delivered == ['Hi']


async def test_message_waits_in_the_queue_while_the_agent_is_running(
    client, sandbox, conversation_id
):
    sandbox.agent = ConversationExecutionStatus.RUNNING

    response = await client.post(
        _url(conversation_id, 'messages'), json={'text': 'Also update the changelog'}
    )

    assert response.status_code == 201
    assert response.json()['status'] == 'queued'
    assert sandbox.delivered == []
    state = (await client.post(_url(conversation_id, 'heartbeat'))).json()
    assert [(m['status'], m['content']) for m in state['messages']] == [
        ('queued', 'Also update the changelog')
    ]


async def test_queued_messages_run_one_per_turn_in_the_order_they_were_sent(
    client, caller, sandbox, callbacks, conversation_id
):
    sandbox.agent = ConversationExecutionStatus.RUNNING
    await client.post(_url(conversation_id, 'messages'), json={'text': 'first'})
    caller.user_id = TEAMMATE_ID
    await client.post(_url(conversation_id, 'messages'), json={'text': 'second'})

    await _end_turn(sandbox, callbacks, conversation_id)
    after_one_turn = list(sandbox.delivered)
    await _end_turn(sandbox, callbacks, conversation_id)

    assert after_one_turn == ['first']
    assert sandbox.delivered == ['first', 'second']


async def test_queued_message_still_runs_after_the_mode_is_turned_off(
    client, automation, sandbox, callbacks, conversation_id
):
    sandbox.agent = ConversationExecutionStatus.RUNNING
    await client.post(_url(conversation_id, 'messages'), json={'text': 'queued'})
    automation.enabled = False

    await _end_turn(sandbox, callbacks, conversation_id)

    assert sandbox.delivered == ['queued']


async def test_paused_sandbox_is_resumed_as_its_owner_before_the_message_runs(
    client, sandbox, conversation_id
):
    sandbox.status = SandboxStatus.PAUSED

    response = await client.post(
        _url(conversation_id, 'messages'), json={'text': 'Pick this up again'}
    )
    await asyncio.gather(*all_hands_service._background)

    assert response.status_code == 201
    assert sandbox.resumed_as == [str(sandbox.owner_id)]
    assert sandbox.delivered == ['Pick this up again']


async def test_queued_message_fails_when_the_sandbox_is_gone(
    client, sandbox, conversation_id
):
    sandbox.agent = ConversationExecutionStatus.RUNNING
    await client.post(_url(conversation_id, 'messages'), json={'text': 'too late'})
    sandbox.status = SandboxStatus.MISSING

    state = (await client.post(_url(conversation_id, 'heartbeat'))).json()

    assert sandbox.delivered == []
    assert [m['status'] for m in state['messages']] == ['failed']


async def test_queued_message_fails_when_its_sandbox_is_gone_before_it_resumes(
    client, sandbox, conversation_id
):
    sandbox.status = SandboxStatus.PAUSED
    sandbox.gone_on_resume = True

    await client.post(_url(conversation_id, 'messages'), json={'text': 'too late'})

    state = (await client.post(_url(conversation_id, 'heartbeat'))).json()
    assert sandbox.delivered == []
    assert [m['status'] for m in state['messages']] == ['failed']


# --- The audit log ---


async def test_audit_log_records_who_opened_the_conversation_and_who_sent_what(
    client, caller, conversation_id
):
    # Two heartbeats of one visit, then a message.
    await client.post(_url(conversation_id, 'heartbeat'))
    await client.post(_url(conversation_id, 'heartbeat'))
    sent = await client.post(_url(conversation_id, 'messages'), json={'text': 'Hi'})
    caller.role = 'admin'

    response = await client.get(_url(conversation_id, 'audit'))

    assert response.status_code == 200
    message_id = sent.json()['id']
    assert [
        (e['type'], e['email'], e['message_id'], e['event_id'])
        for e in response.json()['items']
    ] == [
        ('opened', 'dev@example.com', None, None),
        ('message_sent', 'dev@example.com', message_id, None),
        ('message_started', 'dev@example.com', message_id, 'event-1'),
    ]


async def test_opening_is_recorded_while_the_mode_is_off(
    client, caller, automation, conversation_id
):
    automation.enabled = False
    await client.post(_url(conversation_id, 'heartbeat'))
    caller.role = 'admin'

    response = await client.get(_url(conversation_id, 'audit'))

    assert [e['type'] for e in response.json()['items']] == ['opened']


@pytest.mark.parametrize(
    ('role', 'can_view_audit'), [('member', False), ('admin', True)]
)
async def test_only_admins_can_read_the_audit_log(
    client, caller, conversation_id, role, can_view_audit
):
    caller.role = role

    state = await client.post(_url(conversation_id, 'heartbeat'))
    audit = await client.get(_url(conversation_id, 'audit'))

    assert state.json()['can_view_audit'] is can_view_audit
    assert audit.status_code == (200 if can_view_audit else 403)
