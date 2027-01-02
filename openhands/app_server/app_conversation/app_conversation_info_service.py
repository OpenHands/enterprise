import asyncio
from abc import ABC, abstractmethod
from datetime import datetime
from uuid import UUID

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
    AppConversationInfoPage,
    AppConversationSortOrder,
    ConversationTitleGeneration,
)
from openhands.app_server.services.injector import Injector
from openhands.sdk import ConversationStats
from openhands.sdk.event import ConversationStateUpdateEvent
from openhands.sdk.utils.models import DiscriminatedUnionMixin


class AppConversationInfoService(ABC):
    """Service for accessing info on conversations without their current status."""

    @abstractmethod
    async def search_app_conversation_info(
        self,
        title__contains: str | None = None,
        created_at__gte: datetime | None = None,
        created_at__lt: datetime | None = None,
        updated_at__gte: datetime | None = None,
        updated_at__lt: datetime | None = None,
        sandbox_id__eq: str | None = None,
        tags__contains: dict[str, str] | None = None,
        flavor__eq: str | None = None,
        flavor__isnull: bool | None = None,
        sort_order: AppConversationSortOrder = AppConversationSortOrder.CREATED_AT_DESC,
        page_id: str | None = None,
        limit: int = 100,
        include_sub_conversations: bool = False,
    ) -> AppConversationInfoPage:
        """Search for sandboxed conversations."""

    @abstractmethod
    async def count_app_conversation_info(
        self,
        title__contains: str | None = None,
        created_at__gte: datetime | None = None,
        created_at__lt: datetime | None = None,
        updated_at__gte: datetime | None = None,
        updated_at__lt: datetime | None = None,
        sandbox_id__eq: str | None = None,
        tags__contains: dict[str, str] | None = None,
        flavor__eq: str | None = None,
        flavor__isnull: bool | None = None,
    ) -> int:
        """Count sandboxed conversations."""

    @abstractmethod
    async def get_app_conversation_info(
        self, conversation_id: UUID
    ) -> AppConversationInfo | None:
        """Get a single conversation info, returning None if missing."""

    async def batch_get_app_conversation_info(
        self, conversation_ids: list[UUID]
    ) -> list[AppConversationInfo | None]:
        """Get a batch of conversation info, return None for any missing."""
        return await asyncio.gather(
            *[
                self.get_app_conversation_info(conversation_id)
                for conversation_id in conversation_ids
            ]
        )

    @abstractmethod
    async def is_app_conversation_deleted(self, conversation_id: UUID) -> bool:
        """Return whether the conversation existed and was deleted."""

    @abstractmethod
    async def delete_app_conversation_info(self, conversation_id: UUID) -> bool:
        """Delete a conversation info from the database.

        Args:
            conversation_id: The ID of the conversation to delete.

        Returns True if the conversation was deleted successfully, False otherwise.
        """

    @abstractmethod
    async def get_sub_conversation_ids(
        self, parent_conversation_id: UUID
    ) -> list[UUID]:
        """Get all sub-conversation IDs for a given parent conversation.

        Args:
            parent_conversation_id: The ID of the parent conversation

        Returns:
            List of sub-conversation IDs
        """

    @abstractmethod
    async def count_conversations_by_sandbox_id(self, sandbox_id: str) -> int:
        """Count V1 conversations that reference the given sandbox.

        Used to decide whether a sandbox can be safely deleted when a
        conversation is removed (only delete if count is 0).
        """

    # Mutators

    @abstractmethod
    async def save_app_conversation_info(
        self, info: AppConversationInfo, *, preserve_title: bool = False
    ) -> AppConversationInfo:
        """Store the sandboxed conversation info object given.

        ``preserve_title`` leaves an existing title and generation state untouched.
        Return the stored info
        """

    async def create_app_conversation_info(self, info: AppConversationInfo) -> bool:
        """Store ``info`` only if no row exists for its id; return whether it was stored.

        A writer that found no row must not overwrite one another writer saved
        in the meantime. Implementations backed by a database insert atomically.
        """
        if await self.get_app_conversation_info(info.id) is not None:
            return False
        await self.save_app_conversation_info(info)
        return True

    @abstractmethod
    async def process_stats_event(
        self,
        event: ConversationStateUpdateEvent,
        conversation_id: UUID,
    ) -> None:
        """Process a stats event and update conversation statistics.

        Args:
            event: The ConversationStateUpdateEvent with key='stats'
            conversation_id: The ID of the conversation to update
        """

    @abstractmethod
    async def update_conversation_statistics(
        self,
        conversation_id: UUID,
        stats: ConversationStats,
        event_timestamp: datetime | None = None,
    ) -> None:
        """Update persisted statistics from a ConversationStats snapshot."""

    @abstractmethod
    async def update_execution_status(
        self,
        conversation_id: UUID,
        execution_status: str,
    ) -> None:
        """Update the execution status for a conversation.

        Args:
            conversation_id: The ID of the conversation to update
            execution_status: The new execution status value
        """

    @abstractmethod
    async def update_title(
        self,
        conversation_id: UUID,
        title: str,
    ) -> None:
        """Update only the title of a conversation.

        Unlike ``save_app_conversation_info`` this must not rewrite any other
        column, so it cannot revert concurrent updates (e.g. statistics).

        Args:
            conversation_id: The ID of the conversation to update
            title: The new title
        """

    @abstractmethod
    async def complete_title_generation(
        self, conversation_id: UUID, generation: ConversationTitleGeneration
    ) -> bool:
        """Settle a pending title only if it has not been renamed or deleted."""


class AppConversationInfoServiceInjector(
    DiscriminatedUnionMixin, Injector[AppConversationInfoService], ABC
):
    pass
