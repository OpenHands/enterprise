"""Real-DB test for migration 240: the access level of an API key."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _api_key_columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('api_keys')}


def test_upgrade_leaves_existing_keys_without_an_access_level(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '239'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO api_keys (key, user_id, name) '
                "VALUES ('sk-oh-existing', 'user', 'Existing key')"
            )
        )
    assert 'token_role' not in _api_key_columns(engine)

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '240'
    )

    # Assert: no level means full access, so the key behaves as before
    with engine.connect() as conn:
        token_role = conn.execute(text('SELECT token_role FROM api_keys')).scalar_one()
    assert token_role is None


def test_downgrade_drops_the_access_level_column(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '239'
    )

    # Assert
    assert 'token_role' not in _api_key_columns(engine)
