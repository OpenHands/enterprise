"""Real-DB test for migration 230: org-owned sandbox specs and their limits."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _columns(engine: Engine, table: str) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns(table)}


def test_upgrade_leaves_existing_specs_without_an_owner(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '229'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO sandbox_spec_access (sandbox_name, is_private)'
                " VALUES ('private', true)"
            )
        )
    assert 'owner_org_id' not in _columns(engine, 'sandbox_spec_access')

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '230'
    )

    # Assert
    with engine.connect() as conn:
        owner = conn.execute(
            text(
                'SELECT owner_org_id FROM sandbox_spec_access'
                " WHERE sandbox_name = 'private'"
            )
        ).scalar_one()
    assert owner is None
    assert 'org_sandbox_spec_limits' in _columns(engine, 'instance_settings')


def test_downgrade_drops_the_owner_and_the_limits(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '229'
    )

    # Assert
    assert 'owner_org_id' not in _columns(engine, 'sandbox_spec_access')
    assert 'org_sandbox_spec_limits' not in _columns(engine, 'instance_settings')
