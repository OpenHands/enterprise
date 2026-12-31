# pyright: reportArgumentType=false, reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
"""SQL implementation of AppConversationStartTaskService.

This implementation provides CRUD operations for conversation start tasks focused purely
on SQL operations:
- Direct database access without permission checks
- Batch operations for efficient data retrieval
- Full async/await support using SQL async sessions

Security and permission checks are handled by wrapper services.

Key components:
- SQLAppConversationStartTaskService: Main service class implementing all operations
- SQLAppConversationStartTaskServiceInjector: Dependency injection resolver for FastAPI
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import AsyncGenerator, cast
from uuid import UUID

from fastapi import Request
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.agent_server.models import utc_now
from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskPage,
    AppConversationStartTaskSortOrder,
    AppConversationStartTaskStatus,
    ConversationTitleGeneration,
)
from openhands.app_server.app_conversation.app_conversation_start_task_service import (
    AppConversationStartTaskService,
    AppConversationStartTaskServiceInjector,
)
from openhands.app_server.sandbox.sandbox_store import REMOTE_BACKEND, StoredSandbox
from openhands.app_server.services.injector import InjectorState
from openhands.app_server.utils.sql_utils import (
    Base,
    UtcDateTime,
    create_json_type_decorator,
    row2dict,
)

logger = logging.getLogger(__name__)


class StoredAppConversationStartTask(Base):
    __tablename__ = 'app_conversation_start_task'

    id: Mapped[UUID] = mapped_column(primary_key=True)
    created_by_user_id: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[AppConversationStartTaskStatus | None] = mapped_column(
        Enum(AppConversationStartTaskStatus), nullable=True
    )
    detail: Mapped[str | None] = mapped_column(String, nullable=True)
    app_conversation_id: Mapped[UUID | None] = mapped_column(nullable=True)
    sandbox_id: Mapped[str | None] = mapped_column(String, nullable=True)
    sandbox_from_warm_pool: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    sandbox_reuse_fallback: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    agent_server_url: Mapped[str | None] = mapped_column(String, nullable=True)
    title_generation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    git_provider_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey('auth_providers.id', ondelete='SET NULL'),
        nullable=True,
    )
    request: Mapped[AppConversationStartRequest] = mapped_column(
        create_json_type_decorator(AppConversationStartRequest)
    )
    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        UtcDateTime, onupdate=func.now(), index=True
    )
    # Soft-delete marker: when set, the start task is hidden from all reads but
    # the row is retained (kept in lock-step with conversation soft-delete).
    deleted_at: Mapped[datetime | None] = mapped_column(
        UtcDateTime, nullable=True, index=True
    )


class StoredWorkspaceAssignment(Base):
    __tablename__ = 'v1_workspace_assignment'

    sandbox_id: Mapped[str] = mapped_column(
        Text, ForeignKey('v1_remote_sandbox.id', ondelete='CASCADE'), primary_key=True
    )
    start_id: Mapped[UUID] = mapped_column(primary_key=True)
    app_conversation_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(DateTime)
    allocated: Mapped[bool]


@dataclass
class SQLAppConversationStartTaskService(AppConversationStartTaskService):
    """SQL implementation of AppConversationStartTaskService focused on db operations.

    This allows storing and retrieving conversation start tasks from the database.
    """

    session: AsyncSession
    user_id: str | None = None

    async def search_app_conversation_start_tasks(
        self,
        conversation_id__eq: UUID | None = None,
        created_at__gte: datetime | None = None,
        sort_order: AppConversationStartTaskSortOrder = AppConversationStartTaskSortOrder.CREATED_AT_DESC,
        page_id: str | None = None,
        limit: int = 100,
    ) -> AppConversationStartTaskPage:
        """Search for conversation start tasks."""
        query = select(StoredAppConversationStartTask).where(
            StoredAppConversationStartTask.deleted_at.is_(None)
        )

        # Apply user filter if user_id is set
        if self.user_id:
            query = query.where(
                StoredAppConversationStartTask.created_by_user_id == self.user_id
            )

        # Apply conversation_id filter
        if conversation_id__eq is not None:
            query = query.where(
                StoredAppConversationStartTask.app_conversation_id
                == conversation_id__eq
            )

        # Apply created_at__gte filter
        if created_at__gte is not None:
            query = query.where(
                StoredAppConversationStartTask.created_at >= created_at__gte
            )

        # Add sort order
        if sort_order == AppConversationStartTaskSortOrder.CREATED_AT:
            query = query.order_by(StoredAppConversationStartTask.created_at)
        elif sort_order == AppConversationStartTaskSortOrder.CREATED_AT_DESC:
            query = query.order_by(StoredAppConversationStartTask.created_at.desc())
        elif sort_order == AppConversationStartTaskSortOrder.UPDATED_AT:
            query = query.order_by(StoredAppConversationStartTask.updated_at)
        elif sort_order == AppConversationStartTaskSortOrder.UPDATED_AT_DESC:
            query = query.order_by(StoredAppConversationStartTask.updated_at.desc())

        # Apply pagination
        if page_id is not None:
            try:
                offset = int(page_id)
                query = query.offset(offset)
            except ValueError:
                # If page_id is not a valid integer, start from beginning
                offset = 0
        else:
            offset = 0

        # Apply limit and get one extra to check if there are more results
        query = query.limit(limit + 1)

        result = await self.session.execute(query)
        rows = result.scalars().all()

        # Check if there are more results
        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]

        items = [AppConversationStartTask.model_validate(row2dict(row)) for row in rows]

        # Calculate next page ID
        next_page_id = None
        if has_more:
            next_page_id = str(offset + limit)

        return AppConversationStartTaskPage(items=items, next_page_id=next_page_id)

    async def count_app_conversation_start_tasks(
        self,
        conversation_id__eq: UUID | None = None,
        created_at__gte: datetime | None = None,
    ) -> int:
        """Count conversation start tasks."""
        query = select(func.count(StoredAppConversationStartTask.id)).where(
            StoredAppConversationStartTask.deleted_at.is_(None)
        )

        # Apply user filter if user_id is set
        if self.user_id:
            query = query.where(
                StoredAppConversationStartTask.created_by_user_id == self.user_id
            )

        # Apply conversation_id filter
        if conversation_id__eq is not None:
            query = query.where(
                StoredAppConversationStartTask.app_conversation_id
                == conversation_id__eq
            )

        # Apply created_at__gte filter
        if created_at__gte is not None:
            query = query.where(
                StoredAppConversationStartTask.created_at >= created_at__gte
            )

        result = await self.session.execute(query)
        count = result.scalar()
        return count or 0

    async def batch_get_app_conversation_start_tasks(
        self, task_ids: list[UUID]
    ) -> list[AppConversationStartTask | None]:
        """Get a batch of start tasks, return None for any missing."""
        if not task_ids:
            return []

        query = select(StoredAppConversationStartTask).where(
            StoredAppConversationStartTask.id.in_(task_ids),
            StoredAppConversationStartTask.deleted_at.is_(None),
        )
        if self.user_id:
            query = query.where(
                StoredAppConversationStartTask.created_by_user_id == self.user_id
            )

        result = await self.session.execute(query)
        tasks_by_id = {task.id: task for task in result.scalars().all()}

        # Return tasks in the same order as requested, with None for missing ones
        return [
            (
                AppConversationStartTask.model_validate(row2dict(tasks_by_id[task_id]))
                if task_id in tasks_by_id
                else None
            )
            for task_id in task_ids
        ]

    async def get_app_conversation_start_task(
        self, task_id: UUID
    ) -> AppConversationStartTask | None:
        """Get a single start task, returning None if missing."""
        query = select(StoredAppConversationStartTask).where(
            StoredAppConversationStartTask.id == task_id,
            StoredAppConversationStartTask.deleted_at.is_(None),
        )
        if self.user_id:
            query = query.where(
                StoredAppConversationStartTask.created_by_user_id == self.user_id
            )

        result = await self.session.execute(query)
        stored_task = result.scalar_one_or_none()
        if stored_task:
            return AppConversationStartTask.model_validate(row2dict(stored_task))
        return None

    async def save_app_conversation_start_task(
        self, task: AppConversationStartTask
    ) -> AppConversationStartTask:
        existing = await self.session.get(StoredAppConversationStartTask, task.id)
        if self.user_id:
            assert existing is None or existing.created_by_user_id == self.user_id
        task.updated_at = utc_now()
        values = task.model_dump()
        values['title_generation'] = (
            task.title_generation.model_dump(mode='json')
            if task.title_generation
            else None
        )
        if existing is not None:
            # The title worker owns this field after the initial insert.
            values.pop('title_generation')
        if task.sandbox_id and os.getenv(
            'RUNTIME_DIRECT_CAPTURE_ENABLED', ''
        ).lower() in (
            'true',
            '1',
        ):
            await self._save_workspace_assignment(task, task.sandbox_id, existing)
        await self.session.merge(StoredAppConversationStartTask(**values))
        await self.session.commit()
        return task

    async def _save_workspace_assignment(
        self,
        task: AppConversationStartTask,
        sandbox_id: str,
        existing: StoredAppConversationStartTask | None,
    ) -> None:
        assignment = StoredWorkspaceAssignment
        new_assignment = existing is None or existing.sandbox_id != sandbox_id
        if new_assignment:
            previous_start = existing.created_at if existing is not None else None
            created_at = previous_start or task.created_at
            if created_at.tzinfo is not None:
                created_at = created_at.astimezone(UTC).replace(tzinfo=None)
            source = select(
                StoredSandbox.id,
                literal(task.id),
                literal(created_at),
                literal(task.sandbox_from_warm_pool is not None),
            ).where(
                StoredSandbox.id == sandbox_id, StoredSandbox.backend == REMOTE_BACKEND
            )
            await self.session.execute(
                insert(assignment)
                .from_select(
                    ('sandbox_id', 'start_id', 'created_at', 'allocated'), source
                )
                .on_conflict_do_nothing()
            )

        if (
            task.status == AppConversationStartTaskStatus.READY
            and task.app_conversation_id is not None
            and (
                existing is None
                or new_assignment
                or existing.status != task.status
                or existing.app_conversation_id != task.app_conversation_id
            )
        ):
            await self.session.execute(
                update(assignment)
                .where(
                    assignment.sandbox_id == sandbox_id,
                    assignment.start_id == task.id,
                    assignment.app_conversation_id.is_(None),
                )
                .values(app_conversation_id=task.app_conversation_id)
            )

    async def update_title_generation(
        self, task_id: UUID, generation: ConversationTitleGeneration
    ) -> None:
        query = update(StoredAppConversationStartTask).where(
            StoredAppConversationStartTask.id == task_id,
            StoredAppConversationStartTask.deleted_at.is_(None),
            StoredAppConversationStartTask.title_generation['status'].as_string()
            == 'pending',
        )
        if self.user_id:
            query = query.where(
                StoredAppConversationStartTask.created_by_user_id == self.user_id
            )
        await self.session.execute(
            query.values(
                title_generation=generation.model_dump(mode='json'),
                updated_at=utc_now(),
            )
        )
        await self.session.commit()

    async def delete_app_conversation_start_tasks(self, conversation_id: UUID) -> bool:
        """Soft-delete all start tasks associated with a conversation.

        Marks ``deleted_at`` (rather than removing rows) to stay in lock-step with
        conversation soft-delete: rows are retained for audit/reconciliation but
        hidden from every read path.

        Args:
            conversation_id: The ID of the conversation to soft-delete tasks for.
        """
        from sqlalchemy import update

        # Build secure soft-delete query with user filter if user_id is set
        update_query = (
            update(StoredAppConversationStartTask)
            .where(
                StoredAppConversationStartTask.app_conversation_id == conversation_id,
                StoredAppConversationStartTask.deleted_at.is_(None),
            )
            .values(deleted_at=utc_now())
        )

        if self.user_id:
            update_query = update_query.where(
                StoredAppConversationStartTask.created_by_user_id == self.user_id
            )

        result = cast(CursorResult, await self.session.execute(update_query))

        # Return True if any rows were affected
        return result.rowcount > 0

    async def delete_start_tasks_older_than(
        self, cutoff: datetime, batch_size: int | None = None
    ) -> int:
        """Delete all start tasks older than the given cutoff, regardless of user.

        This is intended for the periodic cleanup CronJob that purges stale
        start-task rows. It deliberately ignores ``user_id`` so it can run
        unscoped.

        When ``batch_size`` is set, the delete is performed in batches of that
        size, each in its own transaction. This bounds the work done per
        transaction, limits lock-table entry consumption, and allows autovacuum
        to reclaim dead tuples incrementally — important when purging a large
        backlog on the first run.

        Args:
            cutoff: Rows with ``created_at`` strictly before this value are deleted.
            batch_size: If set, delete in batches of this many rows per commit.
                If None, delete all matching rows in a single statement.

        Returns:
            The number of rows deleted.
        """
        from sqlalchemy import delete, select

        if batch_size is None:
            delete_query = delete(StoredAppConversationStartTask).where(
                StoredAppConversationStartTask.created_at < cutoff
            )
            result = cast(CursorResult, await self.session.execute(delete_query))
            await self.session.commit()
            return result.rowcount

        total_deleted = 0
        while True:
            # Select the IDs of the next batch to delete: postgres has no
            # DELETE ... LIMIT.
            id_query = (
                select(StoredAppConversationStartTask.id)
                .where(StoredAppConversationStartTask.created_at < cutoff)
                .order_by(StoredAppConversationStartTask.created_at)
                .limit(batch_size)
            )
            ids = [row[0] for row in (await self.session.execute(id_query)).all()]
            if not ids:
                break

            result = cast(
                CursorResult,
                await self.session.execute(
                    delete(StoredAppConversationStartTask).where(
                        StoredAppConversationStartTask.id.in_(ids)
                    )
                ),
            )
            await self.session.commit()
            total_deleted += result.rowcount

        return total_deleted


class SQLAppConversationStartTaskServiceInjector(
    AppConversationStartTaskServiceInjector
):
    async def inject(
        self, state: InjectorState, request: Request | None = None
    ) -> AsyncGenerator[AppConversationStartTaskService, None]:
        # Define inline to prevent circular lookup
        from openhands.app_server.config import (
            get_db_session,
            get_user_context,
        )

        async with (
            get_user_context(state, request) as user_context,
            get_db_session(state, request) as db_session,
        ):
            user_id = await user_context.get_user_id()
            service = SQLAppConversationStartTaskService(
                session=db_session, user_id=user_id
            )
            yield service
