"""Real-DB test for migration 240: each Agent Canvas App entrypoint's SHA-256,
and what Agent Canvas Apps store per member and org."""

import hashlib
import uuid

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests import postgres_testdb

BOARD = b'export function activate() {}\n'
NOTES = b'export function activate() { return 1 }\n'
STORAGE = 'org_canvas_app_storage'


def _app_columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('org_canvas_app')}


def _install_at_239(engine: Engine, apps: list[tuple]) -> None:
    with engine.begin() as conn:
        for org_id, name, bundle in apps:
            conn.execute(
                text(
                    'INSERT INTO org_canvas_app (org_id, name, source, '
                    'resolved_ref, manifest, bundle, installed_at) '
                    "VALUES (:org_id, :name, 'github:acme/apps', :ref, '{}', "
                    ':bundle, now())'
                ),
                {'org_id': org_id, 'name': name, 'ref': 'a' * 40, 'bundle': bundle},
            )


def _store(engine: Engine, org_id, user_id, key: str, value: str = '1') -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f'INSERT INTO {STORAGE} '
                '(org_id, name, user_id, key, value, size, source) '
                "VALUES (:org_id, 'board', :user_id, :key, :value, 1, 'github:a/b')"
            ),
            {'org_id': org_id, 'user_id': user_id, 'key': key, 'value': value},
        )


def _owners(engine: Engine) -> list:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(f'SELECT user_id FROM {STORAGE} ORDER BY user_id NULLS FIRST')
            ).scalars()
        )


def _alembic(test_database: postgres_testdb.TestDatabase, *args: str) -> None:
    postgres_testdb.run_alembic(test_database.server, test_database.name, *args)


@pytest.fixture
def member(create_org, create_org_member):
    """An org and one member of it: ``(org_id, user_id)``."""
    org_id = create_org().id
    return org_id, create_org_member(org_id).user_id


def test_upgrade_records_the_sha256_of_each_existing_entrypoint(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    # Arrange
    first, second = create_org().id, create_org().id
    _alembic(test_database, 'downgrade', '239')
    _install_at_239(
        engine,
        [(first, 'board', BOARD), (second, 'board', BOARD), (second, 'notes', NOTES)],
    )

    # Act
    _alembic(test_database, 'upgrade', '240')

    # Assert
    with engine.connect() as conn:
        apps = conn.execute(
            text(
                'SELECT org_id, name, bundle, bundle_sha256 FROM org_canvas_app '
                'ORDER BY org_id = :first DESC, name'
            ),
            {'first': first},
        ).all()
    assert [tuple(app) for app in apps] == [
        (first, 'board', BOARD, hashlib.sha256(BOARD).hexdigest()),
        (second, 'board', BOARD, hashlib.sha256(BOARD).hexdigest()),
        (second, 'notes', NOTES, hashlib.sha256(NOTES).hexdigest()),
    ]


def test_upgrade_adds_storage_keyed_per_member_and_per_org(
    engine: Engine, test_database: postgres_testdb.TestDatabase, member
):
    # Arrange
    org_id, user_id = member
    _alembic(test_database, 'downgrade', '239')
    assert STORAGE not in inspect(engine).get_table_names()

    # Act
    _alembic(test_database, 'upgrade', '240')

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


def test_downgrade_removes_both_and_upgrade_runs_again(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org, member
):
    # Arrange
    first = create_org().id
    _alembic(test_database, 'downgrade', '239')
    _install_at_239(engine, [(first, 'board', BOARD)])
    _alembic(test_database, 'upgrade', '240')
    org_id, user_id = member
    _store(engine, org_id, user_id, 'k')

    # Act
    _alembic(test_database, 'downgrade', '239')

    # Assert
    assert STORAGE not in inspect(engine).get_table_names()
    assert 'bundle_sha256' not in _app_columns(engine)
    with engine.connect() as conn:
        kept = conn.execute(text('SELECT bundle FROM org_canvas_app')).scalars()
        assert list(kept) == [BOARD]
    _alembic(test_database, 'upgrade', '240')
    _store(engine, org_id, user_id, 'k')
    assert _owners(engine) == [user_id]
