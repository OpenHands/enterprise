"""Real-DB test for migration 246: when a member's gateway key was last checked."""

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _credential_columns(engine: Engine) -> dict[str, dict]:
    columns = inspect(engine).get_columns('customer_gateway_member_credential')
    return {c['name']: c for c in columns}


def test_upgrade_adds_a_nullable_timestamp_and_downgrade_drops_it(
    engine: Engine, test_database
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '245'
    )
    assert 'last_validated_at' not in _credential_columns(engine)

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '246'
    )
    column = _credential_columns(engine)['last_validated_at']
    assert column['nullable'] is True
    assert column['type'].timezone is True

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '245'
    )
    assert 'last_validated_at' not in _credential_columns(engine)
