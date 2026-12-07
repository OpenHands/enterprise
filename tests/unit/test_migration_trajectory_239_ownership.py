import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select, text

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.event_callback.trajectory_lifecycle import (
    StoredTrajectoryLifecycle,
)
from tests import postgres_testdb


def test_empty_lifecycle_outbox_can_downgrade_and_reupgrade(engine, test_database):
    migrate = postgres_testdb.run_alembic
    server, database = test_database.server, test_database.name
    assert inspect(engine).has_table('trajectory_lifecycle_outbox')
    migrate(server, database, 'downgrade', '238')
    assert not inspect(engine).has_table('trajectory_lifecycle_outbox')
    assert inspect(engine).has_table('trajectory_ingress_outbox')
    migrate(server, database, 'upgrade', '239')
    assert inspect(engine).has_table('trajectory_lifecycle_outbox')
    with engine.connect() as conn:
        assert (
            conn.scalar(text('SELECT count(*) FROM trajectory_lifecycle_outbox')) == 0
        )


async def test_lifecycle_downgrade_waits_for_and_preserves_enrollment(
    async_session_maker, test_database
):
    retired, deleted = uuid4(), uuid4()
    enrollment = StoredTrajectoryLifecycle

    async def downgrade():
        with pytest.raises(
            postgres_testdb.PostgresUnavailableError, match='with enrollment evidence'
        ):
            await asyncio.to_thread(
                postgres_testdb.run_alembic,
                test_database.server,
                test_database.name,
                'downgrade',
                '238',
            )

    async with async_session_maker() as observer:
        version = await observer.scalar(text('SELECT version_num FROM alembic_version'))
        table_oid = await observer.scalar(
            text("SELECT 'trajectory_lifecycle_outbox'::regclass::oid")
        )
        async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
            async with async_session_maker.begin() as writer:
                writer.add_all(
                    [
                        StoredConversationMetadata(conversation_id=str(retired)),
                        StoredConversationMetadata(
                            conversation_id=str(deleted), deleted_at=datetime.now(UTC)
                        ),
                        enrollment(owner='retired-owner', conversation_id=retired),
                        enrollment(owner='pending-marker', conversation_id=deleted),
                    ]
                )
                await writer.flush()
                task = tasks.create_task(downgrade())
                while not await observer.scalar(
                    text(
                        'SELECT EXISTS (SELECT FROM pg_locks WHERE relation = :table_oid '
                        "AND mode = 'AccessExclusiveLock' AND NOT granted "
                        'AND database = (SELECT oid FROM pg_database '
                        'WHERE datname = current_database()))'
                    ),
                    {'table_oid': table_oid},
                ):
                    assert not task.done()
                    await asyncio.sleep(0.05)

        assert (
            await observer.scalar(text('SELECT version_num FROM alembic_version'))
            == version
        )
        rows = (
            await observer.execute(
                select(
                    enrollment.owner,
                    enrollment.conversation_id,
                    enrollment.published_at,
                )
            )
        ).all()
        assert set(rows) == {
            ('retired-owner', retired, None),
            ('pending-marker', deleted, None),
        }
