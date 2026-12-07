"""Migration 233 (brokered GitLab access, OHE-4328): its place in the chain and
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


def test_233_follows_mains_232():
    """The brokered GitLab migration moved off the revision 232 that main's
    Azure DevOps seed claimed, and now builds on it."""
    assert _revisions(VERSIONS / '233_add_brokered_gitlab_access.py') == ('233', '232')
    assert _revisions(VERSIONS / '232_seed_azure_devops_login_idp.py') == ('232', '231')
    assert not (VERSIONS / '232_add_brokered_gitlab_access.py').exists()
    assert [p.name for p in VERSIONS.glob('232_*.py')] == [
        '232_seed_azure_devops_login_idp.py'
    ]


@pytest.fixture
def at_232(test_database: postgres_testdb.TestDatabase) -> postgres_testdb.TestDatabase:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '232'
    )
    return test_database


def _columns(engine: Engine, table: str) -> set[str]:
    return {column['name'] for column in inspect(engine).get_columns(table)}


def test_downgrade_to_232_removes_only_the_brokered_schema(engine: Engine, at_232):
    assert 'gitlab_access' not in _columns(engine, 'v1_remote_sandbox')
    assert not inspect(engine).has_table('gitlab_relay_leases')
    # 232 itself (the Azure DevOps seed) is still applied.
    with engine.connect() as conn:
        version = conn.execute(text('SELECT version_num FROM alembic_version'))
        assert version.scalar_one() == '232'


def test_upgrade_to_233_adds_the_immutable_access_mode(engine: Engine, at_232):
    with engine.begin() as conn:
        conn.execute(
            text(
                'INSERT INTO v1_remote_sandbox (id, sandbox_spec_id) '
                "VALUES ('sb-existing', 'spec')"
            )
        )

    postgres_testdb.run_alembic(at_232.server, at_232.name, 'upgrade', '233')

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
