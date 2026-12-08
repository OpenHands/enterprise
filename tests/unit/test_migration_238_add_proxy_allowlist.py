"""Real-DB tests for migration 238 (the proxy allowlist and its seed rows)."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from server.services.proxy_allowlist import (
    normalize_host_pattern,
    normalize_path_prefix,
)
from tests import postgres_testdb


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
