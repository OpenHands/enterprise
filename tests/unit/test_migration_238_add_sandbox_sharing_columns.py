"""Real-DB test for migration 238: the profile a sandbox was started with, and
whether a start task's launch fell back to a new sandbox."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _columns(engine: Engine, table: str) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns(table)}


def test_upgrade_adds_nullable_columns_that_existing_rows_leave_empty(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '237'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO v1_remote_sandbox (id, sandbox_spec_id) VALUES ('s1', 'img:1')"
            )
        )
        conn.execute(
            text(
                'INSERT INTO app_conversation_start_task '
                '(id, created_by_user_id, request) '
                "VALUES (gen_random_uuid(), 'user', '{}')"
            )
        )

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '238'
    )

    # Assert
    with engine.connect() as conn:
        profile = conn.execute(
            text("SELECT agent_profile_id FROM v1_remote_sandbox WHERE id = 's1'")
        ).scalar_one()
        fallback = conn.execute(
            text('SELECT sandbox_reuse_fallback FROM app_conversation_start_task')
        ).scalar_one()
    assert profile is None
    assert fallback is None


def test_downgrade_drops_both_columns(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '237'
    )

    # Assert
    assert 'agent_profile_id' not in _columns(engine, 'v1_remote_sandbox')
    assert 'sandbox_reuse_fallback' not in _columns(
        engine, 'app_conversation_start_task'
    )
