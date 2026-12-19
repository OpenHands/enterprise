"""Unit tests for the conversation reaction endpoint.

The route is a thin proxy to the agent server's reactions route, so these
tests check the forwarded request and the status mapping.
"""

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, status

from openhands.agent_server.models import ReactionRequest
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversation,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    react_to_conversation_message,
)
from openhands.app_server.sandbox.sandbox_models import (
    AGENT_SERVER,
    ExposedUrl,
    SandboxInfo,
    SandboxStatus,
)

REACTION_EVENT = {'kind': 'ReactionEvent', 'emoji': 'tada', 'removed': False}


def _conversation(sandbox_id: str) -> AppConversation:
    return AppConversation(
        id=uuid4(),
        created_by_user_id='test-user',
        sandbox_id=sandbox_id,
        sandbox_status=SandboxStatus.RUNNING,
    )


def _sandbox(sandbox_id: str, sandbox_status=SandboxStatus.RUNNING) -> SandboxInfo:
    return SandboxInfo(
        id=sandbox_id,
        sandbox_spec_id='spec-1',
        created_by_user_id='test-user',
        status=sandbox_status,
        session_api_key='test-api-key',
        exposed_urls=[
            ExposedUrl(name=AGENT_SERVER, url='http://localhost:3000', port=3000)
        ],
    )


def _httpx_client(status_code=200, json_body=None, raise_error=None) -> MagicMock:
    client = MagicMock()
    if raise_error:
        client.post = AsyncMock(side_effect=raise_error)
    else:
        response = MagicMock()
        response.status_code = status_code
        response.text = 'body'
        response.json.return_value = json_body
        client.post = AsyncMock(return_value=response)
    return client


async def _react(
    request: ReactionRequest,
    *,
    conversation: AppConversation | None,
    sandbox: SandboxInfo | None,
    client: MagicMock,
):
    conversation_service = MagicMock()
    conversation_service.get_app_conversation = AsyncMock(return_value=conversation)
    sandbox_service = MagicMock()
    sandbox_service.get_sandbox = AsyncMock(return_value=sandbox)
    return await react_to_conversation_message(
        conversation_id=conversation.id if conversation else uuid4(),
        request=request,
        app_conversation_service=conversation_service,
        sandbox_service=sandbox_service,
        httpx_client=client,
    )


@pytest.mark.asyncio
class TestReactToConversationMessage:
    async def test_forwards_reaction_and_returns_the_event(self):
        sandbox_id = str(uuid4())
        conversation = _conversation(sandbox_id)
        client = _httpx_client(json_body=REACTION_EVENT)

        result = await _react(
            ReactionRequest(emoji='tada', target_event_id='evt-1'),
            conversation=conversation,
            sandbox=_sandbox(sandbox_id),
            client=client,
        )

        assert result == REACTION_EVENT
        client.post.assert_awaited_once()
        args, kwargs = client.post.call_args
        assert args[0] == (
            f'http://localhost:3000/api/conversations/{conversation.id}/reactions'
        )
        assert kwargs['json'] == {
            'emoji': 'tada',
            'target_event_id': 'evt-1',
            'removed': False,
        }
        assert kwargs['headers'] == {'X-Session-API-Key': 'test-api-key'}

    async def test_forwards_removal(self):
        sandbox_id = str(uuid4())
        client = _httpx_client(json_body={**REACTION_EVENT, 'removed': True})

        result = await _react(
            ReactionRequest(emoji='tada', removed=True),
            conversation=_conversation(sandbox_id),
            sandbox=_sandbox(sandbox_id),
            client=client,
        )

        assert result['removed'] is True
        assert client.post.call_args.kwargs['json']['removed'] is True

    @pytest.mark.parametrize(
        'agent_status,expected',
        [
            (400, status.HTTP_400_BAD_REQUEST),
            (404, status.HTTP_404_NOT_FOUND),
            (422, status.HTTP_422_UNPROCESSABLE_ENTITY),
            (500, status.HTTP_502_BAD_GATEWAY),
        ],
    )
    async def test_maps_agent_server_errors(self, agent_status, expected):
        sandbox_id = str(uuid4())

        with pytest.raises(HTTPException) as exc_info:
            await _react(
                ReactionRequest(emoji='tada'),
                conversation=_conversation(sandbox_id),
                sandbox=_sandbox(sandbox_id),
                client=_httpx_client(status_code=agent_status),
            )

        assert exc_info.value.status_code == expected

    @pytest.mark.parametrize(
        'error,expected',
        [
            (httpx.ConnectError('down'), status.HTTP_502_BAD_GATEWAY),
            (httpx.ReadTimeout('slow'), status.HTTP_504_GATEWAY_TIMEOUT),
        ],
    )
    async def test_agent_server_unreachable(self, error, expected):
        sandbox_id = str(uuid4())

        with pytest.raises(HTTPException) as exc_info:
            await _react(
                ReactionRequest(emoji='tada'),
                conversation=_conversation(sandbox_id),
                sandbox=_sandbox(sandbox_id),
                client=_httpx_client(raise_error=error),
            )

        assert exc_info.value.status_code == expected

    async def test_unknown_or_inaccessible_conversation_is_404_and_not_forwarded(self):
        client = _httpx_client()

        with pytest.raises(HTTPException) as exc_info:
            await _react(
                ReactionRequest(emoji='tada'),
                conversation=None,
                sandbox=None,
                client=client,
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        client.post.assert_not_called()

    @pytest.mark.parametrize(
        'sandbox_status,expected',
        [
            (SandboxStatus.PAUSED, status.HTTP_409_CONFLICT),
            (SandboxStatus.STARTING, status.HTTP_409_CONFLICT),
            (SandboxStatus.MISSING, status.HTTP_410_GONE),
            (SandboxStatus.ERROR, status.HTTP_503_SERVICE_UNAVAILABLE),
        ],
    )
    async def test_sandbox_not_running_is_not_forwarded(self, sandbox_status, expected):
        sandbox_id = str(uuid4())
        client = _httpx_client()

        with pytest.raises(HTTPException) as exc_info:
            await _react(
                ReactionRequest(emoji='tada'),
                conversation=_conversation(sandbox_id),
                sandbox=_sandbox(sandbox_id, sandbox_status),
                client=client,
            )

        assert exc_info.value.status_code == expected
        client.post.assert_not_called()

    def test_unsupported_emoji_is_rejected_by_the_request_model(self):
        with pytest.raises(ValueError):
            ReactionRequest(emoji='not-an-emoji')
