"""Real-DB test for migration 243: the org sandbox spec allowlist (OHE-4441)."""

import uuid

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _org_columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('org')}


def test_upgrade_leaves_existing_orgs_unrestricted_with_their_default(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '242'
    )
    org_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO org (id, name, status, enable_proactive_conversation_starters,'
                ' org_version, agent_settings, conversation_settings,'
                ' byor_export_enabled, is_default, default_sandbox_spec_name)'
                " VALUES (:id, :id, 'active', true, 0, '{}', '{}', false, false,"
                " 'standard')"
            ),
            {'id': org_id},
        )
    assert 'allowed_sandbox_spec_names' not in _org_columns(engine)

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '243'
    )

    # Assert
    with engine.connect() as conn:
        allowed, default = conn.execute(
            text(
                'SELECT allowed_sandbox_spec_names IS NULL, default_sandbox_spec_name'
                ' FROM org WHERE id = :id'
            ),
            {'id': org_id},
        ).one()
    assert allowed is True
    assert default == 'standard'


def test_downgrade_drops_the_allowlist(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '242'
    )

    assert 'allowed_sandbox_spec_names' not in _org_columns(engine)
