"""Real-DB test for migration 233: liveness columns for Slack thread claims.

Existing rows keep NULL in both columns, so pending rows from before 233 are
settled only from their start task. Code older than 233 writes neither column.
"""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb

COLUMNS = {'heartbeat_at', 'create_started_at'}


def _columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('slack_conversation')}


def test_upgrade_adds_nullable_columns_and_leaves_rows_unset(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '232'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO slack_conversation (conversation_id, channel_id, '
                'keycloak_user_id, parent_id, v1_enabled, status) VALUES '
                "('conv-pending', 'C0SYNTH01', 'kc-owner', '1700000000.000100', "
                "true, 'pending')"
            )
        )
    assert COLUMNS.isdisjoint(_columns(engine))

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '233'
    )

    assert COLUMNS <= _columns(engine)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                'SELECT status, heartbeat_at, create_started_at FROM slack_conversation'
            )
        ).one()
    assert tuple(row) == ('pending', None, None)


def test_older_code_inserts_without_the_columns(engine: Engine):
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO slack_conversation (conversation_id, channel_id, '
                'keycloak_user_id, parent_id, v1_enabled) VALUES '
                "('conv-old', 'C0SYNTH01', 'kc-owner', '1700000000.000200', true)"
            )
        )
        row = conn.execute(
            text(
                'SELECT status, heartbeat_at, create_started_at FROM slack_conversation'
            )
        ).one()
    assert tuple(row) == ('active', None, None)


def test_downgrade_drops_the_columns(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '232'
    )

    assert COLUMNS.isdisjoint(_columns(engine))
    assert 'status' in _columns(engine)
