"""A database stamped by the original legal-only revision 241 can upgrade."""

from sqlalchemy import text

from tests import postgres_testdb


def test_upgrade_from_legal_only_241(engine, test_database):
    def alembic(*args):
        postgres_testdb.run_alembic(test_database.server, test_database.name, *args)

    alembic('downgrade', '242')
    with engine.begin() as conn:
        conn.execute(text('DROP TABLE gateway_config'))
        legal_table = conn.scalar(
            text("SELECT 'legal_document_acceptance'::regclass::oid")
        )
    alembic('stamp', '241')
    alembic('upgrade', 'head')
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regclass('gateway_config')")) is not None
        assert (
            conn.scalar(text("SELECT 'legal_document_acceptance'::regclass::oid"))
            == legal_table
        )
