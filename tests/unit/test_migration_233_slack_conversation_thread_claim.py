"""Real-DB test for migration 233: Slack thread claims.

Threads with one row become active; rows of threads that already have several
are kept exactly as they are. Rows inserted without a status, as code older
than 233 does during a rolling deployment, default to active and are held to
one per thread. Existing rows get no heartbeat or create permission, and a
downgrade removes only the Slack claim columns and index.
"""

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from tests import postgres_testdb

# A row as code older than 233 inserts it: no status.
INSERT_ROW = text(
    'INSERT INTO slack_conversation '
    '(conversation_id, channel_id, keycloak_user_id, parent_id, v1_enabled) '
    "VALUES (:conversation_id, 'C0SYNTH01', 'kc-owner', :parent_id, true)"
)
DUPLICATED = '1700000000.000100'
SINGLE = '1700000000.000200'


def _columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('slack_conversation')}


def _indexes(engine: Engine) -> set[str]:
    return {i['name'] for i in inspect(engine).get_indexes('slack_conversation')}


CLAIM_COLUMNS = {'status', 'start_task_id', 'heartbeat_at', 'create_started_at'}


def _rows(engine: Engine) -> list[tuple]:
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                text(
                    'SELECT conversation_id, parent_id, status, start_task_id, '
                    'heartbeat_at, create_started_at '
                    'FROM slack_conversation ORDER BY id'
                )
            )
        ]


def test_upgrade_marks_single_rows_active_and_keeps_duplicated_threads(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '232'
    )
    with engine.begin() as conn:
        for conversation_id, parent_id in (
            ('conv-dup-1', DUPLICATED),
            ('conv-dup-2', DUPLICATED),
            ('conv-single', SINGLE),
            ('conv-no-thread', None),
        ):
            conn.execute(
                INSERT_ROW,
                {'conversation_id': conversation_id, 'parent_id': parent_id},
            )
    assert CLAIM_COLUMNS.isdisjoint(_columns(engine))

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '233'
    )

    assert CLAIM_COLUMNS <= _columns(engine)
    assert _rows(engine) == [
        ('conv-dup-1', DUPLICATED, None, None, None, None),
        ('conv-dup-2', DUPLICATED, None, None, None, None),
        ('conv-single', SINGLE, 'active', None, None, None),
        ('conv-no-thread', None, None, None, None, None),
    ]
    assert 'uq_slack_conversation_thread' in _indexes(engine)

    # Older code inserting another row for the single thread is refused.
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(
            INSERT_ROW, {'conversation_id': 'conv-old-writer', 'parent_id': SINGLE}
        )
    assert [r[0] for r in _rows(engine) if r[1] == SINGLE] == ['conv-single']


def test_status_omitted_by_older_code_defaults_to_active_and_is_unique(
    engine: Engine,
):
    parent_id = '1700000000.000300'
    with engine.begin() as conn:
        conn.execute(INSERT_ROW, {'conversation_id': 'conv-a', 'parent_id': parent_id})

    assert [r[2] for r in _rows(engine) if r[1] == parent_id] == ['active']

    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(INSERT_ROW, {'conversation_id': 'conv-b', 'parent_id': parent_id})


def test_downgrade_drops_only_the_claim_columns_and_index(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    before = _columns(engine)

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '232'
    )

    assert _columns(engine) == before - CLAIM_COLUMNS
    assert 'uq_slack_conversation_thread' not in _indexes(engine)
    # The Azure DevOps login revision below stays applied.
    with engine.connect() as conn:
        assert conn.scalar(text('SELECT version_num FROM alembic_version')) == '232'
