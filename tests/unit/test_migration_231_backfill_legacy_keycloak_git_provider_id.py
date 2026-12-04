"""Real-DB tests for migration 231 (backfill ``legacy_keycloak_git_provider_id``).

Each Keycloak-federated login row is pointed at the lowest-``id`` git-provider
row of its brand, so a later git provider of the same brand is not mistaken
for it.
"""

from __future__ import annotations

import json

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests import postgres_testdb


def _insert_oauth_row(engine: Engine, title: str, is_idp: bool, details: dict) -> int:
    with engine.begin() as conn:
        return conn.execute(
            text(
                """
                INSERT INTO auth_providers
                    (kind, title, is_idp, color, allow_registration, details)
                VALUES
                    ('OAuthProviderDetails', :title, :is_idp, '#000000', true,
                     :details)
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


def _details(engine: Engine, row_id: int) -> dict:
    with engine.connect() as conn:
        return conn.execute(
            text('SELECT details FROM auth_providers WHERE id = :id'),
            {'id': row_id},
        ).scalar_one()


def test_upgrade_points_keycloak_rows_at_the_first_git_provider_of_their_brand(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )
    github_cloud = _insert_oauth_row(
        engine, 'GitHub', False, {'provider_type': 'github'}
    )
    _insert_oauth_row(engine, 'GitHub Enterprise', False, {'provider_type': 'github'})
    gitlab = _insert_oauth_row(engine, 'GitLab', False, {'provider_type': 'gitlab'})
    keycloak_github = _insert_oauth_row(
        engine,
        'Log in with GitHub',
        True,
        {'provider_type': 'enterprise_sso', 'legacy_keycloak_type': 'github'},
    )
    keycloak_gitlab = _insert_oauth_row(
        engine,
        'Log in with GitLab',
        True,
        {'provider_type': 'enterprise_sso', 'legacy_keycloak_type': 'gitlab'},
    )

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )

    assert (
        _details(engine, keycloak_github)['legacy_keycloak_git_provider_id']
        == github_cloud
    )
    assert (
        _details(engine, keycloak_gitlab)['legacy_keycloak_git_provider_id'] == gitlab
    )


def test_upgrade_leaves_other_rows_alone(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )
    git_provider = _insert_oauth_row(
        engine, 'GitHub', False, {'provider_type': 'github'}
    )
    plain_login = _insert_oauth_row(
        engine, 'SSO', True, {'provider_type': 'enterprise_sso'}
    )
    already_set = _insert_oauth_row(
        engine,
        'Log in with GitHub',
        True,
        {
            'provider_type': 'enterprise_sso',
            'legacy_keycloak_type': 'github',
            'legacy_keycloak_git_provider_id': 999,
        },
    )
    no_git_row = _insert_oauth_row(
        engine,
        'Log in with Bitbucket',
        True,
        {'provider_type': 'enterprise_sso', 'legacy_keycloak_type': 'bitbucket'},
    )

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )

    assert 'legacy_keycloak_git_provider_id' not in _details(engine, git_provider)
    assert 'legacy_keycloak_git_provider_id' not in _details(engine, plain_login)
    assert _details(engine, already_set)['legacy_keycloak_git_provider_id'] == 999
    assert 'legacy_keycloak_git_provider_id' not in _details(engine, no_git_row)


def test_downgrade_removes_the_field(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )
    _insert_oauth_row(engine, 'GitHub', False, {'provider_type': 'github'})
    keycloak = _insert_oauth_row(
        engine,
        'Log in with GitHub',
        True,
        {'provider_type': 'enterprise_sso', 'legacy_keycloak_type': 'github'},
    )
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )
    assert 'legacy_keycloak_git_provider_id' in _details(engine, keycloak)

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )

    details = _details(engine, keycloak)
    assert 'legacy_keycloak_git_provider_id' not in details
    assert details['legacy_keycloak_type'] == 'github'
