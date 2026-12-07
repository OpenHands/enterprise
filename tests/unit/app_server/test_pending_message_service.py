"""Tests for SQLPendingMessageService.

This module tests the SQL implementation of PendingMessageService,
covering message queuing, retrieval, counting, deletion, and
conversation_id updates against the test database.
"""

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import AsyncGenerator
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from google.api_core.exceptions import ServiceUnavailable
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.agent_server.models import TextContent
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.app_conversation.sql_app_conversation_start_task_service import (
    SQLAppConversationStartTaskService,
)
from openhands.app_server.event_callback import (
    trajectory_ingress_outbox,
    trajectory_router,
)
from openhands.app_server.pending_messages import pending_message_router
from openhands.app_server.pending_messages.pending_message_models import (
    PendingMessageDeliveryStatus,
    PendingMessageResponse,
)
from openhands.app_server.pending_messages.pending_message_service import (
    SQLPendingMessageService,
    StoredPendingMessage,
)
from openhands.app_server.sandbox.sandbox_models import AGENT_SERVER, SandboxStatus
from tests import postgres_testdb


@pytest.fixture
async def async_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    """Create an async session for testing."""
    async_session_maker = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )

    async with async_session_maker() as db_session:
        yield db_session


@pytest.fixture
def service(async_session) -> SQLPendingMessageService:
    """Create a SQLPendingMessageService instance for testing."""
    return SQLPendingMessageService(db_session=async_session)


@pytest.fixture
def ingress_outbox(async_session_maker, monkeypatch):
    async def get_sessions():
        return async_session_maker

    monkeypatch.setattr(trajectory_ingress_outbox, 'ingress_sessions', get_sessions)


@pytest.fixture
def sample_content() -> list[TextContent]:
    """Create sample message content for testing."""
    return [TextContent(text='Hello, this is a test message')]


class TestSQLPendingMessageService:
    """Test suite for SQLPendingMessageService."""

    @pytest.mark.asyncio
    async def test_add_message_creates_message_with_correct_data(
        self,
        service: SQLPendingMessageService,
        sample_content: list[TextContent],
    ):
        """Test that add_message creates a message with the expected fields."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'

        # Act
        response = await service.add_message(
            conversation_id=conversation_id,
            content=sample_content,
            role='user',
        )

        # Assert
        assert isinstance(response, PendingMessageResponse)
        assert response.queued is True
        assert response.id is not None

        # Verify the message was stored correctly
        messages = await service.get_pending_messages(conversation_id)
        assert len(messages) == 1
        assert messages[0].conversation_id == conversation_id
        assert len(messages[0].content) == 1
        assert isinstance(messages[0].content[0], TextContent)
        assert messages[0].content[0].text == sample_content[0].text
        assert messages[0].role == 'user'
        assert messages[0].created_at is not None

    @pytest.mark.asyncio
    async def test_add_message_returns_correct_queue_position(
        self,
        service: SQLPendingMessageService,
        sample_content: list[TextContent],
    ):
        """Test that queue position increments correctly for each message."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'

        # Act - Add three messages
        response1 = await service.add_message(conversation_id, sample_content)
        response2 = await service.add_message(conversation_id, sample_content)
        response3 = await service.add_message(conversation_id, sample_content)

        # Assert
        assert response1.position == 1
        assert response2.position == 2
        assert response3.position == 3

    @pytest.mark.asyncio
    async def test_get_pending_messages_returns_messages_ordered_by_created_at(
        self,
        service: SQLPendingMessageService,
    ):
        """Test that messages are returned in chronological order."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'
        contents = [
            [TextContent(text='First message')],
            [TextContent(text='Second message')],
            [TextContent(text='Third message')],
        ]

        for content in contents:
            await service.add_message(conversation_id, content)

        # Act
        messages = await service.get_pending_messages(conversation_id)

        # Assert
        assert len(messages) == 3
        assert messages[0].content[0].text == 'First message'
        assert messages[1].content[0].text == 'Second message'
        assert messages[2].content[0].text == 'Third message'

    @pytest.mark.asyncio
    async def test_get_pending_messages_returns_empty_list_when_none_exist(
        self,
        service: SQLPendingMessageService,
    ):
        """Test that an empty list is returned for a conversation with no messages."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'

        # Act
        messages = await service.get_pending_messages(conversation_id)

        # Assert
        assert messages == []

    @pytest.mark.asyncio
    async def test_count_pending_messages_returns_correct_count(
        self,
        service: SQLPendingMessageService,
        sample_content: list[TextContent],
    ):
        """Test that count_pending_messages returns the correct number."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'
        other_conversation_id = f'task-{uuid4().hex}'

        # Add 3 messages to first conversation
        for _ in range(3):
            await service.add_message(conversation_id, sample_content)

        # Add 2 messages to second conversation
        for _ in range(2):
            await service.add_message(other_conversation_id, sample_content)

        # Act
        count1 = await service.count_pending_messages(conversation_id)
        count2 = await service.count_pending_messages(other_conversation_id)
        count_empty = await service.count_pending_messages('nonexistent')

        # Assert
        assert count1 == 3
        assert count2 == 2
        assert count_empty == 0

    @pytest.mark.asyncio
    async def test_delete_messages_for_conversation_removes_all_messages(
        self,
        service: SQLPendingMessageService,
        sample_content: list[TextContent],
    ):
        """Test that delete_messages_for_conversation removes all messages and returns count."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'
        other_conversation_id = f'task-{uuid4().hex}'

        # Add messages to both conversations
        for _ in range(3):
            await service.add_message(conversation_id, sample_content)
        await service.add_message(other_conversation_id, sample_content)

        # Act
        deleted_count = await service.delete_messages_for_conversation(conversation_id)

        # Assert
        assert deleted_count == 3
        assert await service.count_pending_messages(conversation_id) == 0
        # Other conversation should be unaffected
        assert await service.count_pending_messages(other_conversation_id) == 1

    @pytest.mark.asyncio
    async def test_delete_messages_for_conversation_returns_zero_when_none_exist(
        self,
        service: SQLPendingMessageService,
    ):
        """Test that deleting from nonexistent conversation returns 0."""
        # Arrange
        conversation_id = f'task-{uuid4().hex}'

        # Act
        deleted_count = await service.delete_messages_for_conversation(conversation_id)

        # Assert
        assert deleted_count == 0

    @pytest.mark.asyncio
    async def test_update_conversation_id_updates_all_matching_messages(
        self,
        service: SQLPendingMessageService,
        sample_content: list[TextContent],
    ):
        """Test that update_conversation_id updates all messages with the old ID."""
        # Arrange
        old_conversation_id = f'task-{uuid4().hex}'
        new_conversation_id = str(uuid4())
        unrelated_conversation_id = f'task-{uuid4().hex}'

        # Add messages to old conversation
        for _ in range(3):
            await service.add_message(old_conversation_id, sample_content)

        # Add message to unrelated conversation
        await service.add_message(unrelated_conversation_id, sample_content)

        # Act
        updated_count = await service.update_conversation_id(
            old_conversation_id, new_conversation_id
        )

        # Assert
        assert updated_count == 3

        # Verify old conversation has no messages
        assert await service.count_pending_messages(old_conversation_id) == 0

        # Verify new conversation has all messages
        messages = await service.get_pending_messages(new_conversation_id)
        assert len(messages) == 3
        for msg in messages:
            assert msg.conversation_id == new_conversation_id

        # Verify unrelated conversation is unchanged
        assert await service.count_pending_messages(unrelated_conversation_id) == 1

    @pytest.mark.asyncio
    async def test_update_conversation_id_returns_zero_when_no_match(
        self,
        service: SQLPendingMessageService,
    ):
        """Test that updating nonexistent conversation_id returns 0."""
        # Arrange
        old_conversation_id = f'task-{uuid4().hex}'
        new_conversation_id = str(uuid4())

        # Act
        updated_count = await service.update_conversation_id(
            old_conversation_id, new_conversation_id
        )

        # Assert
        assert updated_count == 0

    @pytest.mark.asyncio
    async def test_messages_are_isolated_between_conversations(
        self,
        service: SQLPendingMessageService,
    ):
        """Test that operations on one conversation don't affect others."""
        # Arrange
        conv1 = f'task-{uuid4().hex}'
        conv2 = f'task-{uuid4().hex}'

        await service.add_message(conv1, [TextContent(text='Conv1 msg')])
        await service.add_message(conv2, [TextContent(text='Conv2 msg')])

        # Act
        messages1 = await service.get_pending_messages(conv1)
        messages2 = await service.get_pending_messages(conv2)

        # Assert
        assert len(messages1) == 1
        assert len(messages2) == 1
        assert messages1[0].content[0].text == 'Conv1 msg'
        assert messages2[0].content[0].text == 'Conv2 msg'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('failure', 'attempts', 'retained'),
    [
        ('none', 1, None),
        ('temporary_connect', 2, None),
        ('connect', 2, PendingMessageDeliveryStatus.RETRYABLE),
        ('http_500', 1, PendingMessageDeliveryStatus.UNCONFIRMED),
        ('read_timeout', 1, PendingMessageDeliveryStatus.UNCONFIRMED),
    ],
)
async def test_ordinary_queue_drains_later_messages_after_a_failed_send(
    service, monkeypatch, failure, attempts, retained
):
    monkeypatch.delenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', raising=False)
    conversation_id = uuid4()
    task_id = uuid4()
    queue_url = f'/conversations/task-{task_id.hex}/pending-messages'
    app = FastAPI()
    app.include_router(pending_message_router.router)
    app.dependency_overrides[
        pending_message_router.pending_message_service_dependency.dependency
    ] = lambda: service
    app.dependency_overrides[
        pending_message_router.start_task_service_dependency.dependency
    ] = lambda: None
    app.dependency_overrides[
        pending_message_router.conversation_info_service_dependency.dependency
    ] = lambda: None
    app.dependency_overrides[
        pending_message_router.user_context_dependency.dependency
    ] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://enterprise'
    ) as client:
        message_ids = []
        for position, text in enumerate(('first', 'middle', 'last'), start=1):
            response = await client.post(
                queue_url,
                headers={'Idempotency-Key': 'legacy client value'},
                json={'content': [{'type': 'text', 'text': text}]},
            )
            assert response.status_code == 201
            assert response.json()['position'] == position
            message_ids.append(response.json()['id'])

    posts = []
    saved = []
    recovered = False

    def agent(request):
        body = json.loads(request.content)
        text = body['content'][0]['text']
        assert body == {
            'role': 'user',
            'content': [{'type': 'text', 'text': text, 'cache_prompt': False}],
            'run': True,
        }
        assert request.url.path == f'/api/conversations/{conversation_id}/events'
        assert request.headers['X-Session-API-Key'] == 'key'
        assert trajectory_router.INGRESS_HEADER not in request.headers
        posts.append(text)
        if text == 'middle' and not recovered:
            if failure == 'connect' or (
                failure == 'temporary_connect' and posts.count('middle') == 1
            ):
                raise httpx.ConnectError('connection refused', request=request)
            if failure == 'read_timeout':
                saved.append(text)
                raise httpx.ReadTimeout('response lost', request=request)
            if failure == 'http_500':
                return httpx.Response(500)
        saved.append(text)
        return httpx.Response(200, json={'success': True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(agent)) as client:
        app_service = SimpleNamespace(
            pending_message_service=service, httpx_client=client
        )
        args = (app_service, task_id, conversation_id, 'http://sandbox', 'key')
        await LiveStatusAppConversationService._process_pending_messages(*args)
        assert posts == ['first', *(['middle'] * attempts), 'last']
        pending = await service.get_pending_messages(str(conversation_id))
        assert await service.count_pending_messages(f'task-{task_id.hex}') == 0
        if retained is None:
            assert pending == []
        else:
            assert [(row.id, row.delivery_status) for row in pending] == [
                (message_ids[1], retained)
            ]
            assert pending[0].content[0].text == 'middle'
        recovered = True
        await LiveStatusAppConversationService._process_pending_messages(*args)

    assert posts == ['first', *(['middle'] * attempts), 'last']
    if retained is not None:
        assert [
            row.id for row in await service.get_pending_messages(str(conversation_id))
        ] == [message_ids[1]]
    else:
        assert saved == ['first', 'middle', 'last']


@pytest.mark.asyncio
async def test_only_one_worker_can_claim_a_pending_message(service, async_engine):
    queue_id = str(uuid4())
    message = await service.add_message(queue_id, [TextContent(text='queued')])
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def claim():
        async with sessions() as session:
            worker = SQLPendingMessageService(db_session=session)
            return await worker.claim_message_delivery(queue_id, message.id)

    assert sorted(await asyncio.gather(claim(), claim())) == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize('enrollment', ['disabled', 'enabled', 'sdk_unavailable'])
async def test_concurrent_queue_admission_cannot_exceed_capacity(
    service, async_session_maker, monkeypatch, ingress_outbox, enrollment
):
    journal_module = 'openhands.sdk.observability.trajectory_journal'
    if enrollment == 'enabled':
        pytest.importorskip(journal_module, exc_type=ModuleNotFoundError)
    elif enrollment == 'sdk_unavailable':
        monkeypatch.setitem(sys.modules, journal_module, None)

    conversation_id = uuid4()
    queue_id = str(conversation_id)
    enrolled = enrollment != 'disabled'
    if enrolled:
        monkeypatch.setenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', queue_id)
    else:
        monkeypatch.delenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', raising=False)

    async def request_service():
        async with async_session_maker() as session:
            yield SQLPendingMessageService(db_session=session)

    async def get_conversation(lookup_id):
        assert lookup_id == conversation_id
        return SimpleNamespace(created_by_user_id='owner')

    async def get_user():
        return 'owner'

    app = FastAPI()
    app.include_router(pending_message_router.router)
    app.dependency_overrides[
        pending_message_router.pending_message_service_dependency.dependency
    ] = request_service
    app.dependency_overrides[
        pending_message_router.start_task_service_dependency.dependency
    ] = lambda: None
    app.dependency_overrides[
        pending_message_router.conversation_info_service_dependency.dependency
    ] = lambda: SimpleNamespace(get_app_conversation_info=get_conversation)
    app.dependency_overrides[
        pending_message_router.user_context_dependency.dependency
    ] = lambda: SimpleNamespace(get_user_id=get_user)

    url = f'/conversations/{queue_id}/pending-messages'
    references = [uuid4() for _ in range(17)]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://enterprise'
    ) as client:

        async def submit(reference):
            return await client.post(
                url,
                headers={'Idempotency-Key': str(reference)},
                json={'content': [{'type': 'text', 'text': str(reference)}]},
            )

        if enrollment == 'sdk_unavailable':
            reference = references[0]
            response = await submit(reference)
            assert response.status_code == 503
            assert response.headers['Retry-After'] == '2'
            assert (
                response.json()['detail']
                == 'Trajectory capture requires a compatible SDK'
            )
            assert await service.get_pending_messages(queue_id) == []
            assert (
                await trajectory_router.TrajectoryIngress(
                    conversation_id, 'owner', reference
                ).read('requested')
                is None
            )
            return

        initial = [await submit(reference) for reference in references[:9]]
        contenders = await asyncio.gather(
            *(submit(reference) for reference in references[9:])
        )
        assert sorted(response.status_code for response in contenders) == [
            201,
            *([429] * 7),
        ]
        if enrolled:
            winner = next(
                response for response in contenders if response.status_code == 201
            )
            assert (await submit(UUID(winner.json()['id']))).json() == winner.json()

    responses = initial + contenders
    accepted = [
        response.json() for response in responses if response.status_code == 201
    ]
    assert sorted(row['position'] for row in accepted) == list(range(1, 11))
    assert await service.count_pending_messages(queue_id) == 10
    assert {row.id for row in await service.get_pending_messages(queue_id)} == {
        row['id'] for row in accepted
    }
    if enrolled:
        for reference, response in zip(references, responses, strict=True):
            requested = await trajectory_router.TrajectoryIngress(
                conversation_id, 'owner', reference
            ).read('requested')
            assert (requested is not None) == (response.status_code == 201)


@pytest.mark.asyncio
async def test_pre_send_failure_remains_owner_retryable_when_queue_refills(
    service, async_session_maker, sample_content
):
    queue_id = str(uuid4())
    sending = await service.add_message(queue_id, sample_content)
    assert await service.claim_message_delivery(queue_id, sending.id)
    async with async_session_maker() as session:
        intake = SQLPendingMessageService(db_session=session)
        queued = [await intake.add_message(queue_id, sample_content) for _ in range(10)]
    await service.allow_message_retry(queue_id, sending.id)

    assert await service.count_pending_messages(queue_id) == 10
    assert not await service.claim_message_delivery(
        queue_id, queued[0].id, owner_retry=True
    )
    pending = await service.get_pending_messages(queue_id)
    assert pending[0].id == sending.id
    assert pending[0].delivery_status == PendingMessageDeliveryStatus.RETRYABLE
    assert not await service.claim_message_delivery(queue_id, sending.id)
    assert await service.claim_message_delivery(queue_id, sending.id, owner_retry=True)
    assert not await service.claim_message_delivery(
        queue_id, sending.id, owner_retry=True
    )


@pytest.mark.asyncio
async def test_owner_retry_migration_preserves_delivery_evidence(
    engine, test_database, service
):
    database = test_database.name
    server = test_database.server
    postgres_testdb.run_alembic(server, database, 'downgrade', '236')
    with engine.begin() as connection:
        connection.execute(
            text(
                'INSERT INTO pending_messages '
                '(id, conversation_id, role, content, created_at, delivery_status) '
                "VALUES ('retained', 'conversation', 'user', '[]', now(), 'unconfirmed'), "
                "('unsent', 'conversation', 'user', '[]', now(), 'retryable'), "
                "('waiting', 'conversation', 'user', '[]', now(), NULL)"
            )
        )

    postgres_testdb.run_alembic(server, database, 'upgrade', '237')
    with engine.begin() as connection:
        assert connection.execute(
            text(
                'SELECT delivery_status, owner_retry_only FROM pending_messages ORDER BY id'
            )
        ).all() == [('unconfirmed', False), ('retryable', False), (None, False)]

    assert await service.count_pending_messages('conversation') == 1
    assert [
        row.id
        for row in await service.get_pending_messages('conversation', active_only=True)
    ] == ['waiting']
    assert not await service.claim_message_delivery('conversation', 'unsent')
    assert await service.claim_message_delivery(
        'conversation', 'unsent', owner_retry=True
    )
    await service.allow_message_retry('conversation', 'unsent')
    with engine.begin() as connection:
        assert (
            connection.scalar(
                text(
                    "SELECT owner_retry_only FROM pending_messages WHERE id = 'unsent'"
                )
            )
            is True
        )

    postgres_testdb.run_alembic(server, database, 'downgrade', '236')
    with engine.begin() as connection:
        assert connection.execute(
            text('SELECT delivery_status FROM pending_messages ORDER BY id')
        ).scalars().all() == ['unconfirmed', 'retryable', None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('failure', 'retained'),
    [
        (httpx.ConnectError, PendingMessageDeliveryStatus.RETRYABLE),
        (httpx.ReadTimeout, PendingMessageDeliveryStatus.UNCONFIRMED),
    ],
)
async def test_owner_can_review_uncertain_messages_and_retry_unsent_messages(
    service, async_session_maker, monkeypatch, failure, retained
):
    monkeypatch.delenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', raising=False)
    conversation_id = uuid4()
    queue_id = str(conversation_id)
    failed_texts = [f'failed {index}' for index in range(10)]
    failed = [
        await service.add_message(queue_id, [TextContent(text=text)])
        for text in failed_texts
    ]
    unresolved = failed[0]

    user_id = 'another-user'
    app = FastAPI()
    app.include_router(pending_message_router.router)

    async def request_service():
        async with async_session_maker() as session:
            yield SQLPendingMessageService(db_session=session)

    app.dependency_overrides[
        pending_message_router.pending_message_service_dependency.dependency
    ] = request_service
    app.dependency_overrides[
        pending_message_router.start_task_service_dependency.dependency
    ] = lambda: None
    app.dependency_overrides[
        pending_message_router.conversation_info_service_dependency.dependency
    ] = lambda: SimpleNamespace(get_app_conversation_info=get_conversation)
    app.dependency_overrides[
        pending_message_router.user_context_dependency.dependency
    ] = lambda: SimpleNamespace(get_user_id=get_user)
    app.dependency_overrides[
        pending_message_router.sandbox_service_dependency.dependency
    ] = lambda: SimpleNamespace(get_sandbox=get_sandbox)

    async def get_conversation(lookup_id):
        assert lookup_id == conversation_id
        return SimpleNamespace(created_by_user_id='owner', sandbox_id='sandbox')

    async def get_user():
        return user_id

    async def get_sandbox(sandbox_id):
        assert sandbox_id == 'sandbox'
        return SimpleNamespace(
            status=SandboxStatus.RUNNING,
            exposed_urls=[SimpleNamespace(name=AGENT_SERVER, url='http://sandbox')],
            session_api_key='key',
        )

    posts = []
    agent_recovered = False
    retry_started = asyncio.Event()
    finish_retry = asyncio.Event()

    async def agent(request):
        assert request.url.path == f'/api/conversations/{conversation_id}/events'
        text = json.loads(request.content)['content'][0]['text']
        posts.append(text)
        if text in failed_texts and not agent_recovered:
            raise failure('send failed', request=request)
        if text == 'unsent':
            retry_started.set()
            await finish_retry.wait()
        return httpx.Response(200, json={'success': True})

    url = f'/conversations/{conversation_id}/pending-messages'
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(agent)) as sandbox_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://enterprise'
        ) as client,
    ):
        app.dependency_overrides[
            pending_message_router.httpx_client_dependency.dependency
        ] = lambda: sandbox_client
        worker = SimpleNamespace(
            pending_message_service=service, httpx_client=sandbox_client
        )
        drain = (worker, uuid4(), conversation_id, 'http://sandbox', 'key')
        await LiveStatusAppConversationService._process_pending_messages(*drain)
        initial_posts = [
            text
            for text in failed_texts
            for _ in range(2 if failure is httpx.ConnectError else 1)
        ]
        assert posts == initial_posts
        assert await service.count_pending_messages(queue_id) == 0

        retryable = await service.add_message(queue_id, [TextContent(text='unsent')])
        assert await service.claim_message_delivery(queue_id, retryable.id)
        await service.allow_message_retry(queue_id, retryable.id)
        assert (await client.get(url)).status_code == 404
        assert (await client.post(f'{url}/{retryable.id}/retry')).status_code == 404
        assert (await client.post(f'{url}/{unresolved.id}/resolve')).status_code == 404

        user_id = 'owner'
        response = await client.get(url)
        assert response.status_code == 200
        assert [(row['id'], row['delivery_status']) for row in response.json()] == [
            *((row.id, retained.value) for row in failed),
            (retryable.id, 'retryable'),
        ]
        if retained is PendingMessageDeliveryStatus.UNCONFIRMED:
            assert (
                await client.post(f'{url}/{unresolved.id}/retry')
            ).status_code == 409

        retry_url = f'{url}/{retryable.id}/retry'
        async with asyncio.TaskGroup() as tasks:
            retry = tasks.create_task(client.post(retry_url))
            try:
                await asyncio.wait_for(retry_started.wait(), timeout=5)
                results = await asyncio.gather(
                    *(client.post(retry_url) for _ in range(4))
                )
                assert {result.status_code for result in results} == {409}

                body = {'content': [{'type': 'text', 'text': 'healthy message'}]}
                for position in range(1, 11):
                    accepted = await client.post(url, json=body)
                    assert accepted.status_code == 201
                    assert accepted.json()['position'] == position
                assert (await client.post(url, json=body)).status_code == 429
                assert await service.count_pending_messages(queue_id) == 10
            finally:
                finish_retry.set()
        assert retry.result().status_code == 204

        agent_recovered = True
        await LiveStatusAppConversationService._process_pending_messages(*drain)
        assert [row['id'] for row in (await client.get(url)).json()] == [
            row.id for row in failed
        ]

        assert (await client.post(f'{url}/{unresolved.id}/resolve')).status_code == 204
        assert (await client.post(f'{url}/{unresolved.id}/resolve')).status_code == 204
        assert (await client.post(f'{url}/{unresolved.id}/retry')).status_code == 404
        assert not await service.claim_message_delivery(queue_id, unresolved.id)
        assert len((await client.get(url)).json()) == 9
        resolved = await service.db_session.get(StoredPendingMessage, unresolved.id)
        assert resolved.delivery_status == PendingMessageDeliveryStatus.RESOLVED
        assert resolved.content[0]['text'] == failed_texts[0]
    assert posts == [*initial_posts, 'unsent', *(['healthy message'] * 10)]


@pytest.mark.asyncio
async def test_queue_recovers_with_original_reference_and_keeps_later_rows(
    service, sample_content, monkeypatch, tmp_path, ingress_outbox
):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    conversation_id = uuid4()
    task_id = uuid4()
    queue_id = f'task-{task_id.hex}'
    first = await service.add_message(queue_id, sample_content)
    second = await service.add_message(queue_id, [TextContent(text='later')])
    store = archive.DirectoryStore(tmp_path)
    monkeypatch.setenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', str(conversation_id))
    monkeypatch.setattr(trajectory_router, '_configured_store', lambda prefix: store)
    posts = []
    available = False

    async def agent(request):
        if request.method == 'GET':
            return httpx.Response(
                200, json={'capabilities': ['trajectory_ingress_idempotency_v1']}
            )
        reference = request.headers[trajectory_router.INGRESS_HEADER]
        posts.append(reference)
        ingress = trajectory_router.TrajectoryIngress(
            conversation_id, 'owner', UUID(reference)
        )
        assert await ingress.read(
            'requested'
        ) == trajectory_router.ingress_message_evidence(
            json.loads(request.content), 'queued'
        )
        assert await ingress.read('dispatched') is not None
        assert await ingress.read('accepted') is None
        if not available:
            return httpx.Response(503)
        return httpx.Response(
            200, headers={trajectory_router.EVENT_ID_HEADER: reference}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(agent)) as client:
        app = SimpleNamespace(pending_message_service=service, httpx_client=client)
        arguments = (app, task_id, conversation_id, 'http://sandbox', 'key', 'owner')
        await LiveStatusAppConversationService._process_pending_messages(*arguments)
        recovered = await service.get_pending_messages(str(conversation_id))
        assert [row.id for row in recovered] == [first.id, second.id]
        assert set(posts) == {first.id.replace('-', '')}
        first_ingress = trajectory_router.TrajectoryIngress(
            conversation_id, 'owner', UUID(first.id)
        )
        assert await first_ingress.read('ambiguous') == {}
        assert await first_ingress.read('completed') is None
        available = True
        await LiveStatusAppConversationService._process_pending_messages(*arguments)
    assert posts[-2:] == [first.id.replace('-', ''), second.id.replace('-', '')]
    assert await service.get_pending_messages(str(conversation_id)) == []
    for row in (first, second):
        ingress = trajectory_router.TrajectoryIngress(
            conversation_id, 'owner', UUID(row.id)
        )
        accepted = await ingress.read('accepted')
        assert accepted is not None
        assert accepted['event_id'] == ingress.reference.hex
        assert await ingress.read('completed') == {}
        assert await ingress.read_archive('accepted') is None
    phases = []

    async def publish(entry):
        phases.append((entry.reference, entry.phase))
        await trajectory_router.publish_ingress(entry)

    while await trajectory_ingress_outbox.publish_next_ingress(publish):
        pass
    assert phases == [
        (UUID(first.id), phase)
        for phase in ('requested', 'dispatched', 'ambiguous', 'accepted', 'completed')
    ] + [
        (UUID(second.id), phase)
        for phase in ('requested', 'dispatched', 'accepted', 'completed')
    ]
    for row in (first, second):
        ingress = trajectory_router.TrajectoryIngress(
            conversation_id, 'owner', UUID(row.id)
        )
        accepted = await ingress.read_archive('accepted')
        assert accepted is not None
        assert accepted['conversation_id'] == str(conversation_id)
        assert accepted['event_id'] == ingress.reference.hex
        assert await ingress.read_archive('completed') is not None


@pytest.mark.asyncio
async def test_enrolled_queue_inventory_survives_archive_outage_before_dispatch(
    service, async_session, monkeypatch, tmp_path, ingress_outbox
):
    from unittest.mock import AsyncMock

    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    target = uuid4()
    owner = str(uuid4())
    tasks = SQLAppConversationStartTaskService(async_session, user_id=owner)
    task = await tasks.save_app_conversation_start_task(
        AppConversationStartTask(
            created_by_user_id=owner,
            request=AppConversationStartRequest(conversation_id=target),
        )
    )
    ordinary = await tasks.save_app_conversation_start_task(
        AppConversationStartTask(
            created_by_user_id=owner, request=AppConversationStartRequest()
        )
    )
    store = archive.DirectoryStore(tmp_path)
    monkeypatch.setenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', str(target))

    def unavailable(_prefix):
        raise ServiceUnavailable('simulated outage')

    monkeypatch.setattr(trajectory_router, '_configured_store', unavailable)
    app = FastAPI()
    app.include_router(pending_message_router.router)
    app.dependency_overrides[
        pending_message_router.pending_message_service_dependency.dependency
    ] = lambda: service
    app.dependency_overrides[
        pending_message_router.start_task_service_dependency.dependency
    ] = lambda: tasks
    app.dependency_overrides[
        pending_message_router.conversation_info_service_dependency.dependency
    ] = lambda: SimpleNamespace(get_app_conversation_info=AsyncMock(return_value=None))
    app.dependency_overrides[
        pending_message_router.user_context_dependency.dependency
    ] = lambda: SimpleNamespace(get_user_id=AsyncMock(return_value=owner))
    aliases = [f'task-{task.id.hex}', str(target)]
    references = [uuid4(), uuid4()]
    content = {'content': [{'type': 'text', 'text': 'queued before startup'}]}
    expected = trajectory_router.ingress_message_evidence(
        {
            'role': 'user',
            'content': [
                TextContent(text='queued before startup').model_dump(mode='json')
            ],
            'run': True,
        },
        'queued',
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        for alias, reference in zip(aliases, references, strict=True):
            address = f'/conversations/{alias}/pending-messages'
            headers = {'Idempotency-Key': str(reference)}
            response = await client.post(address, headers=headers, json=content)
            assert response.status_code == 201
            assert response.json()['queued']
            assert response.json()['id'] == str(reference)
            receipt = await trajectory_router.TrajectoryIngress(
                target, owner, reference
            ).read('requested')
            assert receipt == expected
            assert store.head(f'{reference.hex}/requested.json') is None
            assert (
                await client.post(address, headers=headers, json=content)
            ).json() == response.json()
        ordinary_response = await client.post(
            f'/conversations/task-{ordinary.id.hex}/pending-messages', json=content
        )
        assert ordinary_response.status_code == 201
        assert ordinary_response.json()['queued']
    now = datetime.now(UTC)
    assert await trajectory_ingress_outbox.publish_next_ingress(
        trajectory_router.publish_ingress, now=now
    )
    assert not list(tmp_path.glob('*/requested.json'))
    monkeypatch.setattr(trajectory_router, '_configured_store', lambda prefix: store)
    for _ in references:
        assert await trajectory_ingress_outbox.publish_next_ingress(
            trajectory_router.publish_ingress, now=now + timedelta(seconds=2)
        )
    assert len(list(tmp_path.glob('*/requested.json'))) == 2
    for reference in references:
        ingress = trajectory_router.TrajectoryIngress(target, owner, reference)
        assert await ingress.read_archive('requested') == {
            **expected,
            'conversation_id': str(target),
            'ingress_ref': reference.hex,
            'phase': 'requested',
        }
        assert await ingress.read_archive('dispatched') is None
    pending = await service.get_pending_messages(str(target))
    assert {row.id for row in pending} == {str(reference) for reference in references}
