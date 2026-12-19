"""Unit tests for the app_conversation_router endpoints.

This module tests the batch_get_app_conversations endpoint,
focusing on UUID string parsing, validation, and error handling.
"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from openhands.app_server.acp_providers import (
    SURFACED_ACP_PROVIDERS,
    validate_acp_provider_surfaced,
)
from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
    AddConversationMcpServersRequest,
    AddConversationSecretsRequest,
    AppConversation,
    AppConversationInfo,
    AppConversationPage,
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
    AppConversationUpdateRequest,
    SwitchAcpEffortRequest,
    SwitchAcpModelRequest,
    SwitchProfileRequest,
)
from openhands.app_server.app_conversation.app_conversation_router import (
    AGENT_SERVER,
    AgentServerContext,
    _consume_remaining,
    _finalize_sandbox_delete,
    _mirror_upstream_status,
    _resolve_acp_agent_settings,
    _resolve_file_path,
    _stream_app_conversation_start,
    _validate_codex_credentials,
    add_conversation_mcp_servers,
    add_conversation_secrets,
    batch_get_app_conversations,
    count_app_conversations,
    export_conversation,
    get_conversation_git_changes,
    get_conversation_git_diff,
    list_conversation_files,
    read_conversation_file,
    search_app_conversations,
    start_app_conversation,
    switch_conversation_acp_effort,
    switch_conversation_acp_model,
    switch_conversation_profile,
    update_app_conversation,
)
from openhands.app_server.app_conversation.app_conversation_service import (
    ConversationExportAlreadyRunning,
    ConversationExportLockUnavailable,
    ConversationExportTooLarge,
)
from openhands.app_server.file_store import get_file_store
from openhands.app_server.integrations.provider import CustomSecret
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.secrets.file_secrets_store import FileSecretsStore
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.settings.llm_profiles import LLMProfiles
from openhands.app_server.settings.settings_models import Settings
from openhands.sdk.llm import LLM
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.secret import StaticSecret
from openhands.sdk.settings import (
    ACP_PROVIDERS,
    ACPAgentSettings,
    OpenHandsAgentSettings,
)


def _make_mock_app_conversation(
    conversation_id=None, user_id='test-user', sandbox_id=None
):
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


def _make_mock_service(
    get_conversation_return=None,
    batch_get_return=None,
    search_return=None,
    count_return=0,
):
    """Create a mock AppConversationService for testing."""
    service = MagicMock()
    service.get_app_conversation = AsyncMock(return_value=get_conversation_return)
    service.batch_get_app_conversations = AsyncMock(return_value=batch_get_return or [])
    service.search_app_conversations = AsyncMock(
        return_value=search_return or AppConversationPage(items=[])
    )
    service.count_app_conversations = AsyncMock(return_value=count_return)
    return service


_CODEX_SETTINGS = ACPAgentSettings(acp_server='codex')


@pytest.fixture
def file_secrets_store(tmp_path):
    return FileSecretsStore(get_file_store('local', str(tmp_path)))


class _AsyncSessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return None


@pytest.mark.parametrize(
    'agent_settings',
    [
        ACPAgentSettings(acp_server='claude-code'),
        None,
    ],
)
@pytest.mark.asyncio
async def test_codex_preflight_skips_non_codex_agents(
    file_secrets_store,
    agent_settings,
):
    await _validate_codex_credentials(
        agent_settings,
        AppConversationStartRequest(),
        file_secrets_store,
    )


@pytest.mark.parametrize(
    'agent_settings',
    [OpenHandsAgentSettings(), None],
)
@pytest.mark.asyncio
async def test_resolve_acp_agent_settings_returns_none_for_non_acp_agents(
    agent_settings,
):
    user_context = MagicMock()
    user_context.get_user_info = AsyncMock(
        return_value=SimpleNamespace(agent_settings=agent_settings)
    )

    resolved = await _resolve_acp_agent_settings(
        AppConversationStartRequest(), user_context
    )

    assert resolved is None


@pytest.mark.parametrize('acp_server', SURFACED_ACP_PROVIDERS + ('custom',))
def test_surfaced_acp_providers_start(acp_server):
    validate_acp_provider_surfaced(ACPAgentSettings(acp_server=acp_server))


def test_non_acp_agents_are_never_rejected():
    validate_acp_provider_surfaced(None)


@pytest.mark.parametrize(
    'acp_server',
    sorted(set(ACP_PROVIDERS) - set(SURFACED_ACP_PROVIDERS)),
)
def test_unsurfaced_acp_providers_are_rejected_at_start(acp_server):
    """A harness the pinned SDK registers but Cloud does not offer.

    Parametrized off the registry rather than a literal list so a new upstream
    harness is covered the moment it is registered.
    """
    with pytest.raises(HTTPException) as exc_info:
        validate_acp_provider_surfaced(ACPAgentSettings(acp_server=acp_server))

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert acp_server in exc_info.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'custom_secrets',
    [
        {},
        {'CODEX_AUTH_JSON': CustomSecret(secret=SecretStr('{"tokens": {}}'))},
    ],
)
async def test_codex_preflight_rejects_missing_or_invalid_credentials(
    file_secrets_store,
    custom_secrets,
):
    await file_secrets_store.store(Secrets(custom_secrets=custom_secrets))

    with pytest.raises(HTTPException) as exc_info:
        await _validate_codex_credentials(
            _CODEX_SETTINGS,
            AppConversationStartRequest(),
            file_secrets_store,
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == (
        'Connect your Codex account or set an API key before starting a '
        'Codex conversation.'
    )


@pytest.mark.parametrize(
    'custom_secrets',
    [
        {
            'CODEX_AUTH_JSON': CustomSecret(
                secret=SecretStr(
                    '{"auth_mode":"chatgpt","tokens":{"refresh_token":"refresh"}}'
                )
            )
        },
        {'OPENAI_API_KEY': CustomSecret(secret=SecretStr('openai-key'))},
        {'CODEX_API_KEY': CustomSecret(secret=SecretStr('codex-key'))},
    ],
)
@pytest.mark.asyncio
async def test_codex_preflight_allows_stored_credentials(
    file_secrets_store,
    custom_secrets,
):
    await file_secrets_store.store(Secrets(custom_secrets=custom_secrets))

    await _validate_codex_credentials(
        _CODEX_SETTINGS,
        AppConversationStartRequest(),
        file_secrets_store,
    )


@pytest.mark.asyncio
async def test_codex_preflight_allows_request_scoped_auth(file_secrets_store):
    await _validate_codex_credentials(
        _CODEX_SETTINGS,
        AppConversationStartRequest(
            secrets={
                'CODEX_AUTH_JSON': SecretStr(
                    '{"auth_mode":"chatgpt","tokens":{"refresh_token":"refresh"}}'
                )
            }
        ),
        file_secrets_store,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'status',
    [AppConversationStartTaskStatus.READY, AppConversationStartTaskStatus.ERROR],
)
async def test_consume_remaining_closes_resources(status):
    task = AppConversationStartTask(
        created_by_user_id='user-id',
        request=AppConversationStartRequest(),
        status=status,
    )

    async def tasks():
        yield task

    db_session = AsyncMock()
    httpx_client = AsyncMock()
    await _consume_remaining(tasks(), db_session, httpx_client)
    db_session.close.assert_awaited_once()
    httpx_client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_consume_remaining_closes_resources_on_failure():
    async def failing_tasks():
        raise RuntimeError('stream failed')
        yield  # pragma: no cover

    db_session = AsyncMock()
    httpx_client = AsyncMock()
    with pytest.raises(RuntimeError, match='stream failed'):
        await _consume_remaining(failing_tasks(), db_session, httpx_client)
    db_session.close.assert_awaited_once()
    httpx_client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_app_conversation_returns_400_for_an_invalid_repository():
    service = MagicMock()
    service.update_app_conversation = AsyncMock(
        side_effect=ValueError("Invalid repository format: 'repo'.")
    )

    with pytest.raises(HTTPException) as exc_info:
        await update_app_conversation(
            str(uuid4()),
            AppConversationUpdateRequest(selected_repository='repo'),
            app_conversation_service=service,
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST


class TestSandboxCredentials:
    """An API key without sandbox access must not receive the session key."""

    async def test_search_withholds_the_session_key(self):
        # Arrange
        conversation = _make_mock_app_conversation()
        conversation.session_api_key = 'session-key'
        service = _make_mock_service(
            search_return=AppConversationPage(items=[conversation])
        )

        # Act
        result = await search_app_conversations(
            app_conversation_service=service, sandbox_credentials_allowed=False
        )

        # Assert
        assert result.items[0].id == conversation.id
        assert result.items[0].session_api_key is None

    async def test_batch_get_withholds_the_session_key(self):
        # Arrange
        conversation = _make_mock_app_conversation()
        conversation.session_api_key = 'session-key'
        service = _make_mock_service(batch_get_return=[conversation, None])

        # Act
        result = await batch_get_app_conversations(
            ids=[str(conversation.id), str(uuid4())],
            app_conversation_service=service,
            sandbox_credentials_allowed=False,
        )

        # Assert
        assert result[0].id == conversation.id
        assert result[0].session_api_key is None
        assert result[1] is None

    async def test_update_withholds_the_session_key(self):
        # Arrange
        conversation = _make_mock_app_conversation()
        conversation.session_api_key = 'session-key'
        service = MagicMock()
        service.update_app_conversation = AsyncMock(return_value=conversation)

        # Act
        result = await update_app_conversation(
            str(conversation.id),
            AppConversationUpdateRequest(title='Renamed'),
            app_conversation_service=service,
            sandbox_credentials_allowed=False,
        )

        # Assert
        assert result.id == conversation.id
        assert result.session_api_key is None


class _ServiceContext:
    def __init__(self, service):
        self.service = service

    async def __aenter__(self):
        return self.service

    async def __aexit__(self, *args):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'status',
    [AppConversationStartTaskStatus.READY, AppConversationStartTaskStatus.ERROR],
)
async def test_stream_start_streams_tasks(status):
    request = AppConversationStartRequest()
    task = AppConversationStartTask(
        created_by_user_id='user-id', request=request, status=status
    )
    service = MagicMock()

    async def start(_request):
        yield task

    service.start_app_conversation = start
    user_context = MagicMock()
    user_context.get_user_id = AsyncMock(return_value='user-id')
    user_context.get_effective_org_id = AsyncMock(return_value=None)
    with patch(
        'openhands.app_server.app_conversation.app_conversation_router.get_app_conversation_service',
        return_value=_ServiceContext(service),
    ):
        chunks = [
            chunk
            async for chunk in _stream_app_conversation_start(request, user_context)
        ]

    assert chunks[0] == '[\n'
    assert chunks[-1] == ']'
    assert status.value in ''.join(chunks)


@pytest.mark.asyncio
async def test_stream_start_propagates_failure():
    async def start(_request):
        raise RuntimeError('start failed')
        yield  # pragma: no cover

    service = MagicMock()
    service.start_app_conversation = start
    user_context = MagicMock()
    user_context.get_user_id = AsyncMock(return_value='user-id')
    user_context.get_effective_org_id = AsyncMock(return_value=None)
    with patch(
        'openhands.app_server.app_conversation.app_conversation_router.get_app_conversation_service',
        return_value=_ServiceContext(service),
    ):
        with pytest.raises(RuntimeError, match='start failed'):
            [
                chunk
                async for chunk in _stream_app_conversation_start(
                    AppConversationStartRequest(), user_context
                )
            ]


@pytest.mark.asyncio
async def test_stream_start_serializes_multiple_tasks_with_commas():
    request = AppConversationStartRequest()
    tasks = [
        AppConversationStartTask(
            created_by_user_id='user-id',
            request=request,
            status=AppConversationStartTaskStatus.WORKING,
        ),
        AppConversationStartTask(
            created_by_user_id='user-id',
            request=request,
            status=AppConversationStartTaskStatus.READY,
        ),
    ]
    service = MagicMock()

    async def start(_request):
        for task in tasks:
            yield task

    service.start_app_conversation = start
    user_context = MagicMock()
    user_context.get_user_id = AsyncMock(return_value='user-id')
    user_context.get_effective_org_id = AsyncMock(return_value=None)
    with patch(
        'openhands.app_server.app_conversation.app_conversation_router.get_app_conversation_service',
        return_value=_ServiceContext(service),
    ):
        chunks = [
            chunk
            async for chunk in _stream_app_conversation_start(request, user_context)
        ]

    assert chunks[2].startswith(',\n')
    assert chunks[-1] == ']'


@pytest.mark.asyncio
async def test_export_conversation_returns_zip_stream():
    conversation_id = uuid4()

    async def zip_stream():
        yield b'zip'

    service = MagicMock()
    service.open_conversation_export = AsyncMock(return_value=zip_stream())
    user_context = MagicMock()
    user_context.get_user_id = AsyncMock(return_value=None)

    response = await export_conversation(conversation_id, service, user_context)

    assert response.media_type == 'application/zip'
    assert response.headers['content-disposition'].endswith(
        f'conversation_{conversation_id}.zip"'
    )


@pytest.mark.asyncio
async def test_export_conversation_tracks_download_for_consented_user():
    conversation_id = uuid4()

    async def zip_stream():
        yield b'zip'

    service = MagicMock()
    service.open_conversation_export = AsyncMock(return_value=zip_stream())
    user_context = MagicMock()
    user_context.get_user_id = AsyncMock(return_value='user-id')
    user_context.get_user_info = AsyncMock(
        return_value=SimpleNamespace(user_consents_to_analytics=True)
    )
    analytics = MagicMock()

    with patch(
        'openhands.app_server.app_conversation.app_conversation_router.get_analytics_service',
        return_value=analytics,
    ):
        await export_conversation(conversation_id, service, user_context)

    analytics.track_trajectory_downloaded.assert_called_once()
    call = analytics.track_trajectory_downloaded.call_args
    assert call.kwargs['ctx'].user_id == 'user-id'
    assert call.kwargs['ctx'].consented is True
    assert call.kwargs['conversation_id'] == str(conversation_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('error', 'status_code'),
    [
        (ValueError('missing'), 404),
        (ConversationExportAlreadyRunning('busy'), 409),
        (ConversationExportLockUnavailable('locked'), 503),
        (ConversationExportTooLarge('large'), 413),
        (RuntimeError('boom'), 500),
    ],
)
async def test_export_conversation_maps_service_errors(error, status_code):
    service = MagicMock()
    service.open_conversation_export = AsyncMock(side_effect=error)

    with pytest.raises(HTTPException) as exc_info:
        await export_conversation(uuid4(), service, MagicMock())

    assert exc_info.value.status_code == status_code


@pytest.mark.asyncio
async def test_start_app_conversation_returns_first_task_and_schedules_remainder():
    start_request = AppConversationStartRequest()
    task = AppConversationStartTask(created_by_user_id='user-id', request=start_request)

    async def tasks():
        yield task

    service = MagicMock()
    service.start_app_conversation = MagicMock(return_value=tasks())
    user_context = MagicMock()
    user_context.get_user_id = AsyncMock(return_value=None)
    request = SimpleNamespace(state=SimpleNamespace())
    db_session = AsyncMock()
    httpx_client = AsyncMock()

    with (
        patch(
            'openhands.app_server.app_conversation.app_conversation_router._validate_acp_start',
            new_callable=AsyncMock,
        ),
        patch(
            'openhands.app_server.app_conversation.app_conversation_router.set_db_session_keep_open'
        ) as keep_db_open,
        patch(
            'openhands.app_server.app_conversation.app_conversation_router.set_httpx_client_keep_open'
        ) as keep_http_open,
        patch(
            'openhands.app_server.app_conversation.app_conversation_router.asyncio.create_task'
        ) as create_task,
    ):
        result = await start_app_conversation(
            request,
            start_request,
            user_context,
            MagicMock(),
            db_session,
            httpx_client,
            service,
        )

    assert result is task
    keep_db_open.assert_called_once_with(request.state, True)
    keep_http_open.assert_called_once_with(request.state, True)
    create_task.assert_called_once()
    create_task.call_args.args[0].close()


@pytest.mark.asyncio
async def test_start_app_conversation_closes_resources_on_failure():
    async def tasks():
        raise RuntimeError('start failed')
        yield

    service = MagicMock()
    service.start_app_conversation = MagicMock(return_value=tasks())
    db_session = AsyncMock()
    httpx_client = AsyncMock()

    with patch(
        'openhands.app_server.app_conversation.app_conversation_router._validate_acp_start',
        new_callable=AsyncMock,
    ):
        with pytest.raises(RuntimeError, match='start failed'):
            await start_app_conversation(
                SimpleNamespace(state=SimpleNamespace()),
                AppConversationStartRequest(),
                MagicMock(),
                MagicMock(),
                db_session,
                httpx_client,
                service,
            )

    db_session.close.assert_awaited_once()
    httpx_client.aclose.assert_awaited_once()


@pytest.mark.asyncio
class TestBatchGetAppConversations:
    """Test suite for batch_get_app_conversations endpoint."""

    async def test_accepts_uuids_with_dashes(self):
        """Test that standard UUIDs with dashes are accepted.

        Arrange: Create UUIDs with dashes and mock service
        Act: Call batch_get_app_conversations
        Assert: Service is called with parsed UUIDs
        """
        # Arrange
        uuid1 = uuid4()
        uuid2 = uuid4()
        ids = [str(uuid1), str(uuid2)]

        mock_conversations = [
            _make_mock_app_conversation(uuid1),
            _make_mock_app_conversation(uuid2),
        ]
        mock_service = _make_mock_service(batch_get_return=mock_conversations)

        # Act
        result = await batch_get_app_conversations(
            ids=ids,
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.batch_get_app_conversations.assert_called_once()
        call_args = mock_service.batch_get_app_conversations.call_args[0][0]
        assert len(call_args) == 2
        assert call_args[0] == uuid1
        assert call_args[1] == uuid2
        assert result == mock_conversations

    async def test_accepts_uuids_without_dashes(self):
        """Test that UUIDs without dashes are accepted and correctly parsed.

        Arrange: Create UUIDs without dashes
        Act: Call batch_get_app_conversations
        Assert: Service is called with correctly parsed UUIDs
        """
        # Arrange
        uuid1 = uuid4()
        uuid2 = uuid4()
        # Remove dashes from UUID strings
        ids = [str(uuid1).replace('-', ''), str(uuid2).replace('-', '')]

        mock_conversations = [
            _make_mock_app_conversation(uuid1),
            _make_mock_app_conversation(uuid2),
        ]
        mock_service = _make_mock_service(batch_get_return=mock_conversations)

        # Act
        result = await batch_get_app_conversations(
            ids=ids,
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.batch_get_app_conversations.assert_called_once()
        call_args = mock_service.batch_get_app_conversations.call_args[0][0]
        assert len(call_args) == 2
        assert call_args[0] == uuid1
        assert call_args[1] == uuid2
        assert result == mock_conversations

    async def test_returns_400_for_invalid_uuid_strings(self):
        """Test that invalid UUID strings return 400 Bad Request.

        Arrange: Create list with invalid UUID strings
        Act: Call batch_get_app_conversations
        Assert: HTTPException is raised with 400 status and details about invalid IDs
        """
        # Arrange
        valid_uuid = str(uuid4())
        invalid_ids = ['not-a-uuid', 'also-invalid', '12345']
        ids = [valid_uuid] + invalid_ids

        mock_service = _make_mock_service()

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await batch_get_app_conversations(
                ids=ids,
                app_conversation_service=mock_service,
            )

        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
        assert 'Invalid UUID format' in exc_info.value.detail
        # All invalid IDs should be mentioned in the error
        for invalid_id in invalid_ids:
            assert invalid_id in exc_info.value.detail

    async def test_returns_400_for_too_many_ids(self):
        """Test that requesting too many IDs returns 400 Bad Request.

        Arrange: Create list with 100+ IDs
        Act: Call batch_get_app_conversations
        Assert: HTTPException is raised with 400 status
        """
        # Arrange
        ids = [str(uuid4()) for _ in range(100)]
        mock_service = _make_mock_service()

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await batch_get_app_conversations(
                ids=ids,
                app_conversation_service=mock_service,
            )

        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
        assert 'Too many ids' in exc_info.value.detail

    async def test_returns_empty_list_for_empty_input(self):
        """Test that empty input returns empty list.

        Arrange: Create empty list of IDs
        Act: Call batch_get_app_conversations
        Assert: Empty list is returned
        """
        # Arrange
        mock_service = _make_mock_service(batch_get_return=[])

        # Act
        result = await batch_get_app_conversations(
            ids=[],
            app_conversation_service=mock_service,
        )

        # Assert
        assert result == []
        mock_service.batch_get_app_conversations.assert_called_once_with([])

    async def test_returns_none_for_missing_conversations(self):
        """Test that None is returned for conversations that don't exist.

        Arrange: Request IDs where some don't exist
        Act: Call batch_get_app_conversations
        Assert: Result contains None for missing conversations
        """
        # Arrange
        uuid1 = uuid4()
        uuid2 = uuid4()
        ids = [str(uuid1), str(uuid2)]

        # Only first conversation exists
        mock_service = _make_mock_service(
            batch_get_return=[_make_mock_app_conversation(uuid1), None]
        )

        # Act
        result = await batch_get_app_conversations(
            ids=ids,
            app_conversation_service=mock_service,
        )

        # Assert
        assert len(result) == 2
        assert result[0] is not None
        assert result[0].id == uuid1
        assert result[1] is None


@pytest.mark.asyncio
class TestSearchAppConversations:
    """Test suite for search_app_conversations endpoint."""

    async def test_search_with_sandbox_id_filter(self):
        """Test that sandbox_id__eq filter is passed to the service.

        Arrange: Create mock service and specific sandbox_id
        Act: Call search_app_conversations with sandbox_id__eq
        Assert: Service is called with the sandbox_id__eq parameter
        """
        # Arrange
        sandbox_id = 'test-sandbox-123'
        mock_conversation = _make_mock_app_conversation(sandbox_id=sandbox_id)
        mock_service = _make_mock_service(
            search_return=AppConversationPage(items=[mock_conversation])
        )

        # Act
        result = await search_app_conversations(
            sandbox_id__eq=sandbox_id,
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.search_app_conversations.assert_called_once()
        call_kwargs = mock_service.search_app_conversations.call_args[1]
        assert call_kwargs.get('sandbox_id__eq') == sandbox_id
        assert len(result.items) == 1
        assert result.items[0].sandbox_id == sandbox_id

    async def test_search_without_sandbox_id_filter(self):
        """Test that sandbox_id__eq defaults to None when not provided.

        Arrange: Create mock service
        Act: Call search_app_conversations without sandbox_id__eq
        Assert: Service is called with sandbox_id__eq=None
        """
        # Arrange
        mock_service = _make_mock_service()

        # Act
        await search_app_conversations(
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.search_app_conversations.assert_called_once()
        call_kwargs = mock_service.search_app_conversations.call_args[1]
        assert call_kwargs.get('sandbox_id__eq') is None

    async def test_search_with_sandbox_id_and_other_filters(self):
        """Test that sandbox_id__eq works correctly with other filters.

        Arrange: Create mock service
        Act: Call search_app_conversations with sandbox_id__eq and other filters
        Assert: Service is called with all parameters correctly
        """
        # Arrange
        sandbox_id = 'test-sandbox-456'
        mock_service = _make_mock_service()

        # Act
        await search_app_conversations(
            title__contains='test',
            sandbox_id__eq=sandbox_id,
            limit=50,
            include_sub_conversations=True,
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.search_app_conversations.assert_called_once()
        call_kwargs = mock_service.search_app_conversations.call_args[1]
        assert call_kwargs.get('sandbox_id__eq') == sandbox_id
        assert call_kwargs.get('title__contains') == 'test'
        assert call_kwargs.get('limit') == 50
        assert call_kwargs.get('include_sub_conversations') is True

    async def test_search_with_tags_filter(self):
        """Test that tags__contains items are parsed into key/value pairs.

        Arrange: Create mock service and key=value filter items
        Act: Call search_app_conversations with tags__contains
        Assert: Service receives the parsed dict, keeping '=' inside values
        """
        # Arrange
        mock_service = _make_mock_service()

        # Act
        await search_app_conversations(
            tags__contains=['environmenturl=https://env/a?x=1', 'team=platform'],
            app_conversation_service=mock_service,
        )

        # Assert
        call_kwargs = mock_service.search_app_conversations.call_args[1]
        assert call_kwargs.get('tags__contains') == {
            'environmenturl': 'https://env/a?x=1',
            'team': 'platform',
        }

    @pytest.mark.parametrize('item', ['environmenturl', '=value'])
    async def test_search_with_malformed_tags_filter(self, item):
        """Test that a tags__contains item without a key=value shape is rejected.

        Arrange: Create mock service and a malformed filter item
        Act: Call search_app_conversations with the malformed item
        Assert: HTTPException is raised with 400 status and the service is not called
        """
        # Arrange
        mock_service = _make_mock_service()

        # Act
        with pytest.raises(HTTPException) as exc_info:
            await search_app_conversations(
                tags__contains=[item],
                app_conversation_service=mock_service,
            )

        # Assert
        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
        mock_service.search_app_conversations.assert_not_called()


@pytest.mark.asyncio
class TestCountAppConversations:
    """Test suite for count_app_conversations endpoint."""

    async def test_count_with_sandbox_id_filter(self):
        """Test that sandbox_id__eq filter is passed to the service.

        Arrange: Create mock service with count return value
        Act: Call count_app_conversations with sandbox_id__eq
        Assert: Service is called with the sandbox_id__eq parameter
        """
        # Arrange
        sandbox_id = 'test-sandbox-789'
        mock_service = _make_mock_service(count_return=5)

        # Act
        result = await count_app_conversations(
            sandbox_id__eq=sandbox_id,
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.count_app_conversations.assert_called_once()
        call_kwargs = mock_service.count_app_conversations.call_args[1]
        assert call_kwargs.get('sandbox_id__eq') == sandbox_id
        assert result == 5

    async def test_count_without_sandbox_id_filter(self):
        """Test that sandbox_id__eq defaults to None when not provided.

        Arrange: Create mock service
        Act: Call count_app_conversations without sandbox_id__eq
        Assert: Service is called with sandbox_id__eq=None
        """
        # Arrange
        mock_service = _make_mock_service(count_return=10)

        # Act
        result = await count_app_conversations(
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.count_app_conversations.assert_called_once()
        call_kwargs = mock_service.count_app_conversations.call_args[1]
        assert call_kwargs.get('sandbox_id__eq') is None
        assert result == 10

    async def test_count_with_sandbox_id_and_other_filters(self):
        """Test that sandbox_id__eq works correctly with other filters.

        Arrange: Create mock service
        Act: Call count_app_conversations with sandbox_id__eq and other filters
        Assert: Service is called with all parameters correctly
        """
        # Arrange
        sandbox_id = 'test-sandbox-abc'
        mock_service = _make_mock_service(count_return=3)

        # Act
        result = await count_app_conversations(
            title__contains='test',
            sandbox_id__eq=sandbox_id,
            app_conversation_service=mock_service,
        )

        # Assert
        mock_service.count_app_conversations.assert_called_once()
        call_kwargs = mock_service.count_app_conversations.call_args[1]
        assert call_kwargs.get('sandbox_id__eq') == sandbox_id
        assert call_kwargs.get('title__contains') == 'test'
        assert result == 3

    async def test_count_with_tags_filter(self):
        """Test that tags__contains items are parsed and passed to the service.

        Arrange: Create mock service with count return value
        Act: Call count_app_conversations with tags__contains
        Assert: Service receives the parsed dict
        """
        # Arrange
        mock_service = _make_mock_service(count_return=2)

        # Act
        result = await count_app_conversations(
            tags__contains=['team=platform'],
            app_conversation_service=mock_service,
        )

        # Assert
        call_kwargs = mock_service.count_app_conversations.call_args[1]
        assert call_kwargs.get('tags__contains') == {'team': 'platform'}
        assert result == 2


# ─── switch_conversation_profile ────────────────────────────────────────────


def _make_settings_with_profile(
    profile_name: str = 'gpt-5',
    model: str = 'openai/gpt-5',
    api_key: str = 'sk-test',
) -> Settings:
    """Build a Settings instance carrying one named LLM profile."""
    llm = LLM(model=model, api_key=api_key)
    return Settings(llm_profiles=LLMProfiles(profiles={profile_name: llm}))


def _make_settings_for_switch(
    profile_name: str = 'managed',
    model: str = 'litellm_proxy/minimax-m2.7',
    profile_api_key: str | None = None,
    settings_api_key: str | None = 'managed-proxy-key',
) -> Settings:
    """Build Settings where the profile and the effective agent settings carry
    independent keys, so the switch endpoint's api_key fallback can be tested.

    In SaaS the managed profile persists no key (``profile_api_key=None``) while
    the effective ``agent_settings.llm.api_key`` holds the resolved managed key.
    """
    return Settings(
        agent_settings=OpenHandsAgentSettings(
            llm=LLM(model=model, api_key=settings_api_key)
        ),
        llm_profiles=LLMProfiles(
            profiles={profile_name: LLM(model=model, api_key=profile_api_key)}
        ),
    )


def _make_agent_server_context(
    conversation_id,
    llm_model: str | None = 'openai/old-model',
    working_dir: str = '/workspace/project',
    selected_repository: str | None = None,
    git_provider: ProviderType | None = None,
    archive_workspace_path: str | None = None,
    additional_repositories=None,
) -> AgentServerContext:
    """Build a minimal AgentServerContext for the success path tests."""
    tags: dict[str, str] = {}
    if archive_workspace_path is not None:
        tags[ARCHIVE_WORKSPACE_PATH_TAG_KEY] = archive_workspace_path
    info = AppConversationInfo(
        id=conversation_id,
        created_by_user_id='test-user',
        sandbox_id=str(uuid4()),
        llm_model=llm_model,
        selected_repository=selected_repository,
        git_provider=git_provider,
        additional_repositories=additional_repositories or [],
        tags=tags,
    )
    sandbox_spec = MagicMock()
    sandbox_spec.working_dir = working_dir
    return AgentServerContext(
        conversation=info,
        sandbox=MagicMock(id=info.sandbox_id, status=SandboxStatus.RUNNING),
        sandbox_spec=sandbox_spec,
        agent_server_url='http://agent.test',
        session_api_key='sess-key',
    )


def _make_user_context(connections=None) -> MagicMock:
    """A user context whose org has ``connections`` (none by default)."""
    from openhands.app_server.settings.provider_connections import (
        ProviderConnections,
    )

    user_context = MagicMock()
    user_context.get_provider_connections = AsyncMock(
        return_value=connections or ProviderConnections()
    )
    return user_context


def _make_response(json_body=None, status_code=200) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.text = ''
    response.json = MagicMock(return_value=json_body or {})
    response.raise_for_status = MagicMock()
    return response


_AGENT_SERVER_CAPABILITIES = [
    'conversation_configuration_additions_v1',
    'conversation_mcp_install_v1',
    'conversation_model_router_routes_v1',
]


def _make_httpx_client(
    post_return=None,
    post_side_effect=None,
    get_return=None,
    patch_return=None,
    delete_return=None,
) -> AsyncMock:
    client = AsyncMock(spec=httpx.AsyncClient)
    if post_side_effect is not None:
        client.post = AsyncMock(side_effect=post_side_effect)
    else:
        response = post_return or _make_response()
        client.post = AsyncMock(return_value=response)
    client.get = AsyncMock(
        return_value=get_return
        or _make_response(
            {
                'routes': [],
                'version': '1.65.0',
                'capabilities': _AGENT_SERVER_CAPABILITIES,
            }
        )
    )
    client.patch = AsyncMock(return_value=patch_return or _make_response())
    client.delete = AsyncMock(return_value=delete_return or _make_response())
    return client


@pytest.mark.asyncio
class TestSwitchConversationProfile:
    """Test suite for the /switch_profile endpoint."""

    async def test_returns_404_when_user_settings_missing(self):
        """No user_settings → 404 (precondition for profile lookup)."""
        with pytest.raises(HTTPException) as exc_info:
            await switch_conversation_profile(
                conversation_id=uuid4(),
                request=SwitchProfileRequest(profile_name='gpt-5'),
                user_settings=None,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=_make_httpx_client(),
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        assert 'Settings not found' in exc_info.value.detail

    async def test_returns_404_when_profile_not_found(self):
        """Unknown profile name → 404 with the offending name in detail."""
        settings = _make_settings_with_profile(profile_name='default')

        with pytest.raises(HTTPException) as exc_info:
            await switch_conversation_profile(
                conversation_id=uuid4(),
                request=SwitchProfileRequest(profile_name='ghost'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=_make_httpx_client(),
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        assert "'ghost'" in exc_info.value.detail

    async def test_returns_409_when_sandbox_paused(self):
        """_get_agent_server_context returns None for paused sandboxes → 409."""
        settings = _make_settings_with_profile()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await switch_conversation_profile(
                    conversation_id=uuid4(),
                    request=SwitchProfileRequest(profile_name='gpt-5'),
                    user_settings=settings,
                    user_context=_make_user_context(),
                    app_conversation_service=MagicMock(),
                    app_conversation_info_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=_make_httpx_client(),
                )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'paused' in exc_info.value.detail.lower()

    async def test_returns_409_when_runtime_lacks_model_router_capability(self):
        settings = _make_settings_with_profile()
        conv_id = uuid4()
        client = _make_httpx_client(
            get_return=_make_response({'version': '1.62.0', 'capabilities': []})
        )

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='gpt-5'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'agent-server 1.62.0' in exc_info.value.detail
        client.post.assert_not_awaited()

    async def test_propagates_status_when_conversation_not_reachable(self):
        """A JSONResponse from the helper is mirrored as an HTTPException."""
        settings = _make_settings_with_profile()
        helper_response = JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': 'Conversation not found'},
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=helper_response),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await switch_conversation_profile(
                    conversation_id=uuid4(),
                    request=SwitchProfileRequest(profile_name='gpt-5'),
                    user_settings=settings,
                    user_context=_make_user_context(),
                    app_conversation_service=MagicMock(),
                    app_conversation_info_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=_make_httpx_client(),
                )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    async def test_returns_502_when_agent_server_returns_http_error(self):
        """A 5xx from the agent server is folded into a 502."""
        conv_id = uuid4()
        settings = _make_settings_with_profile()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.status_code = 500
        bad_response.text = 'agent crashed'
        bad_response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                'boom', request=MagicMock(), response=bad_response
            ),
        )
        client = _make_httpx_client(post_return=bad_response)

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await switch_conversation_profile(
                    conversation_id=conv_id,
                    request=SwitchProfileRequest(profile_name='gpt-5'),
                    user_settings=settings,
                    user_context=_make_user_context(),
                    app_conversation_service=MagicMock(),
                    app_conversation_info_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert '500' in exc_info.value.detail

    async def test_returns_409_when_sandbox_profile_store_is_full(self):
        conv_id = uuid4()
        settings = _make_settings_with_profile()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.status_code = status.HTTP_409_CONFLICT
        bad_response.text = 'Profile limit reached (50). Delete a profile first.'
        bad_response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                'profile limit', request=MagicMock(), response=bad_response
            ),
        )
        client = _make_httpx_client(post_return=bad_response)

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await switch_conversation_profile(
                    conversation_id=conv_id,
                    request=SwitchProfileRequest(profile_name='gpt-5'),
                    user_settings=settings,
                    user_context=_make_user_context(),
                    app_conversation_service=MagicMock(),
                    app_conversation_info_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'profile store is full' in exc_info.value.detail
        client.delete.assert_not_awaited()

    async def test_returns_502_when_agent_server_unreachable(self):
        """A network-level RequestError is folded into a 502."""
        conv_id = uuid4()
        settings = _make_settings_with_profile()
        ctx = _make_agent_server_context(conv_id)
        client = _make_httpx_client(
            post_side_effect=httpx.RequestError('connection refused'),
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await switch_conversation_profile(
                    conversation_id=conv_id,
                    request=SwitchProfileRequest(profile_name='gpt-5'),
                    user_settings=settings,
                    user_context=_make_user_context(),
                    app_conversation_service=MagicMock(),
                    app_conversation_info_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert 'reach agent server' in exc_info.value.detail.lower()

    async def test_success_persists_new_llm_model_on_conversation(self):
        """Happy path: agent-server returns 200, llm_model is saved."""
        conv_id = uuid4()
        new_model = 'openai/gpt-5'
        settings = _make_settings_with_profile(model=new_model)
        ctx = _make_agent_server_context(conv_id, llm_model='openai/old-model')

        client = _make_httpx_client()

        info_for_persist = AppConversationInfo(
            id=conv_id,
            created_by_user_id='test-user',
            sandbox_id=str(uuid4()),
            llm_model='openai/old-model',
        )
        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(
            return_value=info_for_persist,
        )
        info_service.save_app_conversation_info = AsyncMock()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='gpt-5'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        info_service.save_app_conversation_info.assert_awaited_once()
        saved_info = info_service.save_app_conversation_info.await_args[0][0]
        assert saved_info.llm_model == new_model

        assert client.post.await_count == 2
        save_call, route_call = client.post.await_args_list
        saved_profile_name = route_call.kwargs['json']['profile_name']
        assert (
            save_call.args[0] == f'http://agent.test/api/profiles/{saved_profile_name}'
        )
        assert save_call.kwargs['json']['llm']['model'] == new_model
        assert save_call.kwargs['json']['llm']['usage_id'] == (
            f'profile:{saved_profile_name}'
        )
        assert save_call.kwargs['json']['llm']['stream'] is True
        assert route_call.args[0] == (
            f'http://agent.test/api/conversations/{conv_id}/model_router/routes'
        )
        assert route_call.kwargs['json'] == {
            'profile_name': saved_profile_name,
            'route_name': saved_profile_name,
        }
        client.patch.assert_awaited_once_with(
            f'http://agent.test/api/conversations/{conv_id}/model_router',
            json={
                'selection': {
                    'mode': 'manual',
                    'manual_route_name': saved_profile_name,
                }
            },
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )
        client.delete.assert_awaited_once_with(
            f'http://agent.test/api/profiles/{saved_profile_name}',
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )

    async def test_reuses_existing_model_router_route(self):
        """Repeated switches save the profile snapshot and repin the route."""
        conv_id = uuid4()
        settings = _make_settings_with_profile(model='openai/gpt-5')
        ctx = _make_agent_server_context(conv_id)
        client = _make_httpx_client()
        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(return_value=None)
        info_service.save_app_conversation_info = AsyncMock()

        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                '_model_router_has_route',
                new=AsyncMock(return_value=True),
            ),
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='gpt-5'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert client.post.await_count == 1
        saved_profile_name = client.post.await_args.args[0].rsplit('/', 1)[-1]
        client.patch.assert_awaited_once_with(
            f'http://agent.test/api/conversations/{conv_id}/model_router',
            json={
                'selection': {
                    'mode': 'manual',
                    'manual_route_name': saved_profile_name,
                }
            },
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )
        client.delete.assert_awaited_once_with(
            f'http://agent.test/api/profiles/{saved_profile_name}',
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )

    async def test_falls_back_to_settings_api_key_when_profile_has_none(self):
        """SaaS: managed profiles persist no key, so the switch must source the
        effective ``agent_settings.llm.api_key`` — otherwise the agent server
        calls the litellm proxy unauthenticated and the request 401s.
        """
        conv_id = uuid4()
        settings = _make_settings_for_switch(
            profile_name='managed',
            profile_api_key=None,
            settings_api_key='managed-proxy-key',
        )
        ctx = _make_agent_server_context(conv_id)
        client = _make_httpx_client()
        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(return_value=None)
        info_service.save_app_conversation_info = AsyncMock()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='managed'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        post_kwargs = client.post.await_args_list[0].kwargs
        assert post_kwargs['json']['llm']['api_key'] == 'managed-proxy-key'

    async def test_keeps_profile_api_key_when_profile_has_one(self):
        """A profile that carries its own key (BYOR / local GUI) is used as-is
        and never overridden by the settings fallback.
        """
        conv_id = uuid4()
        settings = _make_settings_for_switch(
            profile_name='managed',
            profile_api_key='byor-key',
            settings_api_key='should-not-be-used',
        )
        ctx = _make_agent_server_context(conv_id)
        client = _make_httpx_client()
        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(return_value=None)
        info_service.save_app_conversation_info = AsyncMock()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='managed'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        post_kwargs = client.post.await_args_list[0].kwargs
        assert post_kwargs['json']['llm']['api_key'] == 'byor-key'

    async def test_success_skips_persist_when_model_unchanged(self):
        """If the conversation already records the new model, save is skipped."""
        conv_id = uuid4()
        same_model = 'openai/gpt-5'
        settings = _make_settings_with_profile(model=same_model)
        ctx = _make_agent_server_context(conv_id)

        client = _make_httpx_client()

        info_already_correct = AppConversationInfo(
            id=conv_id,
            created_by_user_id='test-user',
            sandbox_id=str(uuid4()),
            llm_model=same_model,
        )
        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(
            return_value=info_already_correct,
        )
        info_service.save_app_conversation_info = AsyncMock()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='gpt-5'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        info_service.save_app_conversation_info.assert_not_awaited()

    async def test_success_swallows_persistence_failures(self):
        """A save failure is logged but does not fail the request."""
        conv_id = uuid4()
        settings = _make_settings_with_profile(model='openai/gpt-5')
        ctx = _make_agent_server_context(conv_id, llm_model='openai/old-model')

        client = _make_httpx_client()

        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(
            side_effect=RuntimeError('db down'),
        )
        info_service.save_app_conversation_info = AsyncMock()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            # Must not raise — the agent-server already accepted the swap.
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='gpt-5'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

    async def test_linked_profile_uses_the_connection_key_and_base_url(self):
        """OHE-3290: a linked profile switches with its connection's key and
        base_url, not the settings key at the provider's default endpoint."""
        from openhands.app_server.settings.provider_connections import (
            ProviderConnection,
            ProviderConnections,
        )

        conv_id = uuid4()
        settings = Settings(
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model='openhands/active', api_key='managed-key')
            ),
            llm_profiles=LLMProfiles(
                profiles={
                    'eval': LLM(
                        model='litellm_proxy/anthropic/claude-haiku',
                        provider_connection_id='eval_proxy',
                    )
                }
            ),
        )
        connections = ProviderConnections(
            connections={
                'eval_proxy': ProviderConnection(
                    id='eval_proxy',
                    display_name='Eval proxy',
                    api_key=SecretStr('sk-eval-proxy'),
                    base_url='https://llm-proxy.eval.example.test',
                )
            }
        )
        ctx = _make_agent_server_context(conv_id)
        client = _make_httpx_client()
        info_service = MagicMock()
        info_service.get_app_conversation_info = AsyncMock(return_value=None)
        info_service.save_app_conversation_info = AsyncMock()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await switch_conversation_profile(
                conversation_id=conv_id,
                request=SwitchProfileRequest(profile_name='eval'),
                user_settings=settings,
                user_context=_make_user_context(connections),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=info_service,
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        llm = client.post.await_args_list[0].kwargs['json']['llm']
        assert llm['api_key'] == 'sk-eval-proxy'
        assert llm['base_url'] == 'https://llm-proxy.eval.example.test'
        # Sent without the link: the agent server would resolve it again
        # against its own store, which has no copy of the org's connections.
        assert llm.get('provider_connection_id') is None

    async def test_returns_422_when_linked_connection_is_missing(self):
        """A dangling connection is a config problem: 422 with the same message
        as the org activate route, before any call to the agent server."""
        settings = Settings(
            agent_settings=OpenHandsAgentSettings(
                llm=LLM(model='openhands/active', api_key='managed-key')
            ),
            llm_profiles=LLMProfiles(
                profiles={
                    'eval': LLM(
                        model='anthropic/claude-haiku',
                        provider_connection_id='gone',
                    )
                }
            ),
        )
        client = _make_httpx_client()

        with pytest.raises(HTTPException) as exc_info:
            await switch_conversation_profile(
                conversation_id=uuid4(),
                request=SwitchProfileRequest(profile_name='eval'),
                user_settings=settings,
                user_context=_make_user_context(),
                app_conversation_service=MagicMock(),
                app_conversation_info_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert "provider connection 'gone'" in exc_info.value.detail
        client.post.assert_not_awaited()


_ROUTER = 'openhands.app_server.app_conversation.app_conversation_router.'


@pytest.mark.asyncio
class TestConversationScopedConfigurationEndpoints:
    """Tests for app-server wrappers around runtime-only conversation config."""

    async def test_add_secrets_resolves_existing_and_forwards_inline_without_persisting(
        self,
    ):
        conv_id = uuid4()
        user_secrets = Secrets(
            custom_secrets={
                'SAVED_SECRET': CustomSecret(
                    secret=SecretStr('saved-value'),
                    description='Saved for this user',
                ),
                'OPENHANDS_API_KEY': CustomSecret(
                    secret=SecretStr('cloud-key'),
                    description='System-managed Cloud API key',
                ),
            }
        )
        client = _make_httpx_client()

        with patch(
            _ROUTER + '_get_agent_server_context',
            new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
        ):
            await add_conversation_secrets(
                conversation_id=conv_id,
                request=AddConversationSecretsRequest(
                    secret_names=['SAVED_SECRET', 'OPENHANDS_API_KEY'],
                    secrets={
                        'INLINE_SECRET': SecretStr('inline-value'),
                        'STATIC_SECRET': StaticSecret(value=SecretStr('static-value')),
                    },
                ),
                user_secrets=user_secrets,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        client.post.assert_awaited_once()
        call = client.post.await_args
        assert call.args[0] == f'http://agent.test/api/conversations/{conv_id}/secrets'
        assert call.kwargs['headers'] == {'X-Session-API-Key': 'sess-key'}
        payload = call.kwargs['json']['secrets']
        assert payload['SAVED_SECRET']['kind'] == 'StaticSecret'
        assert payload['SAVED_SECRET']['value'] == 'saved-value'
        assert payload['SAVED_SECRET']['description'] == 'Saved for this user'
        assert payload['OPENHANDS_API_KEY']['kind'] == 'StaticSecret'
        assert payload['OPENHANDS_API_KEY']['value'] == 'cloud-key'
        assert (
            payload['OPENHANDS_API_KEY']['description']
            == 'System-managed Cloud API key'
        )
        assert payload['INLINE_SECRET']['kind'] == 'StaticSecret'
        assert payload['INLINE_SECRET']['value'] == 'inline-value'
        assert payload['INLINE_SECRET']['scope'] == 'personal'
        assert payload['STATIC_SECRET']['kind'] == 'StaticSecret'
        assert payload['STATIC_SECRET']['value'] == 'static-value'

    async def test_add_secrets_returns_409_when_runtime_lacks_capability(self):
        conv_id = uuid4()
        client = _make_httpx_client(
            get_return=_make_response({'version': '1.62.0', 'capabilities': []})
        )

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_secrets(
                conversation_id=conv_id,
                request=AddConversationSecretsRequest(
                    secrets={'INLINE_SECRET': SecretStr('inline-value')}
                ),
                user_secrets=Secrets(custom_secrets={}),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'agent-server 1.62.0' in exc_info.value.detail
        client.post.assert_not_awaited()

    def test_add_secrets_request_accepts_static_secret_objects(self):
        request = AddConversationSecretsRequest.model_validate(
            {
                'secrets': {
                    'STATIC_SECRET': {'kind': 'StaticSecret', 'value': 'static-value'}
                }
            }
        )

        assert isinstance(request.secrets['STATIC_SECRET'], StaticSecret)

    async def test_add_secrets_attaches_a_proxy_delivered_secret_as_a_placeholder(
        self, monkeypatch
    ):
        # Arrange: the saved secret is proxy-delivered, so the user's secrets
        # hold no value for it and the secret proxy service supplies a placeholder.
        monkeypatch.setenv('SECRET_PROXY_ENABLED', 'true')
        monkeypatch.setenv('SECRET_PROXY_CONTROL_TOKEN', 'test-control-token')
        conv_id = uuid4()
        org_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        user_context = _make_user_context()
        user_context.get_user_id = AsyncMock(return_value='user-1')
        user_context.get_effective_org_id = AsyncMock(return_value=org_id)
        launch_secrets = AsyncMock(
            return_value={
                'PROXIED_SECRET': StaticSecret(value=SecretStr('ohsp_placeholder'))
            }
        )
        client = _make_httpx_client()

        # Act
        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            patch('server.secret_proxy.service.launch_secrets', launch_secrets),
        ):
            await add_conversation_secrets(
                conversation_id=conv_id,
                request=AddConversationSecretsRequest(secret_names=['PROXIED_SECRET']),
                user_secrets=Secrets(custom_secrets={}),
                user_context=user_context,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        # Assert
        payload = client.post.await_args.kwargs['json']['secrets']
        assert payload['PROXIED_SECRET']['value'] == 'ohsp_placeholder'
        launch_secrets.assert_awaited_once_with(
            user_id='user-1',
            org_id=org_id,
            org_only=False,
            names=['PROXIED_SECRET'],
            taken=(),
            sandbox_id=ctx.sandbox.id,
            conversation_id=conv_id,
            sandbox_service=ANY,
        )

    @pytest.mark.parametrize(
        'request_kwargs',
        [
            {'secret_names': ['GITLAB_TOKEN']},
            {'secrets': {'GITLAB_TOKEN': 'synthetic-value'}},
            {'secret_names': ['OPENHANDS_API_KEY']},
            {'secrets': {'mcp_api_key': 'synthetic-value'}},
        ],
        ids=['saved-gitlab', 'inline-gitlab', 'saved-user-key', 'inline-mcp-key'],
    )
    async def test_add_secrets_returns_403_for_restricted_credentials(
        self, request_kwargs
    ):
        conv_id = uuid4()
        client = _make_httpx_client()
        ctx = _make_agent_server_context(conv_id)
        policy = AsyncMock(return_value=True)

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=ctx),
            ),
            patch(
                'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
                new=policy,
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_secrets(
                conversation_id=conv_id,
                request=AddConversationSecretsRequest.model_validate(request_kwargs),
                user_secrets=Secrets(custom_secrets={}),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        assert 'GITLAB_TOKEN' not in exc_info.value.detail
        assert 'synthetic-value' not in exc_info.value.detail
        policy.assert_awaited_once_with(ctx.sandbox.id)
        client.post.assert_not_awaited()

    async def test_add_secrets_returns_404_for_unknown_saved_secret(self):
        client = _make_httpx_client()

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(uuid4())),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_secrets(
                conversation_id=uuid4(),
                request=AddConversationSecretsRequest(secret_names=['MISSING_SECRET']),
                user_secrets=Secrets(custom_secrets={}),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        client.post.assert_not_awaited()

    async def test_add_mcp_servers_resolves_existing_and_forwards_inline_without_persisting(
        self,
    ):
        conv_id = uuid4()
        settings = Settings(
            agent_settings=OpenHandsAgentSettings(
                mcp_config={
                    'saved': MCPServer(
                        url='https://saved.example/mcp',
                        headers={'Authorization': SecretStr('Bearer saved')},
                    )
                }
            )
        )
        client = _make_httpx_client()

        with patch(
            _ROUTER + '_get_agent_server_context',
            new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
        ):
            await add_conversation_mcp_servers(
                conversation_id=conv_id,
                request=AddConversationMcpServersRequest(
                    mcp_server_names=['saved'],
                    mcp_servers={
                        'inline': MCPServer(
                            url='https://inline.example/mcp',
                            headers={'X-Token': SecretStr('inline-token')},
                        )
                    },
                ),
                user_settings=settings,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        client.post.assert_awaited_once()
        call = client.post.await_args
        assert call.args[0] == f'http://agent.test/api/conversations/{conv_id}/mcp'
        assert call.kwargs['headers'] == {'X-Session-API-Key': 'sess-key'}
        payload = call.kwargs['json']['mcp_servers']
        assert payload['saved']['url'] == 'https://saved.example/mcp'
        assert payload['saved']['headers']['Authorization'] == 'Bearer saved'
        assert payload['inline']['url'] == 'https://inline.example/mcp'
        assert payload['inline']['headers']['X-Token'] == 'inline-token'

    async def test_add_mcp_servers_returns_409_when_runtime_lacks_capability(self):
        conv_id = uuid4()
        client = _make_httpx_client(
            get_return=_make_response({'version': '1.62.0', 'capabilities': []})
        )

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_mcp_servers(
                conversation_id=conv_id,
                request=AddConversationMcpServersRequest(
                    mcp_servers={'inline': MCPServer(url='https://inline.example/mcp')}
                ),
                user_settings=Settings(),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'agent-server 1.62.0' in exc_info.value.detail
        client.post.assert_not_awaited()

    async def test_add_mcp_servers_returns_404_for_unknown_saved_server(self):
        settings = Settings(agent_settings=OpenHandsAgentSettings(mcp_config={}))
        client = _make_httpx_client()

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(uuid4())),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_mcp_servers(
                conversation_id=uuid4(),
                request=AddConversationMcpServersRequest(mcp_server_names=['missing']),
                user_settings=settings,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
        client.post.assert_not_awaited()

    async def test_runtime_attach_returns_409_when_sandbox_is_paused(self):
        with (
            patch(
                _ROUTER + '_get_agent_server_context', new=AsyncMock(return_value=None)
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_mcp_servers(
                conversation_id=uuid4(),
                request=AddConversationMcpServersRequest(
                    mcp_servers={'inline': MCPServer(url='https://inline.example/mcp')}
                ),
                user_settings=Settings(),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=_make_httpx_client(),
            )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT

    async def test_runtime_attach_surfaces_agent_server_invalid_request(self):
        conv_id = uuid4()
        response = MagicMock()
        response.text = 'bad mcp'
        response.status_code = status.HTTP_400_BAD_REQUEST
        response.raise_for_status = MagicMock(
            side_effect=_http_status_error(status.HTTP_400_BAD_REQUEST)
        )
        client = _make_httpx_client(post_return=response)

        with (
            patch(
                _ROUTER + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await add_conversation_mcp_servers(
                conversation_id=conv_id,
                request=AddConversationMcpServersRequest(
                    mcp_servers={'inline': MCPServer(url='https://inline.example/mcp')}
                ),
                user_settings=Settings(),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request('POST', 'http://agent.test')
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError('boom', request=request, response=response)


@pytest.mark.asyncio
class TestSwitchConversationAcpEffort:
    """Test suite for the /switch_acp_effort proxy endpoint."""

    async def _switch(self, conv_id, client, ctx):
        with patch(
            _ROUTER + '_get_agent_server_context', new=AsyncMock(return_value=ctx)
        ):
            return await switch_conversation_acp_effort(
                conversation_id=conv_id,
                request=SwitchAcpEffortRequest(effort='high'),
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

    async def test_forwards_the_effort_to_the_agent_server(self):
        conv_id = uuid4()
        client = _make_httpx_client()

        await self._switch(conv_id, client, _make_agent_server_context(conv_id))

        client.post.assert_awaited_once_with(
            f'http://agent.test/api/conversations/{conv_id}/switch_acp_effort',
            json={'effort': 'high'},
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )

    async def test_returns_409_when_sandbox_paused(self):
        with pytest.raises(HTTPException) as exc_info:
            await self._switch(uuid4(), _make_httpx_client(), None)

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT

    @pytest.mark.parametrize(
        ('upstream', 'expected'),
        [(400, 400), (504, 504), (500, status.HTTP_502_BAD_GATEWAY)],
    )
    async def test_maps_agent_server_errors(self, upstream, expected):
        conv_id = uuid4()
        response = MagicMock()
        response.raise_for_status = MagicMock(side_effect=_http_status_error(upstream))

        with pytest.raises(HTTPException) as exc_info:
            await self._switch(
                conv_id,
                _make_httpx_client(post_return=response),
                _make_agent_server_context(conv_id),
            )

        assert exc_info.value.status_code == expected

    async def test_returns_502_when_agent_server_unreachable(self):
        conv_id = uuid4()
        client = _make_httpx_client(
            post_side_effect=httpx.ConnectError(
                'down', request=httpx.Request('POST', 'http://agent.test')
            )
        )

        with pytest.raises(HTTPException) as exc_info:
            await self._switch(conv_id, client, _make_agent_server_context(conv_id))

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY


@pytest.mark.asyncio
async def test_switch_acp_model_forwards_and_persists_the_model():
    conv_id = uuid4()
    client = _make_httpx_client()
    info_service = MagicMock()

    with (
        patch(
            _ROUTER + '_get_agent_server_context',
            new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
        ),
        patch(_ROUTER + '_persist_conversation_model', new=AsyncMock()) as persist,
    ):
        await switch_conversation_acp_model(
            conversation_id=conv_id,
            request=SwitchAcpModelRequest(model='haiku'),
            app_conversation_service=MagicMock(),
            app_conversation_info_service=info_service,
            sandbox_service=MagicMock(),
            sandbox_spec_service=MagicMock(),
            httpx_client=client,
        )

    client.post.assert_awaited_once_with(
        f'http://agent.test/api/conversations/{conv_id}/switch_acp_model',
        json={'model': 'haiku'},
        headers={'X-Session-API-Key': 'sess-key'},
        timeout=30.0,
    )
    persist.assert_awaited_once_with(info_service, conv_id, 'haiku')


def _make_get_httpx_client(get_return=None, get_side_effect=None) -> AsyncMock:
    client = AsyncMock(spec=httpx.AsyncClient)
    if get_side_effect is not None:
        client.get = AsyncMock(side_effect=get_side_effect)
    else:
        response = get_return or MagicMock()
        client.get = AsyncMock(return_value=response)
    return client


@pytest.mark.asyncio
class TestGitProxyEndpoints:
    """Test suite for /git/changes and /git/diff runtime proxy endpoints.

    These endpoints exist so the browser can avoid hitting the runtime
    sandbox URL directly (which fails CORS for non-localhost origins).
    They resolve the conversation's runtime via ``_get_agent_server_context``
    and forward the GET server-side using the sandbox's session API key.
    """

    async def test_changes_forwards_path_ref_and_session_key_to_runtime(self):
        """Happy path: GET /git/changes calls runtime /api/git/changes with
        the right URL, params, X-Session-API-Key header, and returns the
        upstream JSON unchanged."""
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        upstream_payload = [
            {'status': 'UPDATED', 'path': 'src/foo.py'},
            {'status': 'ADDED', 'path': 'src/bar.py'},
        ]
        upstream_response = MagicMock()
        upstream_response.raise_for_status = MagicMock()
        upstream_response.json = MagicMock(return_value=upstream_payload)
        client = _make_get_httpx_client(get_return=upstream_response)

        # Act
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await get_conversation_git_changes(
                conversation_id=conv_id,
                path='/workspace/project',
                ref='HEAD',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        # Assert
        assert result == upstream_payload
        client.get.assert_awaited_once_with(
            'http://agent.test/api/git/changes',
            params={'path': '/workspace/project', 'ref': 'HEAD'},
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )

    async def test_diff_routes_to_diff_runtime_path(self):
        """``/git/diff`` proxies to ``/api/git/diff`` (not /changes)."""
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        upstream_response = MagicMock()
        upstream_response.raise_for_status = MagicMock()
        upstream_response.json = MagicMock(
            return_value={'modified': 'new', 'original': 'old'},
        )
        client = _make_get_httpx_client(get_return=upstream_response)

        # Act
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await get_conversation_git_diff(
                conversation_id=conv_id,
                path='/workspace/project/file.py',
                ref=None,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                httpx_client=client,
            )

        # Assert: URL targets /api/git/diff and the optional ref param is omitted
        client.get.assert_awaited_once_with(
            'http://agent.test/api/git/diff',
            params={'path': '/workspace/project/file.py'},
            headers={'X-Session-API-Key': 'sess-key'},
            timeout=30.0,
        )

    async def test_returns_404_when_conversation_not_reachable(self):
        """``_get_agent_server_context`` JSONResponse → mirrored as
        ``HTTPException`` so the cloud surface returns the same status."""
        # Arrange
        helper_response = JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': 'Conversation not found'},
        )

        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=helper_response),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_changes(
                    conversation_id=uuid4(),
                    path='/workspace/project',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=_make_get_httpx_client(),
                )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    async def test_returns_409_when_sandbox_paused(self):
        """``_get_agent_server_context`` None (paused) → 409 Conflict."""
        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_changes(
                    conversation_id=uuid4(),
                    path='/workspace/project',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=_make_get_httpx_client(),
                )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'paused' in exc_info.value.detail.lower()

    async def test_returns_502_when_runtime_returns_http_error(self):
        """An upstream 5xx is folded into a 502 with the upstream status code
        preserved in the detail."""
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.status_code = 500
        bad_response.text = 'runtime crashed'
        bad_response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                'boom',
                request=MagicMock(),
                response=bad_response,
            ),
        )
        client = _make_get_httpx_client(get_return=bad_response)

        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_changes(
                    conversation_id=conv_id,
                    path='/workspace/project',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert '500' in exc_info.value.detail

    @pytest.mark.parametrize('upstream_status', [400, 404, 413, 422])
    async def test_mirrors_upstream_client_error_status(self, upstream_status):
        """A client-caused agent-server error keeps its 4xx status.

        ``/api/git/diff`` answers 400 for a missing or untracked file and for a
        file over the 1 MiB cap. Folding those into 502 reported a gateway
        failure that never happened and drove the production 5xx alert.
        """
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.status_code = upstream_status
        bad_response.text = '{"detail": "File does not exist: /workspace/project/x.py"}'
        bad_response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                'boom',
                request=MagicMock(),
                response=bad_response,
            ),
        )
        client = _make_get_httpx_client(get_return=bad_response)

        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_diff(
                    conversation_id=conv_id,
                    path='/workspace/project/x.py',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == upstream_status
        assert str(upstream_status) in exc_info.value.detail

    @pytest.mark.parametrize('upstream_status', [401, 403])
    async def test_agent_server_auth_errors_stay_502(self, upstream_status):
        """A rejected session key is our fault, not the caller's.

        Surfacing 401/403 would read as the end user being unauthorized (the
        frontend has global 401/403 handlers), so those stay 502.
        """
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.status_code = upstream_status
        bad_response.text = '{"detail": "Invalid session API key"}'
        bad_response.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                'boom',
                request=MagicMock(),
                response=bad_response,
            ),
        )
        client = _make_get_httpx_client(get_return=bad_response)

        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_diff(
                    conversation_id=conv_id,
                    path='/workspace/project/x.py',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY

    @pytest.mark.parametrize(
        ('upstream_status', 'expected'),
        [
            (400, 400),
            (404, 404),
            (409, 409),
            (413, 413),
            (422, 422),
            (429, 429),
            (401, 502),
            (403, 502),
            (500, 502),
            (503, 502),
        ],
    )
    def test_mirror_upstream_status_mapping(self, upstream_status, expected):
        """Client errors are mirrored; auth rejections and server errors are
        reported as a gateway failure."""
        assert _mirror_upstream_status(upstream_status) == expected

    async def test_returns_502_when_runtime_unreachable(self):
        """A network-level RequestError is folded into a 502."""
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client = _make_get_httpx_client(
            get_side_effect=httpx.RequestError('connection refused'),
        )

        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_changes(
                    conversation_id=conv_id,
                    path='/workspace/project',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert 'reach agent server' in exc_info.value.detail.lower()

    async def test_returns_502_when_runtime_returns_non_json(self):
        """A 200 OK whose body fails to decode (``json.JSONDecodeError``) is
        folded into a 502 rather than escaping as an unhandled 500."""
        # Arrange
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.raise_for_status = MagicMock()
        bad_response.json = MagicMock(
            side_effect=json.JSONDecodeError('Expecting value', '<html>', 0),
        )
        client = _make_get_httpx_client(get_return=bad_response)

        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_changes(
                    conversation_id=conv_id,
                    path='/workspace/project',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=client,
                )

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY
        assert 'unexpected response' in exc_info.value.detail.lower()

    async def test_diff_returns_409_when_sandbox_paused(self):
        """Confirms ``/git/diff`` shares the same error wiring as ``/changes``:
        a paused sandbox (helper ``None``) surfaces as 409 Conflict."""
        # Act + Assert
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await get_conversation_git_diff(
                    conversation_id=uuid4(),
                    path='/workspace/project/file.py',
                    ref=None,
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    httpx_client=_make_get_httpx_client(),
                )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'paused' in exc_info.value.detail.lower()


@pytest.mark.asyncio
class TestListConversationFiles:
    """Test suite for the /files runtime proxy endpoint.

    The endpoint resolves the conversation's runtime via
    ``_get_agent_server_context`` and forwards a bounded, shell-injection-safe
    ``find`` server-side using the sandbox's session API key. It returns a
    typed ``WorkspaceFileListing`` payload whose ``status`` distinguishes a
    successful empty workspace from a missing directory, a permission denial,
    a command/timeout failure or a transport failure (enterprise#853), and
    reports truncation and the effective exclusion set.
    """

    @pytest.fixture
    def client(self):
        client = _make_httpx_client()
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            'get_httpx_client',
        ) as get_client:
            get_client.return_value.__aenter__.return_value = client
            yield client

    def _bash_response(self, exit_code=0, stdout='', stderr=''):
        """Same fields as the agent-server's ``BashOutput`` (no timeout flag)."""
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json = MagicMock(
            return_value={
                'command_id': str(uuid4()),
                'order': 0,
                'exit_code': exit_code,
                'stdout': stdout,
                'stderr': stderr,
            }
        )
        return response

    def _listing(self, result):
        """The endpoint returns a JSONResponse; pull the parsed body."""
        assert isinstance(result, JSONResponse)
        return json.loads(result.body)

    async def test_forwards_find_command_and_normalizes_paths(self, client):
        """Happy path: POSTs the bounded bash `find` to the runtime with the
        working dir as cwd and the session key, then returns relative,
        de-duped, `./`-stripped paths with status ``ok``."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            stdout='./src/index.ts\n./hello.txt\n./src/index.ts\n',
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert body['status'] == 'ok'
        assert body['files'] == ['src/index.ts', 'hello.txt']
        call = client.post.await_args
        assert call.args[0] == 'http://agent.test/api/bash/execute_bash_command'
        assert call.kwargs['json']['cwd'] == '/workspace/project'
        assert 'find .' in call.kwargs['json']['command']
        # Mandatory exclusions are always pruned and the result is bounded.
        assert "-name '.git'" in call.kwargs['json']['command']
        assert 'head -n' in call.kwargs['json']['command']
        assert call.kwargs['headers'] == {'X-Session-API-Key': 'sess-key'}
        # Truncation metadata is present and the effective cap is the ceiling.
        assert body['is_truncated'] is False
        assert body['max_files'] > 0
        assert '.git' in body['excluded_dirs']
        assert body['is_partial'] is False
        assert body['message'] is None

    async def test_empty_workspace_is_truthful_not_missing(self, client):
        """A successful listing with no files reports ``empty`` (200), not the
        old ``[]`` that conflated empty with missing/forbidden."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(stdout='')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_200_OK
        assert body['status'] == 'empty'
        assert body['files'] == []

    async def test_unreadable_nested_dir_marks_listing_partial(self, client):
        """A readable root with an unreadable subdirectory still lists the
        readable files, but flags the result as partial instead of a plain
        ``ok``."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            stdout='./src/app.py\n',
            stderr="find: './locked': Permission denied\n",
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_200_OK
        assert body['status'] == 'ok'
        assert body['files'] == ['src/app.py']
        assert body['is_partial'] is True
        assert body['message'] == (
            '1 unreadable subdirectory was skipped (permission denied).'
        )

    async def test_missing_directory_surfaces_404(self, client):
        """A non-zero exit with 'No such file or directory' is classified as
        ``missing`` (404) rather than folded into an empty list."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            exit_code=-1,
            stderr=(
                'Error executing command: [Errno 2] No such file or '
                "directory: '/workspace/project'"
            ),
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_404_NOT_FOUND
        assert body['status'] == 'missing'

    async def test_permission_denied_surfaces_403(self, client):
        """A permission denial is classified as ``forbidden`` (403)."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            exit_code=-1,
            stderr=(
                'Error executing command: [Errno 13] Permission denied: '
                "'/workspace/project'"
            ),
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_403_FORBIDDEN
        assert body['status'] == 'forbidden'

    async def test_command_error_surfaces_502(self, client):
        """A nonzero exit that is neither missing nor forbidden is a
        ``command_error`` (502) so the UI can show a retryable load error."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(exit_code=2, stderr='boom')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_502_BAD_GATEWAY
        assert body['status'] == 'command_error'

    async def test_nested_denial_on_nonzero_exit_is_not_forbidden(self, client):
        """A nested ``find`` denial alongside a nonzero exit is a command error,
        not a forbidden root: only an unreadable listing root returns 403."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            exit_code=1, stderr="find: './locked': Permission denied\n"
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_502_BAD_GATEWAY
        assert body['status'] == 'command_error'

    async def test_timeout_surfaces_504(self, client):
        """The agent-server reports a command killed at its timeout as exit -1
        with the stderr it had buffered; that is ``timeout`` (504), even when
        the buffered stderr holds a nested permission denial."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            exit_code=-1, stderr="find: './locked': Permission denied\n"
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_504_GATEWAY_TIMEOUT
        assert body['status'] == 'timeout'
        assert body['message'] == 'Listing command timed out.'

    async def test_returns_404_when_conversation_not_reachable(self):
        """A JSONResponse from the context helper is mirrored as an
        HTTPException with the same status."""
        helper_response = JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={'error': 'Conversation not found'},
        )
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=helper_response),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await list_conversation_files(
                    conversation_id=uuid4(),
                    path='/workspace/project',
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    user_settings=None,
                    typed=True,
                )

        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    async def test_returns_409_when_sandbox_paused(self):
        """A paused sandbox (context helper None) surfaces as 409 Conflict."""
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=None),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await list_conversation_files(
                    conversation_id=uuid4(),
                    path='/workspace/project',
                    app_conversation_service=MagicMock(),
                    sandbox_service=MagicMock(),
                    sandbox_spec_service=MagicMock(),
                    user_settings=None,
                    typed=True,
                )

        assert exc_info.value.status_code == status.HTTP_409_CONFLICT
        assert 'paused' in exc_info.value.detail.lower()

    async def test_transport_error_surfaces_502_with_status(self, client):
        """A network-level RequestError is classified as ``transport_error``
        (502) and reported truthfully instead of an empty list."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.side_effect = httpx.RequestError('connection refused')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_502_BAD_GATEWAY
        assert body['status'] == 'transport_error'

    async def test_read_timeout_surfaces_504_with_status(self, client):
        """A client-side read timeout is classified as ``timeout`` (504)."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.side_effect = httpx.ReadTimeout('slow')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_504_GATEWAY_TIMEOUT
        assert body['status'] == 'timeout'

    async def test_invalid_runtime_response_surfaces_502(self, client):
        """A non-dict runtime response is ``invalid_response`` (502)."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        bad_response = MagicMock()
        bad_response.raise_for_status = MagicMock()
        bad_response.json = MagicMock(return_value='not a dict')
        client.post.return_value = bad_response

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        body = self._listing(result)
        assert result.status_code == status.HTTP_502_BAD_GATEWAY
        assert body['status'] == 'invalid_response'

    async def test_truncation_is_reported(self, client):
        """When the overfetch returns more than the cap, ``is_truncated`` is
        True and the file list is capped."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        stdout = '\n'.join(f'./file{i}.txt' for i in range(5))
        client.post.return_value = self._bash_response(stdout=stdout)

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
                max_files=2,
            )

        body = self._listing(result)
        assert body['status'] == 'ok'
        assert body['is_truncated'] is True
        assert body['max_files'] == 2
        assert len(body['files']) == 2

    async def test_query_options_override_defaults_and_are_sanitized(self, client):
        """Caller exclusion patterns are added to the mandatory set, sanitized
        (shell metacharacters rejected), and the cap is clamped to the
        ceiling."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(stdout='')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
                excluded_patterns=[
                    'coverage',
                    "foo' || rm -rf / || '",
                    r'x\$(whoami)',
                    'src/generated',
                ],
                max_files=99_999_999,
                include_symlinks=True,
            )

        call = client.post.await_args
        command = call.kwargs['json']['command']
        # The safe bare name and the path-style pattern are honored...
        assert "-name 'coverage'" in command
        assert "-path './src/generated'" in command
        # ...the injection attempts are dropped entirely.
        assert 'rm -rf' not in command
        assert 'whoami' not in command
        # The cap is clamped to the server ceiling, not the caller's value.
        assert 'head -n 2001' in command

    async def test_persisted_preference_is_applied_and_clamped(self, client):
        """A persisted workspace-scoped preference supplies the base options,
        clamped to the ceiling; a nonsensical stored cap cannot disable the
        bound."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        client.post.return_value = self._bash_response(stdout='')
        user_settings = Settings(
            workspace_file_discovery={
                '/workspace/enterprise': {
                    'excluded_patterns': ['coverage'],
                    'max_files': 0,  # caller "unlimited" -> server ceiling
                    'include_symlinks': True,
                }
            }
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=None,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=user_settings,
                typed=True,
            )

        call = client.post.await_args
        command = call.kwargs['json']['command']
        assert call.kwargs['json']['cwd'] == '/workspace/enterprise'
        assert "-name 'coverage'" in command
        # Symlinks honored from the persisted preference.
        assert '-type l -exec test -f' in command
        # Cap clamped to the ceiling, never unbounded.
        assert 'head -n 2001' in command

    async def test_persisted_preference_does_not_leak_across_workspaces(self, client):
        """A preference stored under one working dir is not applied to a
        different workspace — no cross-tenant/sibling effect."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        client.post.return_value = self._bash_response(stdout='')
        user_settings = Settings(
            workspace_file_discovery={
                '/workspace/other-tenant': {
                    'excluded_patterns': ['secret-dir'],
                    'max_files': 5,
                    'include_symlinks': True,
                }
            }
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=None,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=user_settings,
                typed=True,
            )

        call = client.post.await_args
        command = call.kwargs['json']['command']
        # The other workspace's exclusion is NOT applied here.
        assert 'secret-dir' not in command
        # Symlinks default to false (not the other workspace's true).
        assert '-type l -exec test -f' not in command

    async def _list_files(self, conversation_id, **options):
        result = await list_conversation_files(
            conversation_id=conversation_id,
            path='/workspace/project',
            app_conversation_service=MagicMock(),
            sandbox_service=MagicMock(),
            sandbox_spec_service=MagicMock(),
            user_settings=None,
            **options,
        )
        return json.loads(result.body)

    async def _list_concurrently(self, conversation_ids):
        contexts = {cid: _make_agent_server_context(cid) for cid in conversation_ids}

        async def context_for(conversation_id, *_):
            return contexts[conversation_id]

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(side_effect=context_for),
        ):
            return await asyncio.gather(
                *(self._list_files(cid) for cid in conversation_ids)
            )

    async def test_concurrent_requests_share_one_listing_per_conversation(self, client):
        """Concurrent listings of the same directory run one runtime `find`;
        another conversation still gets its own."""
        conv_a, conv_b = uuid4(), uuid4()
        release = asyncio.Event()
        response = self._bash_response(stdout='./a.txt\n')

        async def slow_post(*_args, **_kwargs):
            await release.wait()
            return response

        client.post.side_effect = slow_post
        listing = asyncio.create_task(
            self._list_concurrently([conv_a, conv_a, conv_a, conv_b])
        )
        await asyncio.sleep(0)
        release.set()
        results = await listing

        assert results == [['a.txt']] * 4
        assert client.post.await_count == 2

    async def test_requests_during_a_listing_share_a_fresh_scan(self, client):
        conv_id = uuid4()
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        files = ['./a.txt\n']

        async def post(*_args, **_kwargs):
            snapshot = self._bash_response(stdout=''.join(files))
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
            return snapshot

        client.post.side_effect = post
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
        ):
            first = asyncio.create_task(self._list_files(conv_id))
            await asyncio.wait_for(first_started.wait(), timeout=5)
            files.append('./new.txt\n')
            trailing = [
                asyncio.create_task(self._list_files(conv_id)) for _ in range(3)
            ]
            try:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert client.post.await_count == 1
            finally:
                release_first.set()
                first_result, *trailing_results = await asyncio.gather(first, *trailing)

        assert first_result == ['a.txt']
        assert trailing_results == [['a.txt', 'new.txt']] * 3
        assert client.post.await_count == 2

    async def test_a_rotated_session_key_starts_its_own_scan(self, client):
        conv_id = uuid4()
        before_resume = _make_agent_server_context(conv_id)
        after_resume = replace(before_resume, session_api_key='new-session-key')
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def post(*_args, headers, **_kwargs):
            if headers['X-Session-API-Key'] == 'new-session-key':
                return self._bash_response(stdout='./fresh.txt\n')
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
            return self._bash_response(stdout='./old.txt\n')

        client.post.side_effect = post
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(side_effect=[before_resume, before_resume, after_resume]),
        ):
            first = asyncio.create_task(self._list_files(conv_id))
            await asyncio.wait_for(first_started.wait(), timeout=5)
            queued = asyncio.create_task(self._list_files(conv_id))
            try:
                await asyncio.sleep(0)
                fresh = await asyncio.wait_for(self._list_files(conv_id), timeout=1)
            finally:
                release_first.set()
                await asyncio.gather(first, queued)

        assert fresh == ['fresh.txt']

    async def test_expired_lookup_returns_504(self, client):
        router_path = 'openhands.app_server.app_conversation.app_conversation_router.'

        async def blocked_lookup(*_args):
            await asyncio.Event().wait()

        with (
            patch(router_path + '_get_agent_server_context', new=blocked_lookup),
            patch(router_path + '_WORKSPACE_LIST_REQUEST_TIMEOUT', 0, create=True),
            pytest.raises(HTTPException) as exc_info,
        ):
            await asyncio.wait_for(self._list_files(uuid4()), timeout=1)

        assert exc_info.value.status_code == status.HTTP_504_GATEWAY_TIMEOUT
        client.post.assert_not_awaited()

    async def test_expired_queued_request_leaves_the_scan_for_other_waiters(
        self, client
    ):
        router_path = 'openhands.app_server.app_conversation.app_conversation_router.'
        conv_id = uuid4()
        started = asyncio.Event()
        release = asyncio.Event()

        async def post(*_args, **_kwargs):
            started.set()
            await release.wait()
            return self._bash_response(stdout='./a.txt\n')

        client.post.side_effect = post
        with patch(
            router_path + '_get_agent_server_context',
            new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
        ):
            first = asyncio.create_task(self._list_files(conv_id))
            await asyncio.wait_for(started.wait(), timeout=5)
            try:
                with (
                    patch(router_path + '_WORKSPACE_LIST_REQUEST_TIMEOUT', 0),
                    pytest.raises(HTTPException) as exc_info,
                ):
                    await self._list_files(conv_id)
                assert exc_info.value.status_code == status.HTTP_504_GATEWAY_TIMEOUT
                assert client.post.await_count == 1
                remaining = asyncio.create_task(self._list_files(conv_id))
                await asyncio.sleep(0)
            finally:
                release.set()
                await first

            assert await remaining == ['a.txt']

        assert client.post.await_count == 2

    async def test_listings_with_different_options_do_not_share_a_scan(self, client):
        """Options change the `find`, so a scan is only shared between
        requests that would run the same command."""
        conv_id = uuid4()
        release = asyncio.Event()
        response = self._bash_response(stdout='./a.txt\n')

        async def slow_post(*_args, **_kwargs):
            await release.wait()
            return response

        client.post.side_effect = slow_post
        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
        ):
            listing = asyncio.gather(
                self._list_files(conv_id),
                self._list_files(conv_id),
                self._list_files(conv_id, excluded_patterns=['vendor']),
            )
            await asyncio.sleep(0)
            release.set()
            await listing

        commands = [c.kwargs['json']['command'] for c in client.post.await_args_list]
        assert len(commands) == 2
        assert sum("-name 'vendor'" in command for command in commands) == 1

    async def test_legacy_default_returns_502_when_runtime_unreachable(self, client):
        """Without ``typed`` an upstream failure stays an HTTP 502."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.side_effect = httpx.RequestError('connection refused')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await self._list_files(conv_id)

        assert exc_info.value.status_code == status.HTTP_502_BAD_GATEWAY

    async def test_typed_expired_scan_wait_returns_timeout_status(self, client):
        router_path = 'openhands.app_server.app_conversation.app_conversation_router.'
        release = asyncio.Event()

        async def post(*_args, **_kwargs):
            await release.wait()
            return self._bash_response(stdout='./a.txt\n')

        client.post.side_effect = post
        conv_id = uuid4()
        with (
            patch(
                router_path + '_get_agent_server_context',
                new=AsyncMock(return_value=_make_agent_server_context(conv_id)),
            ),
            patch(router_path + '_WORKSPACE_LIST_REQUEST_TIMEOUT', 0),
        ):
            try:
                result = await asyncio.wait_for(
                    list_conversation_files(
                        conversation_id=conv_id,
                        path='/workspace/project',
                        app_conversation_service=MagicMock(),
                        sandbox_service=MagicMock(),
                        sandbox_spec_service=MagicMock(),
                        user_settings=None,
                        typed=True,
                    ),
                    timeout=1,
                )
            finally:
                release.set()

        assert result.status_code == status.HTTP_504_GATEWAY_TIMEOUT
        assert json.loads(result.body)['status'] == 'timeout'

    async def test_sequential_requests_each_run_a_listing(self, client):
        """A finished listing is not reused, so later requests see new files."""
        conv_id = uuid4()
        client.post.return_value = self._bash_response(stdout='./a.txt\n')

        await self._list_concurrently([conv_id])
        await self._list_concurrently([conv_id])

        assert client.post.await_count == 2

    async def test_resolves_workspace_dir_when_path_omitted(self, client):
        """With no ``path``, the cwd is derived from the sandbox spec's
        ``working_dir`` and the conversation's selected repository."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        client.post.return_value = self._bash_response()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path=None,
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        call = client.post.await_args
        assert call.kwargs['json']['cwd'] == '/workspace/enterprise'

    async def test_falls_back_to_resolved_dir_when_path_does_not_exist(self, client):
        """The regression case: the frontend passes a ``path`` rooted in its
        ``/workspace/project`` convention, but the runtime cloned the repo
        under a different working dir (``/workspace/enterprise`` here). The
        endpoint must ignore the stale path and list the resolved project dir
        instead of returning a missing-directory error."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        client.post.return_value = self._bash_response(stdout='./README.md\n')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        # The stale /workspace/project was NOT used as cwd; the resolved
        # /workspace/enterprise was.
        call = client.post.await_args
        assert call.kwargs['json']['cwd'] == '/workspace/enterprise'
        body = self._listing(result)
        assert body['files'] == ['README.md']

    async def test_honors_subdir_of_resolved_workspace(self, client):
        """A ``path`` that descends into the resolved project dir is used
        as-is, so listing a subdirectory of the workspace still works."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id,
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        client.post.return_value = self._bash_response()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/enterprise/frontend/src',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        call = client.post.await_args
        assert call.kwargs['json']['cwd'] == '/workspace/enterprise/frontend/src'

    async def test_resolves_dir_without_selected_repository(self, client):
        """With no selected repository the project dir is the bare working
        dir, and a stale caller path is replaced with it."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(
            conv_id, working_dir='/workspace/project', selected_repository=None
        )
        client.post.return_value = self._bash_response()

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path='/some/other/place',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                typed=True,
            )

        call = client.post.await_args
        assert call.kwargs['json']['cwd'] == '/workspace/project'

    async def test_legacy_default_returns_bare_array_for_populated_workspace(
        self, client
    ):
        """Regression: the un-migrated Canvas Files tab calls the endpoint
        with no ``typed`` param and expects a bare ``string[]`` (it does
        ``Array.isArray(data) ? data : []``). The default must return that
        shape with HTTP 200 so the Files tab renders the listing instead of
        'No files in workspace'."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            stdout='./src/index.ts\n./hello.txt\n',
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
            )

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK
        body = json.loads(result.body)
        # Bare array, not the typed object.
        assert isinstance(body, list)
        assert body == ['src/index.ts', 'hello.txt']

    async def test_legacy_default_returns_bare_empty_array_for_empty_workspace(
        self, client
    ):
        """Legacy default: an empty workspace is a bare ``[]`` with 200."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(stdout='')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
            )

        assert result.status_code == status.HTTP_200_OK
        assert json.loads(result.body) == []

    async def test_legacy_default_returns_bare_empty_array_for_missing_directory(
        self, client
    ):
        """Legacy default: a missing directory is still a bare ``[]`` with 200
        (the old behavior the frontend expects), not a 404 object."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(
            exit_code=-1,
            stderr=(
                'Error executing command: [Errno 2] No such file or '
                "directory: '/workspace/project'"
            ),
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            result = await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
            )

        assert result.status_code == status.HTTP_200_OK
        assert json.loads(result.body) == []

    async def test_legacy_default_still_runs_bounded_find(self, client):
        """Legacy default keeps the bounded, injection-safe ``find`` execution
        and mandatory exclusions — only the response shape differs."""
        conv_id = uuid4()
        ctx = _make_agent_server_context(conv_id)
        client.post.return_value = self._bash_response(stdout='')

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            '_get_agent_server_context',
            new=AsyncMock(return_value=ctx),
        ):
            await list_conversation_files(
                conversation_id=conv_id,
                path='/workspace/project',
                app_conversation_service=MagicMock(),
                sandbox_service=MagicMock(),
                sandbox_spec_service=MagicMock(),
                user_settings=None,
                excluded_patterns=["foo' || rm -rf / || '", 'coverage'],
            )

        call = client.post.await_args
        command = call.kwargs['json']['command']
        assert "-name '.git'" in command
        assert "-name 'coverage'" in command
        assert 'rm -rf' not in command
        assert 'head -n' in command


@pytest.mark.asyncio
class TestReadConversationFile:
    """Tests for ``read_conversation_file`` and ``_resolve_file_path``.

    The cloud ``/file`` endpoint downloads via the runtime's
    ``/api/file/download``, which requires an absolute path that already points
    at the file (it does not join the path with the workspace's working_dir).
    The frontend roots its request path at its own working-dir convention
    (``/workspace/project[/{repoName}]``) when the conversation response does
    not expose ``workspace.working_dir``, so the endpoint must remap the path
    onto the runtime's actual project dir before downloading.
    """

    def _make_conversation(self, conv_id, selected_repository=None):
        conv = MagicMock()
        conv.id = conv_id
        conv.sandbox_id = 'sandbox-1'
        conv.selected_repository = selected_repository
        conv.git_provider = None
        # A real dict so ``_conversation_working_dir``/``_select_root`` can read
        # the ``archiveworkspacepath`` tag (unset here → falls back to the
        # sandbox spec's working_dir, matching the pre-grouping behavior).
        conv.tags = {}
        conv.additional_repositories = []
        return conv

    def _make_sandbox(self, working_dir='/workspace', session_api_key='sess-key'):
        sandbox = MagicMock()
        sandbox.status = SandboxStatus.RUNNING
        sandbox.session_api_key = session_api_key
        exposed_url = MagicMock()
        exposed_url.name = AGENT_SERVER
        exposed_url.url = 'http://localhost:1234'
        sandbox.exposed_urls = [exposed_url]
        sandbox_spec = MagicMock()
        sandbox_spec.working_dir = working_dir
        sandbox.sandbox_spec_id = 'spec-1'
        return sandbox, sandbox_spec

    @staticmethod
    def _make_download_result(success=True):
        result = MagicMock()
        result.success = success
        return result

    async def test_remaps_stale_frontend_root_to_resolved_project_dir(self, tmp_path):
        """Regression: the frontend sends a path rooted at
        ``/workspace/project/enterprise`` but the runtime cloned the repo at
        ``/workspace/enterprise``. The download must receive the resolved
        path, not the stale one."""
        conv_id = uuid4()
        conv = self._make_conversation(conv_id, 'OpenHands/enterprise')
        sandbox, sandbox_spec = self._make_sandbox(working_dir='/workspace')

        app_service = MagicMock()
        app_service.get_app_conversation = AsyncMock(return_value=conv)
        sb_service = MagicMock()
        sb_service.get_sandbox = AsyncMock(return_value=sandbox)
        spec_service = MagicMock()
        spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=sandbox_spec
        )

        download_result = self._make_download_result(success=True)
        workspace = AsyncMock()
        workspace.file_download = AsyncMock(return_value=download_result)

        # The endpoint writes the downloaded file to a path it gets from
        # tempfile.NamedTemporaryFile(); point its ``.name`` at a file we own
        # under the pytest-managed tmp_path so cleanup is automatic and no
        # blocking os call is needed in this async test.
        download_file = tmp_path / 'downloaded.md'
        download_file.write_bytes(b'# README')
        named_temp = MagicMock()
        named_temp.__enter__.return_value.name = str(download_file)
        named_temp.__exit__.return_value = False

        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'AsyncRemoteWorkspace',
                return_value=workspace,
            ),
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'tempfile.NamedTemporaryFile',
                return_value=named_temp,
            ),
        ):
            result = await read_conversation_file(
                conversation_id=conv_id,
                file_path='/workspace/project/enterprise/README.md',
                app_conversation_service=app_service,
                sandbox_service=sb_service,
                sandbox_spec_service=spec_service,
            )

        assert result == '# README'
        call = workspace.file_download.await_args
        assert call.kwargs['source_path'] == '/workspace/enterprise/README.md'

    async def test_uses_path_as_is_when_already_in_project_dir(self, tmp_path):
        """An absolute path already under the resolved project dir is passed
        through unchanged."""
        conv_id = uuid4()
        conv = self._make_conversation(conv_id, 'OpenHands/enterprise')
        sandbox, sandbox_spec = self._make_sandbox(working_dir='/workspace')

        app_service = MagicMock()
        app_service.get_app_conversation = AsyncMock(return_value=conv)
        sb_service = MagicMock()
        sb_service.get_sandbox = AsyncMock(return_value=sandbox)
        spec_service = MagicMock()
        spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=sandbox_spec
        )

        download_result = self._make_download_result(success=True)
        workspace = AsyncMock()
        workspace.file_download = AsyncMock(return_value=download_result)

        download_file = tmp_path / 'index.ts'
        download_file.write_bytes(b'export const x = 1;')
        named_temp = MagicMock()
        named_temp.__enter__.return_value.name = str(download_file)
        named_temp.__exit__.return_value = False

        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'AsyncRemoteWorkspace',
                return_value=workspace,
            ),
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'tempfile.NamedTemporaryFile',
                return_value=named_temp,
            ),
        ):
            await read_conversation_file(
                conversation_id=conv_id,
                file_path='/workspace/enterprise/frontend/src/index.ts',
                app_conversation_service=app_service,
                sandbox_service=sb_service,
                sandbox_spec_service=spec_service,
            )

        call = workspace.file_download.await_args
        assert (
            call.kwargs['source_path'] == '/workspace/enterprise/frontend/src/index.ts'
        )

    async def test_returns_empty_string_when_download_fails(self):
        """A failed download (e.g. file not found) returns '' rather than
        raising — preserving the endpoint's existing contract."""
        conv_id = uuid4()
        conv = self._make_conversation(conv_id, 'OpenHands/enterprise')
        sandbox, sandbox_spec = self._make_sandbox(working_dir='/workspace')

        app_service = MagicMock()
        app_service.get_app_conversation = AsyncMock(return_value=conv)
        sb_service = MagicMock()
        sb_service.get_sandbox = AsyncMock(return_value=sandbox)
        spec_service = MagicMock()
        spec_service.resolve_existing_sandbox_spec = AsyncMock(
            return_value=sandbox_spec
        )

        workspace = AsyncMock()
        workspace.file_download = AsyncMock(
            return_value=self._make_download_result(success=False)
        )

        with patch(
            'openhands.app_server.app_conversation.app_conversation_router.'
            'AsyncRemoteWorkspace',
            return_value=workspace,
        ):
            result = await read_conversation_file(
                conversation_id=conv_id,
                file_path='/workspace/project/enterprise/missing.txt',
                app_conversation_service=app_service,
                sandbox_service=sb_service,
                sandbox_spec_service=spec_service,
            )

        assert result == ''
        # Even on failure, the remapped path was used.
        call = workspace.file_download.await_args
        assert call.kwargs['source_path'] == '/workspace/enterprise/missing.txt'

    def test_resolve_file_path_relative_is_anchored_under_project_dir(self):
        """A relative path is joined under the resolved project dir (the
        runtime rejects relative paths with a 400)."""
        ctx = _make_agent_server_context(
            uuid4(),
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        assert _resolve_file_path('README.md', ctx) == '/workspace/enterprise/README.md'
        assert (
            _resolve_file_path('frontend/package.json', ctx)
            == '/workspace/enterprise/frontend/package.json'
        )

    def test_resolve_file_path_stale_root_is_reanchored(self):
        """The frontend's stale ``/workspace/project/{repo}`` root is stripped
        and re-anchored under the resolved project dir."""
        ctx = _make_agent_server_context(
            uuid4(),
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        assert (
            _resolve_file_path('/workspace/project/enterprise/README.md', ctx)
            == '/workspace/enterprise/README.md'
        )
        assert (
            _resolve_file_path(
                '/workspace/project/enterprise/frontend/src/index.ts', ctx
            )
            == '/workspace/enterprise/frontend/src/index.ts'
        )

    def test_resolve_file_path_unrecognized_root_is_404(self):
        """A path under no recognizable root is outside the workspace."""
        ctx = _make_agent_server_context(
            uuid4(),
            working_dir='/workspace',
            selected_repository='OpenHands/enterprise',
        )
        with pytest.raises(HTTPException) as exc_info:
            _resolve_file_path('/etc/passwd', ctx)
        assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND

    async def test_reads_from_sandbox_whose_image_is_no_longer_advertised(
        self, tmp_path
    ):
        """A sandbox created before an agent-server image bump has no spec of
        its own; the read must use the default spec instead of returning ''."""
        conv_id = uuid4()
        conv = self._make_conversation(conv_id)
        sandbox, _ = self._make_sandbox()

        app_service = MagicMock()
        app_service.get_app_conversation = AsyncMock(return_value=conv)
        sb_service = MagicMock()
        sb_service.get_sandbox = AsyncMock(return_value=sandbox)
        spec_service = PresetSandboxSpecService(
            specs=[
                SandboxSpecInfo(
                    id='ghcr.io/openhands/agent-server:1.57.0-python',
                    command=None,
                    working_dir='/workspace/project',
                )
            ]
        )

        download_file = tmp_path / 'PLAN.md'
        download_file.write_bytes(b'# Plan')
        named_temp = MagicMock()
        named_temp.__enter__.return_value.name = str(download_file)
        named_temp.__exit__.return_value = False
        workspace = AsyncMock()
        workspace.file_download = AsyncMock(
            return_value=self._make_download_result(success=True)
        )

        with (
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'AsyncRemoteWorkspace',
                return_value=workspace,
            ) as workspace_type,
            patch(
                'openhands.app_server.app_conversation.app_conversation_router.'
                'tempfile.NamedTemporaryFile',
                return_value=named_temp,
            ),
        ):
            result = await read_conversation_file(
                conversation_id=conv_id,
                file_path='/workspace/project/PLAN.md',
                app_conversation_service=app_service,
                sandbox_service=sb_service,
                sandbox_spec_service=spec_service,
            )

        assert result == '# Plan'
        assert workspace_type.call_args.kwargs['working_dir'] == '/workspace/project'


class TestFinalizeSandboxDelete:
    """The detached finalizer captures THIS conversation's workspace first
    (archive_conversation_workspace, while the runtime is still up), then tears the
    sandbox down only when no other conversation still references it (count == 0).
    delete_sandbox is sandbox-scoped — no conversation_id. A REQUIRED archive
    failure (archive returns False) keeps the sandbox for the idle reap."""

    def _deps(self, conversation_count: int, archived: bool = True):
        info_service = MagicMock()
        info_service.count_conversations_by_sandbox_id = AsyncMock(
            return_value=conversation_count
        )
        sandbox_service = MagicMock()
        sandbox_service.delete_sandbox = AsyncMock(return_value=True)
        sandbox_service.archive_conversation_workspace = AsyncMock(
            return_value=archived
        )
        db_session = AsyncMock()
        httpx_client = AsyncMock()
        return sandbox_service, info_service, db_session, httpx_client

    @pytest.mark.asyncio
    async def test_archives_then_deletes_when_unreferenced(self):
        sandbox_service, info_service, db_session, httpx_client = self._deps(0)
        conv = uuid4()
        await _finalize_sandbox_delete(
            sandbox_service, info_service, 'sbx-1', db_session, httpx_client, conv
        )
        # Workspace captured first (conversation-scoped), then the sandbox torn
        # down sandbox-scoped — note delete_sandbox takes no conversation_id.
        sandbox_service.archive_conversation_workspace.assert_awaited_once_with(
            'sbx-1', conversation_id=conv.hex, workspace_path=None
        )
        sandbox_service.delete_sandbox.assert_awaited_once_with('sbx-1')
        db_session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_archives_but_keeps_shared_sandbox(self):
        sandbox_service, info_service, db_session, httpx_client = self._deps(2)
        conv = uuid4()
        await _finalize_sandbox_delete(
            sandbox_service, info_service, 'sbx-1', db_session, httpx_client, conv
        )
        # Shared sandbox: still capture this conversation, but don't tear it down.
        sandbox_service.archive_conversation_workspace.assert_awaited_once_with(
            'sbx-1', conversation_id=conv.hex, workspace_path=None
        )
        sandbox_service.delete_sandbox.assert_not_called()

    @pytest.mark.asyncio
    async def test_required_archive_failure_keeps_sandbox(self):
        # archive_conversation_workspace returns False (REQUIRED archive failed).
        sandbox_service, info_service, db_session, httpx_client = self._deps(
            0, archived=False
        )
        conv = uuid4()
        await _finalize_sandbox_delete(
            sandbox_service, info_service, 'sbx-1', db_session, httpx_client, conv
        )
        # Sandbox + runtime kept for the idle reap: no count check, no delete.
        sandbox_service.archive_conversation_workspace.assert_awaited_once()
        info_service.count_conversations_by_sandbox_id.assert_not_called()
        sandbox_service.delete_sandbox.assert_not_called()

    @pytest.mark.asyncio
    async def test_forwards_pinned_workspace_path(self):
        sandbox_service, info_service, db_session, httpx_client = self._deps(0)
        conv = uuid4()
        await _finalize_sandbox_delete(
            sandbox_service,
            info_service,
            'sbx-1',
            db_session,
            httpx_client,
            conv,
            workspace_path='/home/openhands/workspace/' + conv.hex,
        )
        # The path pinned at creation is forwarded to the capture verbatim.
        sandbox_service.archive_conversation_workspace.assert_awaited_once_with(
            'sbx-1',
            conversation_id=conv.hex,
            workspace_path='/home/openhands/workspace/' + conv.hex,
        )
