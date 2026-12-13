"""Real-DB test for migration 243: the request ID of an audit event."""

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def test_events_recorded_before_the_migration_keep_no_request_id(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '242'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO audit_event'
                ' (event_id, action, category, outcome, actor_type, source)'
                " VALUES (gen_random_uuid(), 'org.secret.created', 'secret',"
                " 'success', 'user', 'app')"
            )
        )

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '243'
    )

    # Assert
    with engine.begin() as conn:
        request_ids = conn.execute(text('SELECT request_id FROM audit_event')).all()
    assert request_ids == [(None,)]
