"""Real-DB tests for migration 231 (``legacy_keycloak_type`` -> git provider id).

Each Keycloak-federated login row is pointed at the lowest-``id`` git-provider
row of its brand, so a later git provider of the same brand is not mistaken
for it, and its ``legacy_keycloak_type`` is dropped.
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


def _upgrade(test_database: postgres_testdb.TestDatabase) -> None:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )


def _downgrade(test_database: postgres_testdb.TestDatabase) -> None:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )


def test_upgrade_points_keycloak_rows_at_the_first_git_provider_of_their_brand(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    _downgrade(test_database)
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

    _upgrade(test_database)

    github_details = _details(engine, keycloak_github)
    assert github_details['legacy_keycloak_git_provider_id'] == github_cloud
    assert 'legacy_keycloak_type' not in github_details
    gitlab_details = _details(engine, keycloak_gitlab)
    assert gitlab_details['legacy_keycloak_git_provider_id'] == gitlab
    assert 'legacy_keycloak_type' not in gitlab_details


def test_upgrade_leaves_other_rows_alone(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    _downgrade(test_database)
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

    _upgrade(test_database)

    assert 'legacy_keycloak_git_provider_id' not in _details(engine, git_provider)
    assert 'legacy_keycloak_git_provider_id' not in _details(engine, plain_login)
    already_set_details = _details(engine, already_set)
    assert already_set_details['legacy_keycloak_git_provider_id'] == 999
    assert 'legacy_keycloak_type' not in already_set_details


def test_upgrade_drops_the_type_of_a_row_whose_git_provider_is_gone(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    _downgrade(test_database)
    no_git_row = _insert_oauth_row(
        engine,
        'Log in with Bitbucket',
        True,
        {'provider_type': 'enterprise_sso', 'legacy_keycloak_type': 'bitbucket'},
    )

    _upgrade(test_database)

    details = _details(engine, no_git_row)
    assert 'legacy_keycloak_git_provider_id' not in details
    assert 'legacy_keycloak_type' not in details


def test_downgrade_restores_the_type_from_the_referenced_git_provider(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    _downgrade(test_database)
    _insert_oauth_row(engine, 'GitHub', False, {'provider_type': 'github'})
    keycloak = _insert_oauth_row(
        engine,
        'Log in with GitHub',
        True,
        {'provider_type': 'enterprise_sso', 'legacy_keycloak_type': 'github'},
    )
    _upgrade(test_database)
    assert 'legacy_keycloak_git_provider_id' in _details(engine, keycloak)

    _downgrade(test_database)

    details = _details(engine, keycloak)
    assert 'legacy_keycloak_git_provider_id' not in details
    assert details['legacy_keycloak_type'] == 'github'
