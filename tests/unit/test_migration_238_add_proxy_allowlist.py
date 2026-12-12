"""Real-DB tests for migration 238 (the proxy allowlist and its seed rows)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from server.services.proxy_allowlist import (
    normalize_host_pattern,
    normalize_path_prefix,
)
from storage.encrypt_utils import EncryptedJSON
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import User
from storage.user_settings import UserSettings
from tests import postgres_testdb

IMPORTED = 'Imported from existing MCP settings (review)'


@pytest.fixture
def migrated(engine: Engine, test_database: postgres_testdb.TestDatabase) -> Engine:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '237'
    )
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '238'
    )
    return engine


def _rows(engine: Engine) -> list[dict]:
    with engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                text('SELECT * FROM proxy_allowlist ORDER BY host_pattern')
            ).mappings()
        ]


def test_upgrade_seeds_the_catalog_servers(migrated):
    rows = _rows(migrated)
    targets = {(row['host_pattern'], row['path_prefix']) for row in rows}

    assert ('mcp.atlassian.com', '/') in targets
    assert ('gitlab.com', '/api/v4/mcp') in targets
    assert ('*.mcp.cloudflare.com', '/') in targets
    assert all(row['enabled'] for row in rows)
    assert all((row['scheme'], row['port']) == ('https', 443) for row in rows)
    assert all(row['purpose'] == 'mcp' for row in rows)


def test_seed_rows_are_what_the_validation_would_store(migrated):
    for row in _rows(migrated):
        assert normalize_host_pattern(row['host_pattern']) == row['host_pattern']
        assert normalize_path_prefix(row['path_prefix']) == row['path_prefix']


def test_the_table_rejects_rows_the_matcher_cannot_use(migrated):
    for values in [
        "'mcp', 'ftp', 'x.example.com', 443, '/'",
        "'mcp', 'https', 'x.example.com', 0, '/'",
        "'mcp', 'https', 'x.example.com', 70000, '/'",
        "'mcp', 'https', 'mcp.atlassian.com', 443, '/'",
        "'MCP', 'https', 'x.example.com', 443, '/'",
        "'', 'https', 'x.example.com', 443, '/'",
        "'1mcp', 'https', 'x.example.com', 443, '/'",
    ]:
        with pytest.raises(DBAPIError), migrated.begin() as conn:
            conn.execute(
                text(
                    'INSERT INTO proxy_allowlist '
                    '(purpose, scheme, host_pattern, port, path_prefix, enabled, created_at, updated_at) '
                    f'VALUES ({values}, true, now(), now())'
                )
            )


def test_downgrade_drops_the_table(migrated, test_database):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '237'
    )

    with migrated.connect() as conn:
        assert (
            conn.execute(text("SELECT to_regclass('proxy_allowlist')")).scalar() is None
        )


def _server_map(**urls: str) -> dict:
    return {'mcpServers': {name: {'url': url} for name, url in urls.items()}}


@pytest.fixture
def saved_servers(
    engine: Engine,
    session_maker: sessionmaker,
    test_database: postgres_testdb.TestDatabase,
):
    """Store MCP servers on revision 237, then migrate to 238."""
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '237'
    )

    def migrate(
        member: dict | None = None,
        legacy: dict | None = None,
        org_listings: dict | None = None,
        unreadable_org_listings: bool = False,
    ) -> tuple[list[dict], str]:
        # At revision 237 the current Org model's settings column does not exist.
        org_id = uuid.uuid4()
        with engine.begin() as conn:
            conn.execute(
                text(
                    """INSERT INTO org (id, name, status, org_version, agent_settings,
                    conversation_settings, byor_export_enabled, is_default, mcp_servers)
                    VALUES (:id, :name, 'active', 0, '{}', '{}', false, false, :mcp_servers)"""
                ).bindparams(bindparam('mcp_servers', type_=EncryptedJSON())),
                {'id': org_id, 'name': f'org-{org_id}', 'mcp_servers': org_listings},
            )
        with session_maker() as session:
            role = Role(name=f'member-{uuid.uuid4().hex[:8]}', rank=2)
            user = User(id=uuid.uuid4(), current_org_id=org_id)
            session.add_all([role, user])
            session.flush()
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=user.id,
                    role_id=role.id,
                    llm_api_key='key',
                    status='active',
                    mcp_config=member,
                )
            )
            session.add(UserSettings(keycloak_user_id=str(user.id), mcp_config=legacy))
            session.commit()
        if unreadable_org_listings:
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE org SET mcp_servers = 'not encrypted' WHERE id = :id"),
                    {'id': org_id},
                )
        result = postgres_testdb.run_alembic(
            test_database.server, test_database.name, 'upgrade', '238'
        )
        imported = [row for row in _rows(engine) if row['description'] == IMPORTED]
        return imported, result.stderr + result.stdout

    return migrate


def _targets(rows: list[dict]) -> set[tuple]:
    return {(r['scheme'], r['host_pattern'], r['port'], r['path_prefix']) for r in rows}


def test_servers_users_have_saved_are_imported(saved_servers):
    imported, _ = saved_servers(
        member=_server_map(
            jira='https://jira.example.org/mcp/',
            other='http://mcp.corp.internal:8080/sse',
            ip='http://10.1.2.3:9000/mcp',
        ),
        legacy=_server_map(old='https://legacy.example.org'),
    )

    assert _targets(imported) == {
        ('https', 'jira.example.org', 443, '/mcp'),
        ('http', 'mcp.corp.internal', 8080, '/sse'),
        ('http', '10.1.2.3', 9000, '/mcp'),
        ('https', 'legacy.example.org', 443, '/'),
    }
    assert all(row['enabled'] and row['purpose'] == 'mcp' for row in imported)
    assert all(row['created_by'] == 'migration' for row in imported)


def test_organization_listings_are_imported(saved_servers):
    imported, _ = saved_servers(
        org_listings={
            'servers': {
                'shared': {
                    'managed_by': 'org',
                    'server': {'url': 'https://shared.example.org/mcp'},
                }
            }
        }
    )

    assert _targets(imported) == {('https', 'shared.example.org', 443, '/mcp')}


def test_imported_rows_are_what_the_validation_would_store(saved_servers):
    imported, _ = saved_servers(
        member=_server_map(
            a='https://Jira.Example.ORG./mcp/', b='https://bücher.example.org/x'
        )
    )

    assert _targets(imported) == {
        ('https', 'jira.example.org', 443, '/mcp'),
        ('https', 'xn--bcher-kva.example.org', 443, '/x'),
    }
    for row in imported:
        assert normalize_host_pattern(row['host_pattern']) == row['host_pattern']
        assert normalize_path_prefix(row['path_prefix']) == row['path_prefix']


def test_servers_the_seed_already_covers_are_not_imported_again(saved_servers):
    imported, _ = saved_servers(
        member=_server_map(
            linear='https://mcp.linear.app/mcp',
            cloudflare='https://docs.mcp.cloudflare.com/mcp',
            gitlab='https://gitlab.com/api/v4/mcp',
            twice='https://dup.example.org/mcp',
            again='https://dup.example.org/mcp/',
        )
    )

    assert _targets(imported) == {('https', 'dup.example.org', 443, '/mcp')}


def test_servers_that_cannot_be_imported_safely_are_skipped_and_logged(saved_servers):
    bad = {
        'loopback': 'http://127.0.0.1/mcp',
        'localname': 'http://localhost:3000/mcp',
        'metadata': 'http://169.254.169.254/latest',
        'ipv6loop': 'http://[::1]/mcp',
        'scheme': 'ftp://files.example.org/mcp',
        'userinfo': 'https://user:pass@jira.example.org/mcp',
        'secretref': 'https://${MCP_HOST}/mcp',
        'dotdot': 'https://jira.example.org/../admin',
        'encoded': 'https://jira.example.org/a%2fb',
        'space': 'https://exa mple.org/mcp',
        'underscore': 'https://bad_host.example.org/mcp',
        'numeric': 'https://127.1/mcp',
        'garbage': 'not a url',
    }

    imported, log = saved_servers(
        member=_server_map(**bad, good='https://ok.example.org/mcp')
    )

    assert _targets(imported) == {('https', 'ok.example.org', 443, '/mcp')}
    for name in bad:
        assert f"skipped MCP server '{name}' of org_member" in log
    assert '13 skipped' in log
    assert 'user:pass' not in log  # a credential in a URL is never logged


def test_stdio_servers_are_ignored(saved_servers):
    imported, log = saved_servers(
        member={'mcpServers': {'local': {'command': 'npx', 'args': ['x']}}}
    )

    assert imported == []
    assert '0 skipped' in log


def test_an_unreadable_row_is_logged_and_does_not_stop_the_migration(saved_servers):
    imported, log = saved_servers(
        member=_server_map(a='https://ok.example.org/mcp'),
        org_listings={'servers': {}},
        unreadable_org_listings=True,
    )

    assert _targets(imported) == {('https', 'ok.example.org', 443, '/mcp')}
    assert 'cannot read org_member' not in log
    assert 'cannot read org.mcp_servers' in log
