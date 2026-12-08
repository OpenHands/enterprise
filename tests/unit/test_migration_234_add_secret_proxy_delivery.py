"""Real-DB test for migration 234: proxy delivery of custom secrets."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _columns(engine: Engine, table: str) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns(table)}


def test_upgrade_leaves_existing_secrets_direct(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Arrange
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '233'
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO custom_secrets (keycloak_user_id, secret_name,'
                " secret_value) VALUES ('user-1', 'EXISTING', 'ciphertext')"
            )
        )

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '234'
    )

    # Assert
    with engine.connect() as conn:
        secret = conn.execute(
            text(
                'SELECT delivery, proxy_hosts FROM custom_secrets'
                " WHERE secret_name = 'EXISTING'"
            )
        ).one()
    assert secret.delivery == 'direct'
    assert secret.proxy_hosts is None
    assert 'secret_proxy_grants' in inspect(engine).get_table_names()


def test_downgrade_drops_delivery_and_the_grants(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '233'
    )

    # Assert
    assert not {'delivery', 'proxy_hosts'} & _columns(engine, 'custom_secrets')
    assert 'secret_proxy_grants' not in inspect(engine).get_table_names()
