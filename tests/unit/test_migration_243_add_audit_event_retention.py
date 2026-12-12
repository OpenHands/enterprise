"""Real-DB test for migration 243: the audit_event delete guard and the retention."""

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests import postgres_testdb


def _instance_settings_columns(engine: Engine) -> set[str]:
    return {
        column['name'] for column in inspect(engine).get_columns('instance_settings')
    }


def test_audit_events_cannot_be_deleted_outside_the_retention_job(engine: Engine):
    # Arrange
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO audit_event'
                ' (event_id, action, category, outcome, actor_type, source)'
                " VALUES (gen_random_uuid(), 'org.secret.created', 'secret',"
                " 'success', 'user', 'app')"
            )
        )

    # Act / Assert
    with pytest.raises(DBAPIError, match='retention job'), engine.begin() as conn:
        conn.execute(text('DELETE FROM audit_event'))


def test_migration_can_be_rolled_back_and_applied_again(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '242'
    )
    columns_after_downgrade = _instance_settings_columns(engine)
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '243'
    )

    # Assert
    assert 'audit_log_retention_days' not in columns_after_downgrade
    assert 'audit_log_retention_days' in _instance_settings_columns(engine)
