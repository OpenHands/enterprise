"""Real-DB test for migration 236: what Agent Canvas Apps store per member and org."""

import uuid

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from storage.org_member import OrgMember
from storage.role import Role
from tests import postgres_testdb

TABLE = 'org_canvas_app_storage'


def _store(engine: Engine, org_id, user_id, key: str, value: str = '1') -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f'INSERT INTO {TABLE} '
                '(org_id, name, user_id, key, value, size, source) '
                "VALUES (:org_id, 'board', :user_id, :key, :value, 1, 'github:a/b')"
            ),
            {'org_id': org_id, 'user_id': user_id, 'key': key, 'value': value},
        )


def _owners(engine: Engine) -> list:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(f'SELECT user_id FROM {TABLE} ORDER BY user_id NULLS FIRST')
            ).scalars()
        )


@pytest.fixture
def member(session_maker, create_org, create_user):
    """An org and one member of it: ``(org_id, user_id)``."""
    org_id = create_org().id
    user_id = create_user(current_org_id=org_id).id
    with session_maker() as session:
        role = Role(name=f'member-{uuid.uuid4().hex[:8]}', rank=3)
        session.add(role)
        session.commit()
        session.add(
            OrgMember(
                org_id=org_id,
                user_id=user_id,
                role_id=role.id,
                llm_api_key='k',
                status='active',
            )
        )
        session.commit()
    return org_id, user_id


def test_upgrade_adds_storage_keyed_per_member_and_per_org(
    engine: Engine, test_database: postgres_testdb.TestDatabase, member
):
    # Arrange
    org_id, user_id = member
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '235'
    )
    assert TABLE not in inspect(engine).get_table_names()

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '236'
    )

    # Assert: one row per key for the member and for the org, no app needed.
    _store(engine, org_id, user_id, 'k')
    _store(engine, org_id, None, 'k')
    for owner in (user_id, None):
        with pytest.raises(DBAPIError, match='uq_org_canvas_app_storage'):
            _store(engine, org_id, owner, 'k')
    # A user scope row needs the membership.
    with pytest.raises(DBAPIError, match='org_canvas_app_storage_org_id_user_id_fkey'):
        _store(engine, org_id, uuid.uuid4(), 'k')
    assert _owners(engine) == [None, user_id]


def test_removing_the_member_or_the_org_removes_their_rows(engine: Engine, member):
    # Arrange
    org_id, user_id = member
    _store(engine, org_id, user_id, 'k')
    _store(engine, org_id, None, 'k')

    # Act / Assert
    with engine.begin() as conn:
        conn.execute(
            text('DELETE FROM org_member WHERE org_id = :o AND user_id = :u'),
            {'o': org_id, 'u': user_id},
        )
    assert _owners(engine) == [None]
    with engine.begin() as conn:
        conn.execute(text('DELETE FROM "user" WHERE id = :u'), {'u': user_id})
        conn.execute(text('DELETE FROM org WHERE id = :o'), {'o': org_id})
    assert _owners(engine) == []


def test_downgrade_removes_the_table_and_upgrade_runs_again(
    engine: Engine, test_database: postgres_testdb.TestDatabase, member
):
    # Arrange
    org_id, user_id = member
    _store(engine, org_id, user_id, 'k')

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '235'
    )

    # Assert
    assert TABLE not in inspect(engine).get_table_names()
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '236'
    )
    _store(engine, org_id, user_id, 'k')
    assert _owners(engine) == [user_id]
