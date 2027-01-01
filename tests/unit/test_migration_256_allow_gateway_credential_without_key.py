"""Real-DB test for migration 256: a member's gateway credential row may hold no key."""

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb
from tests.unit.test_migration_219_customer_gateway_retained import _seed

TABLE = 'customer_gateway_member_credential'


def _nullable(engine: Engine) -> dict[str, bool]:
    columns = {c['name']: c for c in inspect(engine).get_columns(TABLE)}
    return {name: columns[name]['nullable'] for name in ('ciphertext', 'fingerprint')}


def test_upgrade_allows_a_row_without_a_key_and_downgrade_drops_such_rows(
    engine: Engine, session_maker, create_org, create_user, test_database
):
    keyed_org, _ = _seed(session_maker, create_org, create_user)
    cleared_org, _ = _seed(session_maker, create_org, create_user)
    assert _nullable(engine) == {'ciphertext': True, 'fingerprint': True}
    with engine.begin() as conn:
        conn.execute(
            text(
                f'UPDATE {TABLE} SET ciphertext = NULL, fingerprint = NULL '
                'WHERE org_id = :org'
            ),
            {'org': cleared_org},
        )

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '255'
    )

    assert _nullable(engine) == {'ciphertext': False, 'fingerprint': False}
    with engine.connect() as conn:
        orgs = conn.execute(text(f'SELECT org_id FROM {TABLE}')).scalars().all()
    # The row without a key gave no access, the same as no row.
    assert orgs == [keyed_org]

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '256'
    )
    assert _nullable(engine) == {'ciphertext': True, 'fingerprint': True}
