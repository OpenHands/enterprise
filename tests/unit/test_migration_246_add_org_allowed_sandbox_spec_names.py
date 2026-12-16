"""Real-DB test for migration 246: the org sandbox spec allowlist (OHE-4441)."""

import uuid

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _org_columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('org')}


def test_upgrade_preserves_the_existing_private_spec_and_org_default(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '245'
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
        conn.execute(
            text(
                'INSERT INTO sandbox_spec_access (sandbox_name, is_private, owner_org_id)'
                " VALUES ('standard', true, :id)"
            ),
            {'id': org_id},
        )
        conn.execute(
            text(
                'INSERT INTO sandbox_spec_org_grant (sandbox_name, org_id)'
                " VALUES ('standard', :id)"
            ),
            {'id': org_id},
        )
    assert 'allowed_sandbox_spec_names' not in _org_columns(engine)

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '246'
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
        private, owner, grant = conn.execute(
            text(
                'SELECT a.is_private, a.owner_org_id, g.org_id'
                ' FROM sandbox_spec_access a'
                ' JOIN sandbox_spec_org_grant g USING (sandbox_name)'
                " WHERE a.sandbox_name = 'standard'"
            )
        ).one()
    assert allowed is True
    assert default == 'standard'
    assert (private, owner, grant) == (True, org_id, org_id)


def test_downgrade_drops_the_allowlist(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '245'
    )

    assert 'allowed_sandbox_spec_names' not in _org_columns(engine)
