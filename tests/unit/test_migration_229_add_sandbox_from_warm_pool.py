"""Real-DB test for migration 229: whether a start task's sandbox was warm."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _start_task_columns(engine: Engine) -> set[str]:
    columns = inspect(engine).get_columns('app_conversation_start_task')
    return {c['name'] for c in columns}


def test_upgrade_adds_a_nullable_flag_that_existing_start_tasks_leave_empty(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '228'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO app_conversation_start_task '
                '(id, created_by_user_id, request) '
                "VALUES (gen_random_uuid(), 'user', '{}')"
            )
        )
    assert 'sandbox_from_warm_pool' not in _start_task_columns(engine)

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '229'
    )

    with engine.connect() as conn:
        from_warm_pool = conn.execute(
            text('SELECT sandbox_from_warm_pool FROM app_conversation_start_task')
        ).scalar_one()
    assert from_warm_pool is None


def test_downgrade_drops_the_flag_column(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '228'
    )

    assert 'sandbox_from_warm_pool' not in _start_task_columns(engine)
