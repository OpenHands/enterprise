"""Real-DB tests for migration 229 (``user.experimental_features``)."""

from __future__ import annotations

import uuid

from sqlalchemy import insert, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from storage.org import Org
from tests import postgres_testdb


def _insert_user(engine: Engine, session_maker: sessionmaker) -> uuid.UUID:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    with session_maker() as session:
        # Core insert: an ORM add would also read back newer server-default
        # columns that a downgraded schema does not have.
        session.execute(insert(Org).values(id=org_id, name=f'org_{org_id}'))
        session.commit()
    with engine.begin() as conn:
        conn.execute(
            text('INSERT INTO "user" (id, current_org_id) VALUES (:id, :org)'),
            {'id': user_id, 'org': org_id},
        )
    return user_id


def _has_column(engine: Engine) -> bool:
    with engine.connect() as conn:
        return (
            conn.execute(
                text(
                    'SELECT count(*) FROM information_schema.columns '
                    "WHERE table_name = 'user' AND column_name = 'experimental_features'"
                )
            ).scalar_one()
            == 1
        )


def test_upgrade_gives_existing_users_no_switches_on(
    engine: Engine,
    session_maker: sessionmaker,
    test_database: postgres_testdb.TestDatabase,
):
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '228'
    )
    assert not _has_column(engine)
    user_id = _insert_user(engine, session_maker)

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '229'
    )

    with engine.connect() as conn:
        value = conn.execute(
            text('SELECT experimental_features FROM "user" WHERE id = :id'),
            {'id': user_id},
        ).scalar_one()
    assert value == {}


def test_new_users_default_to_no_switches_on(
    engine: Engine, session_maker: sessionmaker
):
    user_id = _insert_user(engine, session_maker)

    with engine.connect() as conn:
        value = conn.execute(
            text('SELECT experimental_features FROM "user" WHERE id = :id'),
            {'id': user_id},
        ).scalar_one()
    assert value == {}


def test_downgrade_drops_the_column(
    engine: Engine, test_database: postgres_testdb.TestDatabase
):
    assert _has_column(engine)

    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '228'
    )

    assert not _has_column(engine)
