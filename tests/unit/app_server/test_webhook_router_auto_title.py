"""Tests for SetTitleCallbackProcessor registration in webhook_router.

This module tests that SetTitleCallbackProcessor is correctly registered
for new conversations created via the /webhooks/conversations endpoint,
enabling auto-titling for automation runs and SDK-created conversations.
"""

from contextlib import asynccontextmanager
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.agent_server.models import ConversationInfo, Success
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    SQLAppConversationInfoService,
)
from openhands.app_server.app_conversation.start_title import pending_start_title
from openhands.app_server.event_callback.event_callback_models import EventCallback
from openhands.app_server.event_callback.set_title_callback_processor import (
    SetTitleCallbackProcessor,
)
from openhands.app_server.event_callback.webhook_router import on_conversation_update
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.user.specifiy_user_context import SpecifyUserContext
from openhands.sdk.conversation import ConversationExecutionStatus


@pytest.fixture
async def async_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    """Create an async session for testing."""
    async_session_maker = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )

    async with async_session_maker() as db_session:
        yield db_session


@pytest.fixture
def app_conversation_info_service(
    async_session,
) -> SQLAppConversationInfoService:
    """Create a SQLAppConversationInfoService instance for testing."""
    return SQLAppConversationInfoService(
        db_session=async_session, user_context=SpecifyUserContext(user_id='user_123')
    )


@pytest.fixture
def sandbox_record() -> SandboxRecord:
    """Create a test sandbox info."""
    return SandboxRecord(
        id='sandbox_123',
        created_by_user_id='user_123',
    )


@pytest.fixture
def mock_conversation_info() -> ConversationInfo:
    """Create a mock ConversationInfo with agent and llm model."""
    conversation_info = MagicMock(spec=ConversationInfo)
    conversation_info.id = uuid4()
    conversation_info.execution_status = ConversationExecutionStatus.RUNNING

    # Mock agent.llm.model structure
    conversation_info.agent = MagicMock()
    conversation_info.agent.llm = MagicMock()
    conversation_info.agent.llm.model = 'gpt-4'

    # Mock stats.get_combined_metrics() structure
    conversation_info.stats = MagicMock()
    conversation_info.stats.get_combined_metrics.return_value = None

    # Mock tags (required by on_conversation_update)
    conversation_info.tags = {}

    return conversation_info


class TestOnConversationUpdateAutoTitle:
    """Test SetTitleCallbackProcessor registration in on_conversation_update."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('settled', [None, 'generated', 'fallback', 'renamed'])
    async def test_lifecycle_webhook_preserves_start_title(
        self,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
        settled,
    ):
        service = app_conversation_info_service
        pending = pending_start_title('Fix checkout')
        original = AppConversationInfo(
            id=mock_conversation_info.id,
            title=pending.title,
            title_generation=pending,
            sandbox_id=sandbox_record.id,
            created_by_user_id=sandbox_record.created_by_user_id,
        )
        await service.save_app_conversation_info(original)
        stale = await service.get_app_conversation_info(original.id)
        generated = pending.model_copy(
            update={'status': 'generated', 'title': 'Checkout repair'}
        )
        expected = pending
        if settled == 'renamed':
            renamed = original.model_copy(
                update={'title': 'My checkout', 'title_generation': None}
            )
            await service.save_app_conversation_info(renamed)
            expected = None
        elif settled:
            expected = (
                generated
                if settled == 'generated'
                else pending.model_copy(update={'status': 'fallback'})
            )
            assert await service.complete_title_generation(original.id, expected)

        with patch(
            'openhands.app_server.event_callback.webhook_router.valid_conversation',
            return_value=stale,
        ):
            await on_conversation_update(
                mock_conversation_info, sandbox_record, service
            )

        saved = await service.get_app_conversation_info(original.id)
        assert saved.title_generation == expected
        assert saved.title == (expected.title if expected else 'My checkout')
        assert saved.llm_model == 'gpt-4'
        if settled is None:
            assert await service.complete_title_generation(original.id, generated)
            saved = await service.get_app_conversation_info(original.id)
            assert saved.title == generated.title
        elif settled == 'renamed':
            assert not await service.complete_title_generation(original.id, generated)

    @pytest.mark.asyncio
    async def test_lifecycle_webhook_keeps_user_tag_edits(
        self,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
    ):
        """A PAUSED payload with creation-time tags keeps the row's user tags."""
        service = app_conversation_info_service
        await service.save_app_conversation_info(
            AppConversationInfo(
                id=mock_conversation_info.id,
                title='Tagged conversation',
                sandbox_id=sandbox_record.id,
                created_by_user_id=sandbox_record.created_by_user_id,
                tags={
                    'tag1': 'edited',
                    'tag3': 'canvas',
                    'clientsource': 'agentcanvas',
                    'automationrunid': 'run-1',
                },
            )
        )
        existing = await service.get_app_conversation_info(mock_conversation_info.id)
        mock_conversation_info.execution_status = ConversationExecutionStatus.PAUSED
        mock_conversation_info.tags = {
            'tag1': 'original',
            'tag2': 'deleted',
            'clientsource': 'sdk',
            'automationrunid': 'run-2',
        }

        with patch(
            'openhands.app_server.event_callback.webhook_router.valid_conversation',
            return_value=existing,
        ):
            await on_conversation_update(
                mock_conversation_info, sandbox_record, service
            )

        saved = await service.get_app_conversation_info(mock_conversation_info.id)
        assert saved.tags == {
            'tag1': 'edited',
            'tag3': 'canvas',
            'clientsource': 'sdk',
            'automationrunid': 'run-2',
        }

    @pytest.mark.asyncio
    async def test_registers_set_title_callback_for_new_conversation(
        self,
        async_session,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
    ):
        """Test that SetTitleCallbackProcessor is registered for new conversations.

        Arrange:
            - Create a stub conversation (title=None, simulating new conversation)
        Act:
            - Call on_conversation_update webhook
        Assert:
            - SetTitleCallbackProcessor is registered via event_callback_service
        """
        # Arrange
        conversation_id = mock_conversation_info.id

        # Create stub conversation (simulating valid_conversation for new conversation)
        stub_conv = AppConversationInfo(
            id=conversation_id,
            title=None,  # None title indicates new conversation
            sandbox_id='sandbox_123',
            created_by_user_id='user_123',
        )

        # Track callback registrations
        saved_callbacks = []

        async def mock_save_event_callback(callback: EventCallback):
            saved_callbacks.append(callback)

        mock_event_callback_service = AsyncMock()
        mock_event_callback_service.save_event_callback = mock_save_event_callback

        @asynccontextmanager
        async def mock_get_event_callback_service(state, request=None):
            yield mock_event_callback_service

        # Act
        with (
            patch(
                'openhands.app_server.event_callback.webhook_router.valid_conversation',
                return_value=stub_conv,
            ),
            patch(
                'openhands.app_server.event_callback.webhook_router.get_event_callback_service',
                mock_get_event_callback_service,
            ),
        ):
            result = await on_conversation_update(
                conversation_info=mock_conversation_info,
                sandbox_record=sandbox_record,
                app_conversation_info_service=app_conversation_info_service,
            )

        # Assert
        assert isinstance(result, Success)

        # Verify SetTitleCallbackProcessor was registered
        assert len(saved_callbacks) == 1
        callback = saved_callbacks[0]
        assert callback.conversation_id == conversation_id
        assert callback.event_kind == 'MessageEvent'
        assert isinstance(callback.processor, SetTitleCallbackProcessor)

    @pytest.mark.asyncio
    async def test_does_not_register_callback_for_existing_conversation(
        self,
        async_session,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
    ):
        """Test that SetTitleCallbackProcessor is NOT registered for existing conversations.

        Arrange:
            - Create existing conversation with a title (not a stub)
        Act:
            - Call on_conversation_update webhook
        Assert:
            - SetTitleCallbackProcessor is NOT registered
        """
        # Arrange
        conversation_id = mock_conversation_info.id

        # Create existing conversation with title (not a new conversation)
        existing_conv = AppConversationInfo(
            id=conversation_id,
            title='Existing Title',  # Has title = not a new conversation
            sandbox_id='sandbox_123',
            created_by_user_id='user_123',
        )

        # Track callback registrations
        saved_callbacks = []

        async def mock_save_event_callback(callback: EventCallback):
            saved_callbacks.append(callback)

        mock_event_callback_service = AsyncMock()
        mock_event_callback_service.save_event_callback = mock_save_event_callback

        @asynccontextmanager
        async def mock_get_event_callback_service(state, request=None):
            yield mock_event_callback_service

        # Act
        with (
            patch(
                'openhands.app_server.event_callback.webhook_router.valid_conversation',
                return_value=existing_conv,
            ),
            patch(
                'openhands.app_server.event_callback.webhook_router.get_event_callback_service',
                mock_get_event_callback_service,
            ),
        ):
            result = await on_conversation_update(
                conversation_info=mock_conversation_info,
                sandbox_record=sandbox_record,
                app_conversation_info_service=app_conversation_info_service,
            )

        # Assert
        assert isinstance(result, Success)

        # Verify SetTitleCallbackProcessor was NOT registered
        assert len(saved_callbacks) == 0

    @pytest.mark.asyncio
    async def test_does_not_register_callback_for_deleting_conversation(
        self,
        async_session,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
    ):
        """Test that SetTitleCallbackProcessor is NOT registered for deleting conversations.

        Arrange:
            - Create a stub conversation (title=None)
            - Set execution_status to DELETING
        Act:
            - Call on_conversation_update webhook
        Assert:
            - Function returns early, no callback is registered
        """
        # Arrange
        conversation_id = mock_conversation_info.id

        # Create stub conversation
        stub_conv = AppConversationInfo(
            id=conversation_id,
            title=None,
            sandbox_id='sandbox_123',
            created_by_user_id='user_123',
        )

        # Set conversation to DELETING status
        mock_conversation_info.execution_status = ConversationExecutionStatus.DELETING

        # Track callback registrations
        saved_callbacks = []

        async def mock_save_event_callback(callback: EventCallback):
            saved_callbacks.append(callback)

        mock_event_callback_service = AsyncMock()
        mock_event_callback_service.save_event_callback = mock_save_event_callback

        @asynccontextmanager
        async def mock_get_event_callback_service(state, request=None):
            yield mock_event_callback_service

        # Act
        with (
            patch(
                'openhands.app_server.event_callback.webhook_router.valid_conversation',
                return_value=stub_conv,
            ),
            patch(
                'openhands.app_server.event_callback.webhook_router.get_event_callback_service',
                mock_get_event_callback_service,
            ),
        ):
            result = await on_conversation_update(
                conversation_info=mock_conversation_info,
                sandbox_record=sandbox_record,
                app_conversation_info_service=app_conversation_info_service,
            )

        # Assert - returns early for DELETING
        assert isinstance(result, Success)

        # Verify SetTitleCallbackProcessor was NOT registered (early return)
        assert len(saved_callbacks) == 0

    @pytest.mark.asyncio
    async def test_callback_uses_correct_user_id_from_sandbox(
        self,
        async_session,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
    ):
        """Test that the callback registration uses the user_id from sandbox_record.

        Arrange:
            - Create a stub conversation (title=None)
            - sandbox_record has specific user_id
        Act:
            - Call on_conversation_update webhook
        Assert:
            - InjectorState is created with sandbox_record.created_by_user_id
        """
        # Arrange
        conversation_id = mock_conversation_info.id

        # Create stub conversation
        stub_conv = AppConversationInfo(
            id=conversation_id,
            title=None,
            sandbox_id='sandbox_123',
            created_by_user_id='user_123',
        )

        # Track InjectorState creation
        captured_state = None

        @asynccontextmanager
        async def mock_get_event_callback_service(state, request=None):
            nonlocal captured_state
            captured_state = state
            mock_service = AsyncMock()
            mock_service.save_event_callback = AsyncMock()
            yield mock_service

        # Act
        with (
            patch(
                'openhands.app_server.event_callback.webhook_router.valid_conversation',
                return_value=stub_conv,
            ),
            patch(
                'openhands.app_server.event_callback.webhook_router.get_event_callback_service',
                mock_get_event_callback_service,
            ),
        ):
            result = await on_conversation_update(
                conversation_info=mock_conversation_info,
                sandbox_record=sandbox_record,
                app_conversation_info_service=app_conversation_info_service,
            )

        # Assert
        assert isinstance(result, Success)
        assert captured_state is not None

        # Verify the user context was set correctly
        from openhands.app_server.user.specifiy_user_context import USER_CONTEXT_ATTR

        user_context = getattr(captured_state, USER_CONTEXT_ATTR)
        # get_user_id() is async, so we need to await it
        user_id = await user_context.get_user_id()
        assert user_id == sandbox_record.created_by_user_id

    @pytest.mark.asyncio
    async def test_conversation_saved_before_callback_registration(
        self,
        async_session,
        app_conversation_info_service,
        sandbox_record,
        mock_conversation_info,
    ):
        """Test that conversation is saved before SetTitleCallbackProcessor is registered.

        This ensures the conversation exists in the database when the callback
        is later executed for title updates.

        Arrange:
            - Create a stub conversation (title=None)
        Act:
            - Call on_conversation_update webhook
        Assert:
            - Conversation is saved to database
            - Then SetTitleCallbackProcessor is registered
        """
        # Arrange
        conversation_id = mock_conversation_info.id

        # Create stub conversation
        stub_conv = AppConversationInfo(
            id=conversation_id,
            title=None,
            sandbox_id='sandbox_123',
            created_by_user_id='user_123',
        )

        # Track order of operations
        operation_order = []

        # A stub (no row yet) is stored with the insert-only path.
        original_save = app_conversation_info_service.create_app_conversation_info

        async def tracking_save(info):
            operation_order.append('save_conversation')
            return await original_save(info)

        async def mock_save_event_callback(callback):
            operation_order.append('save_callback')

        mock_event_callback_service = AsyncMock()
        mock_event_callback_service.save_event_callback = mock_save_event_callback

        @asynccontextmanager
        async def mock_get_event_callback_service(state, request=None):
            yield mock_event_callback_service

        # Act
        with (
            patch(
                'openhands.app_server.event_callback.webhook_router.valid_conversation',
                return_value=stub_conv,
            ),
            patch(
                'openhands.app_server.event_callback.webhook_router.get_event_callback_service',
                mock_get_event_callback_service,
            ),
            patch.object(
                app_conversation_info_service,
                'create_app_conversation_info',
                tracking_save,
            ),
        ):
            result = await on_conversation_update(
                conversation_info=mock_conversation_info,
                sandbox_record=sandbox_record,
                app_conversation_info_service=app_conversation_info_service,
            )

        # Assert
        assert isinstance(result, Success)

        # Verify order: conversation saved first, then callback registered
        assert operation_order == ['save_conversation', 'save_callback']
