"""Real-DB test for migration 231: each Agent Canvas App entrypoint and icon
stored once."""

import hashlib

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests import postgres_testdb

BOARD = b'export function activate() {}\n'
NOTES = b'export function activate() { return 1 }\n'


def _app_columns(engine: Engine) -> set[str]:
    return {c['name'] for c in inspect(engine).get_columns('org_canvas_app')}


def _install_at_230(engine: Engine, apps: list[tuple]) -> None:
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


def test_upgrade_stores_each_existing_entrypoint_once(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    # Arrange
    first, second = create_org().id, create_org().id
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )
    _install_at_230(
        engine,
        [(first, 'board', BOARD), (second, 'board', BOARD), (second, 'notes', NOTES)],
    )

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )

    # Assert
    with engine.connect() as conn:
        bundles = dict(
            conn.execute(text('SELECT sha256, content FROM canvas_app_bundle')).all()
        )
        apps = dict(
            conn.execute(
                text(
                    'SELECT name, bundle_sha256 FROM org_canvas_app WHERE org_id = :o'
                ),
                {'o': second},
            ).all()
        )
    assert bundles == {
        hashlib.sha256(BOARD).hexdigest(): BOARD,
        hashlib.sha256(NOTES).hexdigest(): NOTES,
    }
    assert apps == {
        'board': hashlib.sha256(BOARD).hexdigest(),
        'notes': hashlib.sha256(NOTES).hexdigest(),
    }
    assert 'bundle' not in _app_columns(engine)
    # Existing apps have no icon until they are approved again.
    with engine.connect() as conn:
        icons = conn.execute(text('SELECT icon_sha256 FROM org_canvas_app')).scalars()
        assert list(icons) == [None, None, None]
        assert conn.execute(text('SELECT count(*) FROM canvas_app_icon')).scalar() == 0


def test_downgrade_puts_each_entrypoint_back_and_upgrade_runs_again(
    engine: Engine, test_database: postgres_testdb.TestDatabase, create_org
):
    # Arrange
    first, second = create_org().id, create_org().id
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )
    _install_at_230(engine, [(first, 'board', BOARD), (second, 'board', BOARD)])
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO canvas_app_icon VALUES ('i', '<svg/>'::bytea)"))
        conn.execute(text("UPDATE org_canvas_app SET icon_sha256 = 'i'"))

    # Act
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'downgrade', '230'
    )

    # Assert
    assert 'canvas_app_bundle' not in inspect(engine).get_table_names()
    assert 'canvas_app_icon' not in inspect(engine).get_table_names()
    assert 'bundle_sha256' not in _app_columns(engine)
    assert 'icon_sha256' not in _app_columns(engine)
    with engine.connect() as conn:
        restored = conn.execute(text('SELECT bundle FROM org_canvas_app')).scalars()
        assert list(restored) == [BOARD, BOARD]
    postgres_testdb.run_alembic(
        test_database.server, test_database.name, 'upgrade', '231'
    )
    with engine.connect() as conn:
        count = conn.execute(text('SELECT count(*) FROM canvas_app_bundle')).scalar()
    assert count == 1
