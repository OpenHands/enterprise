"""Real-DB test for migration 237: the append-only audit_event table."""

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests import postgres_testdb


def test_audit_events_cannot_be_changed_once_written(engine: Engine):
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
    with pytest.raises(DBAPIError, match='append-only'), engine.begin() as conn:
        conn.execute(text("UPDATE audit_event SET actor_email = 'eve@acme.org'"))


def test_migration_can_be_rolled_back_and_applied_again(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '236'
    )
    tables_after_downgrade = inspect(engine).get_table_names()
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '237'
    )

    # Assert
    assert 'audit_event' not in tables_after_downgrade
    assert 'audit_event' in inspect(engine).get_table_names()
