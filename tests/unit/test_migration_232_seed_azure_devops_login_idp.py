"""Real-DB tests for migration 232 (seed the Azure DevOps login IDP)."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from storage.auth_provider import AuthProvider
from storage.auth_provider_details import OAuthProviderDetails
from tests import postgres_testdb

_ENV = {
    'AUTH_URL': 'https://auth.example.com',
    'KEYCLOAK_REALM_NAME': 'allhands',
    'KEYCLOAK_CLIENT_ID': 'kc-client',
}


def _insert_provider(engine: Engine, *, title: str, is_idp: bool, details: dict) -> int:
    with engine.begin() as conn:
        return conn.execute(
            text(
                """
                INSERT INTO auth_providers
                    (kind, title, is_idp, allow_registration, details)
                VALUES
                    ('OAuthProviderDetails', :title, :is_idp, true, :details)
                RETURNING id
                """
            ),
            {
                'title': title,
                'is_idp': is_idp,
                'details': json.dumps(
                    {'kind': 'OAuthProviderDetails', 'client_id': 'cid', **details}
                ),
            },
        ).scalar_one()


def _insert_git_row(engine: Engine) -> int:
    return _insert_provider(
        engine,
        title='Azure DevOps',
        is_idp=False,
        details={'provider_type': 'azure_devops'},
    )


@pytest.fixture
def at_231(
    monkeypatch,
    engine: Engine,
    test_database: postgres_testdb.TestDatabase,
) -> postgres_testdb.TestDatabase:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '231'
    )
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv('KEYCLOAK_CLIENT_SECRET', raising=False)
    return test_database


def _upgrade(database: postgres_testdb.TestDatabase) -> None:
    postgres_testdb.run_alembic(database.server, database.name, 'upgrade', '232')


def _login_rows(engine: Engine) -> list[dict]:
    with engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                text('SELECT * FROM auth_providers WHERE is_idp ORDER BY id')
            ).mappings()
        ]


def test_upgrade_seeds_login_row_behind_keycloak(monkeypatch, engine: Engine, at_231):
    monkeypatch.setenv('KEYCLOAK_CLIENT_SECRET', 'kc-secret')
    git_id = _insert_git_row(engine)

    _upgrade(at_231)

    (row,) = _login_rows(engine)
    assert row['title'] == 'Log in with Azure DevOps'
    assert row['enabled'] is True
    assert row['allow_registration'] is True
    assert row['allow_match_by_email'] is True
    assert row['color'] == '#0078D4'
    assert row['icon'].startswith('<svg')
    details = row['details']
    assert details['provider_type'] == 'enterprise_sso'
    assert details['legacy_keycloak_git_provider_id'] == git_id
    assert 'legacy_keycloak_type' not in details
    assert details['client_id'] == 'kc-client'
    assert details['client_secret'] != 'kc-secret'
    assert details['authorization_url'] == (
        'https://auth.example.com/realms/allhands/protocol/openid-connect/auth'
        '?kc_idp_hint=azure_devops'
    )
    assert details['token_url'].endswith('/protocol/openid-connect/token')
    assert details['userinfo_url'].endswith('/protocol/openid-connect/userinfo')


def test_seeded_row_loads_as_model_with_decrypted_secret(
    monkeypatch, engine: Engine, at_231, session_maker
):
    monkeypatch.setenv('KEYCLOAK_CLIENT_SECRET', 'kc-secret')
    git_id = _insert_git_row(engine)

    _upgrade(at_231)

    with session_maker() as session:
        provider = session.query(AuthProvider).filter(AuthProvider.is_idp).one()
        assert isinstance(provider.details, OAuthProviderDetails)
        assert provider.details.client_secret.get_secret_value() == 'kc-secret'
        assert provider.details.legacy_keycloak_git_provider_id == git_id


def test_upgrade_points_at_the_lowest_id_git_provider_row(engine: Engine, at_231):
    first = _insert_git_row(engine)
    _insert_git_row(engine)

    _upgrade(at_231)

    (row,) = _login_rows(engine)
    assert row['details']['legacy_keycloak_git_provider_id'] == first


def test_upgrade_seeds_nothing_without_a_git_provider_row(engine: Engine, at_231):
    _insert_provider(
        engine,
        title='Bitbucket Data Center',
        is_idp=False,
        details={'provider_type': 'bitbucket_data_center'},
    )

    _upgrade(at_231)

    assert _login_rows(engine) == []


def test_upgrade_seeds_nothing_without_keycloak_client_id(
    monkeypatch, engine: Engine, at_231
):
    monkeypatch.delenv('KEYCLOAK_CLIENT_ID')
    _insert_git_row(engine)

    _upgrade(at_231)

    assert _login_rows(engine) == []


@pytest.mark.parametrize(
    'details',
    [
        {'provider_type': 'azure_devops'},
        {
            'provider_type': 'enterprise_sso',
            'authorization_url': 'https://kc/auth?kc_idp_hint=azure_devops',
        },
        {
            'provider_type': 'enterprise_sso',
            'authorization_url': 'https://kc/auth?kc_idp_hint=azure_devops&x=1',
        },
    ],
)
def test_upgrade_keeps_an_existing_login_row(engine: Engine, at_231, details):
    _insert_git_row(engine)
    existing = _insert_provider(engine, title='Our Azure', is_idp=True, details=details)

    _upgrade(at_231)

    assert [r['id'] for r in _login_rows(engine)] == [existing]


def test_upgrade_keeps_a_login_row_pointing_at_the_git_provider(engine: Engine, at_231):
    git_id = _insert_git_row(engine)
    existing = _insert_provider(
        engine,
        title='Our Azure',
        is_idp=True,
        details={
            'provider_type': 'enterprise_sso',
            'legacy_keycloak_git_provider_id': git_id,
        },
    )

    _upgrade(at_231)

    assert [r['id'] for r in _login_rows(engine)] == [existing]


def test_downgrade_removes_only_the_seeded_row(engine: Engine, at_231):
    _insert_git_row(engine)
    other_login = _insert_provider(
        engine,
        title='Log in with Bitbucket',
        is_idp=True,
        details={
            'provider_type': 'enterprise_sso',
            'authorization_url': 'https://kc/auth?kc_idp_hint=bitbucket',
        },
    )
    _upgrade(at_231)
    assert len(_login_rows(engine)) == 2

    postgres_testdb.run_alembic(at_231.server, at_231.name, 'downgrade', '231')

    assert [r['id'] for r in _login_rows(engine)] == [other_login]
    with engine.connect() as conn:
        assert (
            conn.execute(
                text('SELECT COUNT(*) FROM auth_providers WHERE NOT is_idp')
            ).scalar_one()
            == 1
        )
