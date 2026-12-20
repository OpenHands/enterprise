"""Real-DB test for migration 253: the org setting and the grants table.

Orgs that reach the endpoint today (the ``ENABLE_EXTERNAL_MCP`` flag is on for
them) keep it. No other org gets it.
"""

import uuid

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb

FLAG = 'ENABLE_EXTERNAL_MCP'


def _add_flag(engine: Engine, *, enabled: bool) -> int:
    with engine.begin() as conn:
        return conn.execute(
            text(
                'INSERT INTO feature_flags (key, enabled, created_at, updated_at) '
                'VALUES (:key, :enabled, now(), now()) RETURNING id'
            ),
            {'key': FLAG, 'enabled': enabled},
        ).scalar_one()


def _add_rule(
    engine: Engine,
    flag_id: int,
    effect: str,
    org_id: uuid.UUID | None = None,
    *,
    email_pattern: str | None = None,
):
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO feature_flag_rules '
                '(flag_id, effect, org_id, email_pattern, priority, created_at) '
                'VALUES (:flag_id, :effect, :org_id, :email_pattern, 0, now())'
            ),
            {
                'flag_id': flag_id,
                'effect': effect,
                'org_id': str(org_id) if org_id else None,
                'email_pattern': email_pattern,
            },
        )


def _migrate_from_252(engine: Engine, db: postgres_testdb.TestDatabase) -> None:
    """Orgs are created at head first: the downgrade keeps their rows."""
    postgres_testdb.run_alembic(db.server, db.name, 'downgrade', '252')
    assert 'external_agents_enabled' not in {
        c['name'] for c in inspect(engine).get_columns('org')
    }


def _upgrade(db: postgres_testdb.TestDatabase) -> None:
    postgres_testdb.run_alembic(db.server, db.name, 'upgrade', '253')


def _enabled(engine: Engine, org_id: uuid.UUID) -> bool:
    with engine.connect() as conn:
        return conn.execute(
            text('SELECT external_agents_enabled FROM org WHERE id = :id'),
            {'id': org_id},
        ).scalar_one()


def test_orgs_stay_off_when_the_instance_flag_has_no_row(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    org_id = create_org().id
    _migrate_from_252(engine, test_database)

    _upgrade(test_database)

    assert _enabled(engine, org_id) is False


def test_orgs_stay_off_when_the_instance_flag_is_off(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    org_id = create_org().id
    _migrate_from_252(engine, test_database)
    _add_flag(engine, enabled=False)

    _upgrade(test_database)

    assert _enabled(engine, org_id) is False


def test_every_org_keeps_access_when_the_flag_is_on_for_everyone(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    org_id = create_org().id
    _migrate_from_252(engine, test_database)
    _add_flag(engine, enabled=True)

    _upgrade(test_database)

    assert _enabled(engine, org_id) is True


def test_only_included_orgs_keep_access_when_the_flag_has_include_rules(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    included, other = create_org().id, create_org().id
    _migrate_from_252(engine, test_database)
    flag_id = _add_flag(engine, enabled=True)
    _add_rule(engine, flag_id, 'include', included)

    _upgrade(test_database)

    assert _enabled(engine, included) is True
    assert _enabled(engine, other) is False


def test_an_excluded_org_stays_off(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    excluded, other = create_org().id, create_org().id
    _migrate_from_252(engine, test_database)
    flag_id = _add_flag(engine, enabled=True)
    _add_rule(engine, flag_id, 'exclude', excluded)

    _upgrade(test_database)

    assert _enabled(engine, excluded) is False
    assert _enabled(engine, other) is True


def test_a_rule_aimed_at_emails_enables_no_org(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    org_id = create_org().id
    _migrate_from_252(engine, test_database)
    flag_id = _add_flag(engine, enabled=True)
    _add_rule(engine, flag_id, 'include', email_pattern='%@example.com')

    _upgrade(test_database)

    assert _enabled(engine, org_id) is False


def test_a_blanket_exclude_keeps_every_org_off(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    org_id = create_org().id
    _migrate_from_252(engine, test_database)
    flag_id = _add_flag(engine, enabled=True)
    _add_rule(engine, flag_id, 'exclude')

    _upgrade(test_database)

    assert _enabled(engine, org_id) is False


def test_a_personal_workspace_is_never_enabled(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org, create_user
):
    personal = create_org().id
    create_user(id=personal, current_org_id=personal)
    team = create_org().id
    _migrate_from_252(engine, test_database)
    _add_flag(engine, enabled=True)

    _upgrade(test_database)

    assert _enabled(engine, personal) is False
    assert _enabled(engine, team) is True


def test_downgrade_drops_the_columns_and_the_table(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '252'
    )

    inspector = inspect(engine)
    assert 'external_mcp_grant' not in inspector.get_table_names()
    columns = {c['name'] for c in inspector.get_columns('org')}
    assert not columns & {'external_agents_enabled', 'external_agents_clients'}


@pytest.mark.parametrize(
    'column', ['external_agents_enabled', 'external_agents_clients']
)
def test_head_has_the_org_columns(engine: Engine, column: str):
    assert column in {c['name'] for c in inspect(engine).get_columns('org')}
