import pytest
from sqlalchemy import inspect, text

from tests import postgres_testdb


def test_main_232_bootstraps_trajectory_outbox(engine, test_database):
    migrate = postgres_testdb.run_alembic
    migrate(test_database.server, test_database.name, 'downgrade', '232')
    assert not inspect(engine).has_table('trajectory_ingress_outbox')

    migrate(test_database.server, test_database.name, 'upgrade', '233')
    assert inspect(engine).has_table('trajectory_ingress_outbox')
    columns = inspect(engine).get_columns('pending_messages')
    assert 'delivery_status' in {column['name'] for column in columns}


def test_pilot_outbox_rows_survive_downgrade_and_readoption(engine, test_database):
    migrate = postgres_testdb.run_alembic
    server, database = test_database.server, test_database.name
    migrate(server, database, 'downgrade', '233')
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO trajectory_ingress_outbox
                    (owner, conversation_id, reference, phase, evidence, published,
                     failures)
                VALUES ('owner', gen_random_uuid(), gen_random_uuid(), 'accepted',
                        '{"source":"pilot"}', false, 1)
            """)
        )

    with pytest.raises(
        postgres_testdb.PostgresUnavailableError, match='with unpublished receipts'
    ):
        migrate(server, database, 'downgrade', '232')

    with engine.begin() as conn:
        conn.execute(text('UPDATE trajectory_ingress_outbox SET published = true'))
        before = conn.execute(text('SELECT * FROM trajectory_ingress_outbox')).one()

    migrate(server, database, 'downgrade', '232')
    migrate(server, database, 'upgrade', '233')
    with engine.connect() as conn:
        after = conn.execute(text('SELECT * FROM trajectory_ingress_outbox')).one()
    assert before == after


def test_237_seeds_pilot_236_and_keeps_idp_on_roundtrip(
    engine, test_database, monkeypatch
):
    migrate = postgres_testdb.run_alembic
    server, database = test_database.server, test_database.name
    migrate(server, database, 'downgrade', '236')
    with engine.begin() as conn:
        git_id = conn.execute(
            text("""
                INSERT INTO auth_providers (kind, title, is_idp, details)
                VALUES ('OAuthProviderDetails', 'Azure DevOps', false,
                        '{"kind":"OAuthProviderDetails","provider_type":"azure_devops"}')
                RETURNING id
            """)
        ).scalar_one()
    monkeypatch.setenv('KEYCLOAK_CLIENT_ID', 'keycloak')
    monkeypatch.setenv('KEYCLOAK_REALM_NAME', 'test')
    monkeypatch.setenv('AUTH_URL', 'https://auth.example.invalid')
    monkeypatch.delenv('KEYCLOAK_CLIENT_SECRET', raising=False)

    login = text("""
        SELECT id, enabled, details FROM auth_providers
        WHERE is_idp AND title = 'Log in with Azure DevOps'
    """)
    migrate(server, database, 'upgrade', '237')
    with engine.connect() as conn:
        row = conn.execute(login).one()
    assert row.enabled is True
    assert row.details['legacy_keycloak_git_provider_id'] == git_id
    assert row.details['authorization_url'].endswith('?kc_idp_hint=azure_devops')

    migrate(server, database, 'downgrade', '236')
    migrate(server, database, 'upgrade', '237')
    with engine.connect() as conn:
        assert conn.execute(login).one() == row
