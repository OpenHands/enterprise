import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import String, Uuid, cast, false, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.utils.sql_utils import Base, UtcDateTime

logger = logging.getLogger(__name__)
DELETION_MARKER = 'conversation_deleted.json'
_SCHEMA = 'openhands.trajectory.lifecycle.v1'
_CODE = 'lifecycle:conversation_deleted'


class StoredTrajectoryLifecycle(Base):
    __tablename__ = 'trajectory_lifecycle_outbox'

    owner: Mapped[str] = mapped_column(primary_key=True)
    conversation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    ready_at: Mapped[datetime] = mapped_column(UtcDateTime, server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    failures: Mapped[int] = mapped_column(server_default=text('0'))
    blocked: Mapped[bool] = mapped_column(server_default=false())
    reason: Mapped[str | None]


def enrolled_conversations() -> set[UUID]:
    conversations = set()
    for candidate in os.environ.get('OPENHANDS_TRAJECTORY_CLOUD_IDS', '').split(','):
        try:
            conversations.add(UUID(candidate.strip()))
        except ValueError:
            continue
    return conversations


def encode_deletion_marker(conversation_id: UUID, deleted_at: datetime) -> bytes:
    timestamp = deleted_at.astimezone(UTC).isoformat(timespec='microseconds')
    return json.dumps(
        {
            'schema': _SCHEMA,
            'conversation_id': str(conversation_id),
            'code': _CODE,
            'deleted_at': timestamp.removesuffix('+00:00') + 'Z',
        },
        sort_keys=True,
        separators=(',', ':'),
    ).encode()


async def register_trajectory_owners(
    session: AsyncSession, owners: list[dict[str, str | UUID]]
) -> None:
    if owners:
        await session.execute(
            insert(StoredTrajectoryLifecycle).values(owners).on_conflict_do_nothing()
        )


async def publish_next_lifecycle(
    publish: Callable[[str, UUID, datetime], Awaitable[None]],
    *,
    now: datetime | None = None,
) -> bool:
    from openhands.app_server.event_callback.trajectory_ingress_outbox import (
        _MAX_FAILURES,
        _PUBLISH_TIMEOUT,
        _publication_retry_delay,
        _publish_failure,
        ingress_sessions,
    )

    marker = StoredTrajectoryLifecycle
    conversation = StoredConversationMetadata
    sessions = await ingress_sessions()
    async with sessions.begin() as session:
        selected = (
            await session.execute(
                select(marker, conversation.deleted_at)
                .join(
                    conversation,
                    conversation.conversation_id
                    == cast(marker.conversation_id, String),
                )
                .where(
                    conversation.deleted_at.is_not(None),
                    marker.published_at.is_(None),
                    ~marker.blocked,
                    marker.ready_at <= (now or datetime.now(UTC)),
                )
                .order_by(marker.ready_at, marker.conversation_id, marker.owner)
                .limit(1)
                .with_for_update(of=marker, skip_locked=True)
            )
        ).one_or_none()
        if selected is None:
            return False
        entry, deleted_at = selected
        try:
            async with asyncio.timeout(_PUBLISH_TIMEOUT):
                await publish(entry.owner, entry.conversation_id, deleted_at)
        except Exception as exc:
            entry.failures += 1
            terminal, entry.reason = _publish_failure(exc)
            entry.blocked = terminal or isinstance(exc, ValueError)
            delay = _publication_retry_delay(
                exc, entry.failures, entry.failures >= _MAX_FAILURES
            )
            entry.ready_at = (now or datetime.now(UTC)) + delay
            if entry.blocked or entry.failures in (1, 4, _MAX_FAILURES):
                logger.warning(
                    'Trajectory lifecycle marker upload failed (%s, attempts=%d, blocked=%s)',
                    entry.reason,
                    entry.failures,
                    entry.blocked,
                    extra={'conversation_id': str(entry.conversation_id)},
                )
        else:
            entry.published_at = now or datetime.now(UTC)
            entry.reason = None
    return True
