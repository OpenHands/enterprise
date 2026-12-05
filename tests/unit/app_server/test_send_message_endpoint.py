"""Unit tests for the send_message_to_conversation endpoint.

This module tests the send-message endpoint, focusing on:
- Sandbox status handling (RUNNING, PAUSED, MISSING, ERROR)
- Requiring sandbox to be in RUNNING state
- Agent server communication
- Error handling
"""

from json import loads
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, status

from openhands.agent_server.models import TextContent
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversation,
    AppSendMessageRequest,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    app_conversation_service_dependency,
    httpx_client_dependency,
    router,
    sandbox_service_dependency,
    send_message_to_conversation,
    user_context_dependency,
)
from openhands.app_server.event_callback import (
    trajectory_ingress_outbox,
    trajectory_router,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    ExposedUrl,
    SandboxInfo,
    SandboxStatus,
)
from openhands.app_server.user_auth.user_auth import AuthType


def _make_mock_conversation(conversation_id=None, user_id='test-user', sandbox_id=None):
    """Create a mock AppConversation for testing."""
    if conversation_id is None:
        conversation_id = uuid4()
    if sandbox_id is None:
        sandbox_id = str(uuid4())
    return AppConversation(
        id=conversation_id,
        created_by_user_id=user_id,
        sandbox_id=sandbox_id,
        sandbox_status=SandboxStatus.RUNNING,
    )


def _make_mock_sandbox(
    sandbox_id=None,
    sandbox_status=SandboxStatus.RUNNING,
    session_api_key='test-api-key',
    agent_server_url='http://localhost:3000',
):
    """Create a mock SandboxInfo for testing."""
    if sandbox_id is None:
        sandbox_id = str(uuid4())
    return SandboxInfo(
        id=sandbox_id,
        sandbox_spec_id='spec-1',
        created_by_user_id='test-user',
        status=sandbox_status,
        session_api_key=session_api_key,
        exposed_urls=[ExposedUrl(name=AGENT_SERVER, url=agent_server_url, port=3000)],
    )


def _make_mock_request(text='Hello, agent!', run=True):
    """Create a mock AppSendMessageRequest for testing."""
    return AppSendMessageRequest(
        content=[TextContent(text=text)],
        run=run,
    )


def _make_mock_conversation_service(conversation=None):
    """Create a mock AppConversationService for testing."""
    service = MagicMock()
    service.get_app_conversation = AsyncMock(return_value=conversation)
    return service


def _make_mock_sandbox_service(sandbox=None):
    """Create a mock SandboxService for testing."""
    service = MagicMock()
    service.get_sandbox = AsyncMock(return_value=sandbox)
    return service


def _make_mock_httpx_client(status_code=200, raise_error=None):
    """Create a mock httpx.AsyncClient for testing."""
    client = MagicMock()
    response = MagicMock()
    response.status_code = status_code
    response.text = 'OK'

    if raise_error:
        client.post = AsyncMock(side_effect=raise_error)
    else:
        client.post = AsyncMock(return_value=response)

    return client


@pytest.mark.asyncio
@pytest.mark.usefixtures('app_db_session')
async def test_enrolled_input_receipts_are_written_before_and_after_forwarding(
    monkeypatch, tmp_path
):
    archive = pytest.importorskip(
        'openhands.agent_server.persistence.trajectory_archive'
    )
    conversation = _make_mock_conversation()
    request = _make_mock_request(run=False)
    store = archive.DirectoryStore(tmp_path)
    monkeypatch.setenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', str(conversation.id))
    monkeypatch.setattr(trajectory_router, '_configured_store', lambda prefix: store)
    user_context = MagicMock()
    user_context.user_auth.get_auth_type.return_value = AuthType.BEARER
    client = AsyncMock()
    client.get.return_value = httpx.Response(
        200,
        json={'capabilities': ['trajectory_ingress_idempotency_v1']},
        request=httpx.Request('GET', 'http://localhost/server_info'),
    )

    async def forward(url, *, json, headers, timeout):
        assert timeout == 30.0
        ref = headers['X-OpenHands-Trajectory-Ingress']
        ingress = trajectory_router.TrajectoryIngress(
            conversation.id, conversation.created_by_user_id, UUID(ref)
        )
        assert await ingress.read('requested') is not None
        assert await ingress.read('dispatched') is not None
        assert await ingress.read('accepted') is None
        assert await ingress.read_archive('requested') is None
        return httpx.Response(
            200,
            request=httpx.Request('POST', url),
            headers={trajectory_router.EVENT_ID_HEADER: ref},
        )

    client.post.side_effect = forward
    result = await send_message_to_conversation(
        conversation_id=conversation.id,
        request=request,
        user_context=user_context,
        app_conversation_service=_make_mock_conversation_service(conversation),
        sandbox_service=_make_mock_sandbox_service(_make_mock_sandbox()),
        httpx_client=client,
    )
    assert result.success
    call = client.post.call_args.kwargs
    ref = call['headers']['X-OpenHands-Trajectory-Ingress']
    ingress = trajectory_router.TrajectoryIngress(
        conversation.id, conversation.created_by_user_id, UUID(ref)
    )
    receipt = await ingress.read('accepted')
    assert receipt is not None
    assert receipt['author'] == 'unknown'
    assert receipt['channel'] == 'api'
    assert receipt['input_sha256'] == trajectory_router.input_checksum(call['json'])
    assert await ingress.read_archive('accepted') is None
    for phase in ('requested', 'dispatched', 'accepted'):
        assert await trajectory_ingress_outbox.publish_next_ingress(
            trajectory_router.publish_ingress
        )
        assert await ingress.read_archive(phase) is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures('app_db_session')
@pytest.mark.parametrize(
    'first_response',
    [
        'pre_append_503',
        'lost_reply',
        'legacy',
        'capture_disabled',
        'unresolved',
        'other_409',
    ],
)
async def test_proxy_retry_requires_idempotent_sdk(monkeypatch, first_response):
    pytest.importorskip('openhands.sdk.observability.trajectory_journal')
    conversation = _make_mock_conversation()
    reference = uuid4()
    ingress = trajectory_router.TrajectoryIngress(
        conversation.id, conversation.created_by_user_id, reference
    )
    monkeypatch.setenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', str(conversation.id))
    messages = {}
    forwarded = []

    async def agent(request):
        if request.method == 'GET':
            assert request.url.path == '/server_info'
            capabilities = (
                ['trajectory_ingress_idempotency_v1']
                if first_response != 'legacy'
                else []
            )
            return httpx.Response(200, json={'capabilities': capabilities})
        payload = loads(request.content)
        forwarded.append(payload)
        assert request.headers[trajectory_router.INGRESS_HEADER] == reference.hex
        if first_response == 'capture_disabled':
            return httpx.Response(412)
        if len(forwarded) == 1 and first_response == 'pre_append_503':
            return httpx.Response(503)
        messages.setdefault(reference, payload)
        if len(forwarded) == 1 and first_response in ('unresolved', 'other_409'):
            return httpx.Response(
                409, json={'trajectory_run_unresolved': first_response == 'unresolved'}
            )
        if len(forwarded) == 1 and first_response != 'pre_append_503':
            raise httpx.ReadError('reply lost', request=request)
        return httpx.Response(
            200, headers={trajectory_router.EVENT_ID_HEADER: reference.hex}
        )

    app = FastAPI()
    app.include_router(router)
    context = MagicMock()
    context.user_auth.get_auth_type.return_value = AuthType.COOKIE
    app.dependency_overrides[user_context_dependency.dependency] = lambda: context
    app.dependency_overrides[app_conversation_service_dependency.dependency] = lambda: (
        _make_mock_conversation_service(conversation)
    )
    app.dependency_overrides[sandbox_service_dependency.dependency] = lambda: (
        _make_mock_sandbox_service(_make_mock_sandbox())
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(agent)) as upstream:
        app.dependency_overrides[httpx_client_dependency.dependency] = lambda: upstream
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            path = f'/app-conversations/{conversation.id}/send-message'
            body = _make_mock_request().model_dump(mode='json')
            headers = {'Idempotency-Key': str(reference)}
            first = await client.post(path, headers=headers, json=body)
            if first_response == 'legacy':
                assert first.status_code == 412
                assert forwarded == []
                assert await ingress.read('dispatched') is None
                return
            if first_response == 'capture_disabled':
                assert first.status_code == 412
                assert messages == {}
                assert await ingress.read('cancelled') is not None
                assert await ingress.read('accepted') is None
                return
            if first_response == 'unresolved':
                assert first.status_code == 409
                assert first.headers['Idempotency-Key'] == str(reference)
                assert (
                    f'POST /api/conversations/{conversation.id}/run'
                    in first.json()['detail']
                )
            else:
                assert first.status_code == 502
            assert await ingress.read('ambiguous') is not None
            assert await ingress.read('accepted') is None
            retry = await client.post(path, headers=headers, json=body)
            assert retry.status_code == 200
            assert retry.json()['success']
            assert forwarded == [body, body]
            assert len(messages) == 1
            assert await ingress.read('completed') is not None
            assert (
                await client.post(path, headers=headers, json=body)
            ).status_code == 200
            assert len(forwarded) == 2
            conflict = await client.post(
                path,
                headers=headers,
                json=_make_mock_request('changed').model_dump(mode='json'),
            )
            assert conflict.status_code == 409
            assert len(forwarded) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('enrolled', [False, True])
async def test_arbitrary_idempotency_header_is_only_validated_for_enrolled_conversations(
    monkeypatch, enrolled
):
    conversation = _make_mock_conversation()
    monkeypatch.setenv(
        'OPENHANDS_TRAJECTORY_CLOUD_IDS', str(conversation.id) if enrolled else ''
    )
    upstream = _make_mock_httpx_client()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[user_context_dependency.dependency] = lambda: MagicMock()
    app.dependency_overrides[app_conversation_service_dependency.dependency] = lambda: (
        _make_mock_conversation_service(conversation)
    )
    app.dependency_overrides[sandbox_service_dependency.dependency] = lambda: (
        _make_mock_sandbox_service(_make_mock_sandbox())
    )
    app.dependency_overrides[httpx_client_dependency.dependency] = lambda: upstream

    body = _make_mock_request().model_dump(mode='json')
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://enterprise'
    ) as client:
        response = await client.post(
            f'/app-conversations/{conversation.id}/send-message',
            json=body,
            headers={'Idempotency-Key': 'client-request-123'},
        )

    if enrolled:
        assert response.status_code == 422
        assert response.json()['detail'] == 'Invalid Idempotency-Key'
        upstream.post.assert_not_awaited()
    else:
        assert response.status_code == 200
        assert response.json()['success']
        assert upstream.post.call_args.kwargs['json'] == body
        assert 'Idempotency-Key' not in upstream.post.call_args.kwargs['headers']


@pytest.mark.asyncio
class TestSendMessageToConversation:
    """Test suite for send_message_to_conversation endpoint."""

    async def test_sends_message_to_running_conversation(self):
        """Test sending a message to a running conversation.

        Arrange: Create running conversation and sandbox
        Act: Call send_message_to_conversation
        Assert: Message is sent to agent server and success response returned
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(sandbox_id=sandbox_id)
        request = _make_mock_request()

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)
        mock_httpx_client = _make_mock_httpx_client()

        # Act
        result = await send_message_to_conversation(
            conversation_id=conversation_id,
            request=request,
            app_conversation_service=mock_conversation_service,
            sandbox_service=mock_sandbox_service,
            httpx_client=mock_httpx_client,
        )

        # Assert
        assert result.success is True
        assert result.sandbox_status == SandboxStatus.RUNNING
        assert result.message is None
        mock_httpx_client.post.assert_called_once()
        call_kwargs = mock_httpx_client.post.call_args
        assert f'/api/conversations/{conversation_id}/events' in call_kwargs[0][0]

    async def test_returns_404_for_nonexistent_conversation(self):
        """Test that 404 is returned when conversation doesn't exist.

        Arrange: Mock service to return None for conversation
        Act: Call send_message_to_conversation
        Assert: HTTPException with 404 is raised
        """
        # Arrange
        conversation_id = uuid4()
        mock_conversation_service = _make_mock_conversation_service(conversation=None)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=MagicMock(),
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        assert 'not found' in exc_info.value.detail.lower()

    async def test_returns_404_for_nonexistent_sandbox(self):
        """Test that 404 is returned when sandbox doesn't exist.

        Arrange: Create conversation but mock sandbox service to return None
        Act: Call send_message_to_conversation
        Assert: HTTPException with 404 is raised
        """
        # Arrange
        conversation_id = uuid4()
        conversation = _make_mock_conversation(conversation_id=conversation_id)
        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox=None)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        assert 'sandbox not found' in exc_info.value.detail.lower()

    async def test_returns_410_for_archived_conversation(self):
        """Test that 410 is returned when sandbox is MISSING (archived).

        Arrange: Create conversation with MISSING sandbox
        Act: Call send_message_to_conversation
        Assert: HTTPException with 410 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(
            sandbox_id=sandbox_id, sandbox_status=SandboxStatus.MISSING
        )

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_410_GONE
        assert 'archived' in exc_info.value.detail.lower()

    async def test_returns_503_for_sandbox_in_error_state(self):
        """Test that 503 is returned when sandbox is in ERROR state.

        Arrange: Create conversation with ERROR sandbox
        Act: Call send_message_to_conversation
        Assert: HTTPException with 503 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(
            sandbox_id=sandbox_id, sandbox_status=SandboxStatus.ERROR
        )

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert 'error state' in exc_info.value.detail.lower()

    async def test_returns_409_for_paused_sandbox(self):
        """Test that 409 is returned when sandbox is PAUSED.

        The endpoint does not auto-resume sandboxes. Callers must resume
        the sandbox first via POST /api/v1/sandboxes/{id}/resume.

        Arrange: Create conversation with PAUSED sandbox
        Act: Call send_message_to_conversation
        Assert: HTTPException with 409 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(
            sandbox_id=sandbox_id, sandbox_status=SandboxStatus.PAUSED
        )

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'paused' in exc_info.value.detail.lower()
        assert '/resume' in exc_info.value.detail.lower()

    async def test_returns_409_for_starting_sandbox(self):
        """Test that 409 is returned when sandbox is STARTING.

        Callers must wait for sandbox to reach RUNNING state before sending messages.

        Arrange: Create conversation with STARTING sandbox
        Act: Call send_message_to_conversation
        Assert: HTTPException with 409 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(
            sandbox_id=sandbox_id, sandbox_status=SandboxStatus.STARTING
        )

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'starting' in exc_info.value.detail.lower()

    async def test_returns_502_on_agent_server_http_error(self):
        """Test that 502 is returned when agent server returns HTTP error.

        Arrange: Create running conversation but mock agent server to return 500
        Act: Call send_message_to_conversation
        Assert: HTTPException with 502 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(sandbox_id=sandbox_id)

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        # Create a mock response that will raise HTTPStatusError
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = 'Internal Server Error'
        error = httpx.HTTPStatusError(
            'Server error', request=MagicMock(), response=mock_response
        )
        mock_httpx_client = _make_mock_httpx_client(raise_error=error)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=mock_httpx_client,
            )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert 'agent server error' in exc_info.value.detail.lower()

    async def test_returns_502_on_connection_error(self):
        """Test that 502 is returned when can't connect to agent server.

        Arrange: Create running conversation but mock connection failure
        Act: Call send_message_to_conversation
        Assert: HTTPException with 502 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(sandbox_id=sandbox_id)

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        error = httpx.ConnectError('Connection refused')
        mock_httpx_client = _make_mock_httpx_client(raise_error=error)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=mock_httpx_client,
            )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert 'failed to reach agent server' in exc_info.value.detail.lower()

    async def test_sends_correct_headers_and_payload(self):
        """Test that correct headers and payload are sent to agent server.

        Arrange: Create running conversation
        Act: Call send_message_to_conversation with specific content
        Assert: Correct headers and payload are sent
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        session_api_key = 'my-session-key'
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = _make_mock_sandbox(
            sandbox_id=sandbox_id, session_api_key=session_api_key
        )
        request = AppSendMessageRequest(
            content=[TextContent(text='Test message')],
            run=False,
        )

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)
        mock_httpx_client = _make_mock_httpx_client()

        # Act
        await send_message_to_conversation(
            conversation_id=conversation_id,
            request=request,
            app_conversation_service=mock_conversation_service,
            sandbox_service=mock_sandbox_service,
            httpx_client=mock_httpx_client,
        )

        # Assert
        call_kwargs = mock_httpx_client.post.call_args
        assert call_kwargs.kwargs['headers'] == {'X-Session-API-Key': session_api_key}
        json_payload = call_kwargs.kwargs['json']
        assert json_payload['role'] == 'user'
        assert json_payload['run'] is False
        assert len(json_payload['content']) == 1
        assert json_payload['content'][0]['text'] == 'Test message'

    async def test_returns_503_when_no_agent_server_url(self):
        """Test that 503 is returned when sandbox has no agent server URL.

        Arrange: Create sandbox without exposed URLs
        Act: Call send_message_to_conversation
        Assert: HTTPException with 503 is raised
        """
        # Arrange
        conversation_id = uuid4()
        sandbox_id = str(uuid4())
        conversation = _make_mock_conversation(
            conversation_id=conversation_id, sandbox_id=sandbox_id
        )
        sandbox = SandboxInfo(
            id=sandbox_id,
            sandbox_spec_id='spec-1',
            created_by_user_id='test-user',
            status=SandboxStatus.RUNNING,
            session_api_key='test-key',
            exposed_urls=[],  # No exposed URLs
        )

        mock_conversation_service = _make_mock_conversation_service(conversation)
        mock_sandbox_service = _make_mock_sandbox_service(sandbox)

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await send_message_to_conversation(
                conversation_id=conversation_id,
                request=_make_mock_request(),
                app_conversation_service=mock_conversation_service,
                sandbox_service=mock_sandbox_service,
                httpx_client=MagicMock(),
            )

        assert exc_info.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert 'agent server url' in exc_info.value.detail.lower()


class TestAppSendMessageRequestValidation:
    """Test suite for AppSendMessageRequest model validation."""

    def test_content_must_not_be_empty(self):
        """Test that content field rejects empty lists.

        Arrange: Attempt to create request with empty content
        Act: Create AppSendMessageRequest with content=[]
        Assert: Validation error is raised
        """
        import pytest
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            AppSendMessageRequest(content=[])

        # Check that the validation error is about min_length
        errors = exc_info.value.errors()
        assert len(errors) == 1
        assert errors[0]['loc'] == ('content',)
        assert 'at least 1' in errors[0]['msg'].lower()

    def test_content_accepts_single_item(self):
        """Test that content field accepts a list with one item.

        Arrange: Create request with single content item
        Act: Instantiate AppSendMessageRequest
        Assert: Request is created successfully
        """
        request = AppSendMessageRequest(content=[TextContent(text='Hello')])
        assert len(request.content) == 1
        assert request.content[0].text == 'Hello'

    def test_content_accepts_multiple_items(self):
        """Test that content field accepts a list with multiple items.

        Arrange: Create request with multiple content items
        Act: Instantiate AppSendMessageRequest
        Assert: Request is created successfully
        """
        request = AppSendMessageRequest(
            content=[
                TextContent(text='Hello'),
                TextContent(text='World'),
            ]
        )
        assert len(request.content) == 2
