"""Real-DB tests for migration 242: customer_gateway_org_config rows are copied into
gateway_config unchanged in the fields running conversations depend on."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from storage.customer_gateway import CustomerGatewayOrgConfig
from storage.encrypt_utils import decrypt_value, encrypt_value
from tests import postgres_testdb

PROFILE = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'deepseek': 'deepseek/chat'},
    'default_alias': 'deepseek',
}
ENABLED_SINCE = datetime(2026, 11, 20, 12, 34, 56, 789000, tzinfo=UTC)


def _seed_legacy(session_maker, create_org, **overrides) -> UUID:
    org = create_org().id
    values = dict(
        org_id=org,
        gateway_id='gw-legacy',
        enabled=True,
        profile=PROFILE,
        updated_by='op',
        enabled_since=ENABLED_SINCE,
    )
    values.update(overrides)
    with session_maker() as session:
        session.add(CustomerGatewayOrgConfig(**values))
        session.commit()
    return org


def _rerun_242(test_database: postgres_testdb.TestDatabase) -> None:
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '241'
    )
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', 'head'
    )


def _rows(engine: Engine, org: UUID | None) -> list:
    where = 'org_id IS NULL' if org is None else 'org_id = :o'
    with engine.connect() as c:
        return list(
            c.execute(
                text(
                    'SELECT kind, gateway_id, config, enabled, enabled_since '
                    f'FROM gateway_config WHERE {where}'
                ),
                {'o': org},
            ).mappings()
        )


def test_upgrade_copies_rows_keeping_gateway_id_and_enabled_since(
    engine: Engine,
    test_database: postgres_testdb.TestDatabase,
    session_maker,
    create_org,
):
    on = _seed_legacy(session_maker, create_org)
    off = _seed_legacy(session_maker, create_org, enabled=False, enabled_since=None)
    _rerun_242(test_database)

    [row] = _rows(engine, on)
    assert row['kind'] == 'openai_compatible'
    assert row['gateway_id'] == 'gw-legacy'
    assert row['enabled'] is True
    assert row['enabled_since'] == ENABLED_SINCE
    assert 'gw.customer.example' not in row['config']
    assert json.loads(decrypt_value(row['config'])) == PROFILE

    [row] = _rows(engine, off)
    assert row['enabled'] is False and row['enabled_since'] is None


def test_upgrade_keeps_the_legacy_table(
    engine: Engine,
    test_database: postgres_testdb.TestDatabase,
    session_maker,
    create_org,
):
    org = _seed_legacy(session_maker, create_org)
    _rerun_242(test_database)

    with engine.connect() as c:
        legacy = c.execute(
            text(
                'SELECT gateway_id, enabled, profile '
                'FROM customer_gateway_org_config WHERE org_id = :o'
            ),
            {'o': org},
        ).one()
    assert legacy.gateway_id == 'gw-legacy'
    assert legacy.enabled is True
    assert legacy.profile == PROFILE


def test_reupgrade_after_rollback_takes_the_legacy_state_and_keeps_the_default(
    engine: Engine,
    test_database: postgres_testdb.TestDatabase,
    session_maker,
    create_org,
):
    org = _seed_legacy(session_maker, create_org)
    _rerun_242(test_database)
    with engine.begin() as c:
        # The default row exists only in gateway_config; the old code, running during
        # the rollback, turned the org's gateway off in the legacy table.
        c.execute(
            text(
                'INSERT INTO gateway_config (id, org_id, kind, gateway_id, config, '
                'enabled, updated_by) VALUES (gen_random_uuid(), NULL, '
                "'openai_compatible', 'deployment-gw', :config, true, 'op')"
            ),
            {'config': encrypt_value(json.dumps(PROFILE))},
        )
        c.execute(
            text(
                'UPDATE customer_gateway_org_config SET enabled = false '
                'WHERE org_id = :o'
            ),
            {'o': org},
        )
    _rerun_242(test_database)

    [row] = _rows(engine, org)
    assert row['enabled'] is False
    assert row['enabled_since'] == ENABLED_SINCE
    [default] = _rows(engine, None)
    assert default['gateway_id'] == 'deployment-gw'


def test_upgrade_refuses_241_without_legal_table_until_restamped(
    engine: Engine,
    test_database: postgres_testdb.TestDatabase,
):
    server, name = test_database.server, test_database.name
    postgres_testdb.run_alembic(server, name, 'downgrade', '241')
    with engine.begin() as c:
        c.execute(text('DROP TABLE legal_document_acceptance'))

    with pytest.raises(
        postgres_testdb.PostgresUnavailableError,
        match='legal_document_acceptance is missing',
    ):
        postgres_testdb.run_alembic(server, name, 'upgrade', 'head')

    postgres_testdb.run_alembic(server, name, 'stamp', '240')
    postgres_testdb.run_alembic(server, name, 'upgrade', 'head')
    tables = inspect(engine).get_table_names()
    assert {'legal_document_acceptance', 'gateway_config'} <= set(tables)
