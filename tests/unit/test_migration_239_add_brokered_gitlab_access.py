"""Migration 239 (brokered GitLab access, OHE-4328): its place in the chain and
its effect on a real database."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests import postgres_testdb

VERSIONS = Path(__file__).resolve().parents[2] / 'migrations' / 'versions'


def _revisions(path: Path) -> tuple[str, str | None]:
    values: dict[str, object] = {}
    for node in ast.parse(path.read_text(encoding='utf-8')).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.value is not None:
                values[node.target.id] = ast.literal_eval(node.value)
    return values['revision'], values['down_revision']  # type: ignore[return-value]


def test_239_follows_mains_proxy_allowlist_migration():
    expected_chain = {
        '233': ('233_add_slack_conversation_thread_claim.py', '232'),
        '234': ('234_add_secret_proxy_delivery.py', '233'),
        '235': ('235_add_service_account_git_connections.py', '234'),
        '236': ('236_add_org_require_verification_confirmation.py', '235'),
        '237': ('237_add_audit_event.py', '236'),
        '238': ('238_add_proxy_allowlist.py', '237'),
        '239': ('239_add_brokered_gitlab_access.py', '238'),
    }
    for revision, (filename, parent) in expected_chain.items():
        assert sorted(p.name for p in VERSIONS.glob(f'{revision}_*.py')) == [filename]
        assert _revisions(VERSIONS / filename) == (revision, parent)
    assert sorted(p.name for p in VERSIONS.glob('*_add_brokered_gitlab_access.py')) == [
        '239_add_brokered_gitlab_access.py'
    ]


@pytest.fixture
def at_238(test_database: postgres_testdb.TestDatabase) -> postgres_testdb.TestDatabase:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '238'
    )
    return test_database


def _columns(engine: Engine, table: str) -> set[str]:
    return {column['name'] for column in inspect(engine).get_columns(table)}


def test_fresh_database_reaches_239_with_both_schemas(engine: Engine):
    assert inspect(engine).has_table('proxy_allowlist')
    assert inspect(engine).has_table('gitlab_relay_leases')
    assert 'gitlab_access' in _columns(engine, 'v1_remote_sandbox')
    with engine.connect() as conn:
        version = conn.execute(text('SELECT version_num FROM alembic_version'))
        assert int(version.scalar_one()) >= 239


def test_downgrade_to_238_removes_only_the_brokered_schema(engine: Engine, at_238):
    assert 'gitlab_access' not in _columns(engine, 'v1_remote_sandbox')
    assert not inspect(engine).has_table('gitlab_relay_leases')
    assert inspect(engine).has_table('audit_event')
    assert inspect(engine).has_table('proxy_allowlist')
    with engine.connect() as conn:
        version = conn.execute(text('SELECT version_num FROM alembic_version'))
        assert version.scalar_one() == '238'


def test_upgrade_to_239_adds_the_immutable_access_mode(engine: Engine, at_238):
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO v1_remote_sandbox (id, sandbox_spec_id) '
                "VALUES ('sb-existing', 'spec')"
            )
        )

    postgres_testdb.run_alembic(at_238.server, at_238.name, 'upgrade', '239')

    assert inspect(engine).has_table('gitlab_relay_leases')
    with engine.connect() as conn:
        assert (
            conn.execute(
                text(
                    'SELECT gitlab_access FROM v1_remote_sandbox '
                    "WHERE id = 'sb-existing'"
                )
            ).scalar_one()
            == 'direct'
        )
    with pytest.raises(DBAPIError, match='immutable'):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE v1_remote_sandbox SET gitlab_access = 'brokered' "
                    "WHERE id = 'sb-existing'"
                )
            )
