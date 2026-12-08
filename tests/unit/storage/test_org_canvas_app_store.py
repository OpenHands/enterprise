"""Real-DB tests for the stores of Agent Canvas Apps approved for an org.

Covers ``OrgCanvasAppStore`` and ``OrgCanvasAppStorageStore``.
"""

import asyncio
import contextlib
import hashlib
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Insert, delete, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker

from storage.org_canvas_app import (
    StoredCanvasAppBundle,
    StoredCanvasAppIcon,
    StoredOrgCanvasApp,
    StoredOrgCanvasAppStorage,
)
from storage.org_canvas_app_storage_store import (
    MAX_APP_STORAGE_BYTES,
    MAX_STORAGE_BYTES,
    MAX_STORAGE_KEYS,
    OrgCanvasAppStorageFullError,
    OrgCanvasAppStorageKeyNotFoundError,
    OrgCanvasAppStorageStore,
)
from storage.org_canvas_app_store import (
    OrgCanvasAppAlreadyExistsError,
    OrgCanvasAppNotFoundError,
    OrgCanvasAppStore,
)
from storage.org_member import OrgMember
from storage.role import Role

ORG_ID = UUID('d4444444-4444-4444-4444-444444444444')
ALICE = UUID('d5555555-5555-5555-5555-555555555555')
BOB = UUID('d6666666-6666-6666-6666-666666666666')
BUNDLE = b'export function activate() {}\n'
BUNDLE_SHA256 = hashlib.sha256(BUNDLE).hexdigest()
OTHER_BUNDLE = b'export function activate() { return 1 }\n'
ICON = b'<svg xmlns="http://www.w3.org/2000/svg"/>\n'
ICON_SHA256 = hashlib.sha256(ICON).hexdigest()
OTHER_ICON = b'<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>\n'


def _app(name: str = 'board', org_id: UUID = ORG_ID) -> StoredOrgCanvasApp:
    return StoredOrgCanvasApp(
        org_id=org_id,
        name=name,
        source='github:acme/canvas-apps',
        requested_ref='main',
        resolved_ref='a' * 40,
        repo_path=f'apps/{name}',
        manifest={
            'schema_version': 1,
            'name': name,
            'display_name': name.title(),
            'version': '0.1.0',
            'entrypoint': 'extension.js',
        },
        installed_at=datetime(2026, 11, 27, tzinfo=UTC),
    )


@pytest.fixture
def store(async_session_maker, create_org):
    create_org(id=ORG_ID)
    with patch('storage.org_canvas_app_store.a_session_maker', async_session_maker):
        yield OrgCanvasAppStore(ORG_ID)


@pytest.fixture
def members(store, session_maker, create_user):
    """``org_member`` rows for Alice and Bob in ``ORG_ID``."""
    with session_maker() as session:
        role = Role(name=f'member-{uuid4().hex[:8]}', rank=3)
        session.add(role)
        session.commit()
        role_id = role.id
    for user_id in (ALICE, BOB):
        create_user(id=user_id, current_org_id=ORG_ID)
        with session_maker() as session:
            session.add(
                OrgMember(
                    org_id=ORG_ID,
                    user_id=user_id,
                    role_id=role_id,
                    llm_api_key='k',
                    status='active',
                )
            )
            session.commit()


async def _enabled(store: OrgCanvasAppStore, user_id: UUID) -> dict[str, bool]:
    return {app.name: enabled for app, enabled in await store.list_for(user_id)}


async def test_a_member_switches_an_app_on_for_themselves_only(store, members):
    # Arrange
    await store.create(_app('board'), BUNDLE)

    # Act
    await store.set_enabled(ALICE, 'board', True)

    # Assert
    assert await _enabled(store, ALICE) == {'board': True}
    assert await _enabled(store, BOB) == {'board': False}


async def test_a_member_switches_an_app_off_again(store, members):
    # Arrange
    await store.create(_app('board'), BUNDLE)
    await store.set_enabled(ALICE, 'board', True)

    # Act
    await store.set_enabled(ALICE, 'board', False)

    # Assert
    assert await _enabled(store, ALICE) == {'board': False}


async def test_an_app_the_org_does_not_have_cannot_be_switched_on(store, members):
    with pytest.raises(OrgCanvasAppNotFoundError):
        await store.set_enabled(ALICE, 'missing', True)


async def test_an_org_cannot_have_two_apps_of_the_same_name(store):
    # Arrange
    await store.create(_app('board'), BUNDLE)

    # Act / Assert
    with pytest.raises(OrgCanvasAppAlreadyExistsError):
        await store.create(_app('board'), BUNDLE)


async def test_removing_an_app_switches_it_off_for_every_member(store, members):
    # Arrange
    await store.create(_app('board'), BUNDLE)
    await store.set_enabled(ALICE, 'board', True)
    await store.set_enabled(BOB, 'board', True)

    # Act
    removed = await store.delete('board')

    # Assert
    assert removed is True
    assert await _enabled(store, ALICE) == {}
    # Approving the same name again does not bring anyone's choice back.
    await store.create(_app('board'), BUNDLE)
    assert await _enabled(store, ALICE) == {'board': False}
    assert await _enabled(store, BOB) == {'board': False}


async def test_removing_an_app_the_org_does_not_have_reports_nothing_removed(store):
    assert await store.delete('missing') is False


async def test_the_stored_entrypoint_is_served_until_the_app_is_removed(store):
    # Arrange
    await store.create(_app('board'), BUNDLE)

    # Act
    stored = await store.get_bundle('board')
    await store.delete('board')

    # Assert
    assert stored == (BUNDLE_SHA256, BUNDLE)
    assert await store.get_bundle('board') is None


async def test_apps_belong_to_one_org(store, members, async_session_maker, create_org):
    # Arrange
    other_org = create_org()
    await store.create(_app('board'), BUNDLE)

    # Act
    with patch('storage.org_canvas_app_store.a_session_maker', async_session_maker):
        other = OrgCanvasAppStore(other_org.id)
        listed = await other.list_for(ALICE)
        bundle = await other.get_bundle('board')

    # Assert
    assert listed == []
    assert bundle is None


async def test_a_member_with_an_app_switched_on_can_still_leave_the_org(
    store, members, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)
    await store.set_enabled(ALICE, 'board', True)
    await store.set_enabled(BOB, 'board', True)

    # Act
    with session_maker() as session:
        session.execute(
            delete(OrgMember).where(
                OrgMember.org_id == ORG_ID, OrgMember.user_id == ALICE
            )
        )
        session.commit()

    # Assert
    assert await _enabled(store, BOB) == {'board': True}


def _stored_bundles(session_maker: sessionmaker) -> set[str]:
    with session_maker() as session:
        return set(session.execute(select(StoredCanvasAppBundle.sha256)).scalars())


@pytest.fixture
def other_store(store, create_org) -> OrgCanvasAppStore:
    """The store of a second organization."""
    return OrgCanvasAppStore(create_org().id)


async def test_orgs_approving_the_same_code_share_one_stored_entrypoint(
    store, other_store, session_maker
):
    # Act
    await store.create(_app('board'), BUNDLE)
    await other_store.create(_app('board', other_store.org_id), BUNDLE)

    # Assert
    assert _stored_bundles(session_maker) == {BUNDLE_SHA256}
    assert await store.get_bundle_sha256('board') == BUNDLE_SHA256
    assert await other_store.get_bundle('board') == (BUNDLE_SHA256, BUNDLE)


async def test_different_code_is_stored_separately(store, other_store, session_maker):
    # Act
    await store.create(_app('board'), BUNDLE)
    await other_store.create(_app('board', other_store.org_id), OTHER_BUNDLE)

    # Assert
    other_sha256 = hashlib.sha256(OTHER_BUNDLE).hexdigest()
    assert _stored_bundles(session_maker) == {BUNDLE_SHA256, other_sha256}
    assert await other_store.get_bundle('board') == (other_sha256, OTHER_BUNDLE)


async def test_removing_an_app_keeps_the_entrypoint_another_org_uses(
    store, other_store, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)
    await other_store.create(_app('board', other_store.org_id), BUNDLE)

    # Act
    removed = await store.delete('board')

    # Assert
    assert removed is True
    assert await store.get_bundle_sha256('board') is None
    assert await other_store.get_bundle('board') == (BUNDLE_SHA256, BUNDLE)
    assert _stored_bundles(session_maker) == {BUNDLE_SHA256}


async def test_removing_the_last_app_using_an_entrypoint_removes_it(
    store, other_store, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)
    await store.create(_app('notes'), BUNDLE)
    await other_store.create(_app('board', other_store.org_id), OTHER_BUNDLE)

    # Act
    await store.delete('board')
    kept_while_notes_uses_it = _stored_bundles(session_maker)
    await store.delete('notes')

    # Assert
    other_sha256 = hashlib.sha256(OTHER_BUNDLE).hexdigest()
    assert kept_while_notes_uses_it == {BUNDLE_SHA256, other_sha256}
    assert _stored_bundles(session_maker) == {other_sha256}


async def test_an_app_can_be_approved_again_after_its_entrypoint_was_removed(
    store, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)
    await store.delete('board')

    # Act
    await store.create(_app('board'), BUNDLE)

    # Assert
    assert await store.get_bundle('board') == (BUNDLE_SHA256, BUNDLE)
    assert _stored_bundles(session_maker) == {BUNDLE_SHA256}


async def _until_sessions_wait_on_a_lock(
    session_maker: sessionmaker, count: int
) -> None:
    for _ in range(200):
        with session_maker() as session:
            waiting = session.execute(
                text(
                    'SELECT count(*) FROM pg_stat_activity '
                    'WHERE datname = current_database() '
                    "AND wait_event_type = 'Lock'"
                )
            ).scalar_one()
        if waiting >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f'fewer than {count} sessions wait on a lock')


async def test_an_install_racing_the_removal_of_its_entrypoint_stores_it_again(
    store, other_store, async_session_maker, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)

    # Act: a removal of the last app using the entrypoint has deleted it but
    # not committed yet when another org approves the same code.
    async with async_session_maker() as removal:
        await removal.execute(
            delete(StoredOrgCanvasApp).where(StoredOrgCanvasApp.org_id == ORG_ID)
        )
        await removal.execute(delete(StoredCanvasAppBundle))
        install = asyncio.create_task(
            other_store.create(_app('board', other_store.org_id), BUNDLE)
        )
        await _until_sessions_wait_on_a_lock(session_maker, 1)
        await removal.commit()
    await install

    # Assert
    assert await other_store.get_bundle('board') == (BUNDLE_SHA256, BUNDLE)


async def test_a_removal_racing_an_install_of_the_same_code_keeps_the_entrypoint(
    store, other_store, async_session_maker, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)

    # Act: hold the other org's row so its install stops after storing the
    # entrypoint and before adding its app, then remove the last app using it.
    async with async_session_maker() as blocker:
        await blocker.execute(
            text('SELECT 1 FROM org WHERE id = :id FOR UPDATE'),
            {'id': other_store.org_id},
        )
        install = asyncio.create_task(
            other_store.create(_app('board', other_store.org_id), BUNDLE)
        )
        await _until_sessions_wait_on_a_lock(session_maker, 1)
        removal = asyncio.create_task(store.delete('board'))
        await _until_sessions_wait_on_a_lock(session_maker, 2)
        await blocker.rollback()
    await install
    removed = await removal

    # Assert
    assert removed is True
    assert await other_store.get_bundle('board') == (BUNDLE_SHA256, BUNDLE)


# --- What an app stores ---


def _storage(user_id: UUID | None, name: str = 'board') -> OrgCanvasAppStorageStore:
    return OrgCanvasAppStorageStore(ORG_ID, name, user_id)


@pytest.fixture
async def board(store, members, async_session_maker):
    """The ``board`` app approved for ``ORG_ID``; its storage on the test DB."""
    await store.create(_app('board'), BUNDLE)
    with patch(
        'storage.org_canvas_app_storage_store.a_session_maker', async_session_maker
    ):
        yield


def _fill(
    session_maker: sessionmaker, user_id: UUID | None, count: int, size: int = 1
) -> None:
    """Store ``count`` keys for ``board`` without going through the store.

    Each counts as ``size`` bytes, whatever its value.
    """
    app = _app('board')
    with session_maker() as session:
        session.execute(
            insert(StoredOrgCanvasAppStorage),
            [
                {
                    'org_id': ORG_ID,
                    'name': 'board',
                    'user_id': user_id,
                    'key': f'fill/{index:04d}',
                    'value': index,
                    'size': size,
                    'source': app.source,
                    'repo_path': app.repo_path,
                }
                for index in range(count)
            ],
        )
        session.commit()


def _stored_owners(session_maker: sessionmaker) -> list[UUID | None]:
    with session_maker() as session:
        return list(
            session.execute(
                select(StoredOrgCanvasAppStorage.user_id).order_by(
                    StoredOrgCanvasAppStorage.user_id.nulls_first()
                )
            ).scalars()
        )


@pytest.mark.parametrize('user_id', [ALICE, None], ids=['user', 'org'])
async def test_a_value_is_stored_read_listed_and_deleted(board, user_id):
    # Arrange
    storage = _storage(user_id)
    value = {'title': 'Sprint', 'cards': [1, 2.5, 'three', None, True]}

    # Act
    await storage.put('boards/sprint', value)
    read = await storage.get('boards/sprint')
    listed = await storage.list_keys()
    await storage.delete('boards/sprint')

    # Assert
    assert read == value
    assert listed == ['boards/sprint']
    assert await storage.list_keys() == []
    with pytest.raises(OrgCanvasAppStorageKeyNotFoundError):
        await storage.get('boards/sprint')


async def test_storing_a_key_again_replaces_its_value(board):
    # Arrange
    await _storage(ALICE).put('k', [1])

    # Act
    await _storage(ALICE).put('k', {'two': 2})

    # Assert
    assert await _storage(ALICE).get('k') == {'two': 2}
    assert await _storage(ALICE).list_keys() == ['k']


@pytest.mark.parametrize('value', [None, 0, '', [], {}, 'a\u0000b'])
async def test_any_json_value_is_stored_as_is(board, value):
    # Act
    await _storage(ALICE).put('k', value)
    await _storage(ALICE).put('k', value)

    # Assert
    assert await _storage(ALICE).get('k') == value


async def test_a_member_sees_only_their_own_keys_and_the_orgs(board):
    # Act
    await _storage(ALICE).put('k', 'alice')
    await _storage(BOB).put('k', 'bob')
    await _storage(None).put('k', 'org')
    await _storage(BOB).delete('k')

    # Assert
    assert await _storage(ALICE).get('k') == 'alice'
    assert await _storage(None).get('k') == 'org'
    with pytest.raises(OrgCanvasAppStorageKeyNotFoundError):
        await _storage(BOB).get('k')


async def test_an_absent_key_cannot_be_deleted(board):
    with pytest.raises(OrgCanvasAppStorageKeyNotFoundError):
        await _storage(ALICE).delete('missing')


@pytest.mark.parametrize(
    'use',
    [
        lambda storage: storage.list_keys(),
        lambda storage: storage.get('k'),
        lambda storage: storage.put('k', 1),
        lambda storage: storage.delete('k'),
    ],
    ids=['list', 'get', 'put', 'delete'],
)
async def test_an_app_the_org_has_not_approved_stores_nothing(
    board, other_store, session_maker, use
):
    # Arrange: another organization approved an app of that name.
    await other_store.create(_app('notes', other_store.org_id), BUNDLE)

    # Act / Assert
    with pytest.raises(OrgCanvasAppNotFoundError):
        await use(_storage(ALICE, 'notes'))
    assert _stored_owners(session_maker) == []


async def test_keys_are_listed_by_prefix_in_code_point_order(board):
    # Arrange
    for key in ['b', 'a_b', 'B', 'a/x', 'a.b', 'ab', 'a-b', 'A', 'a/x/y']:
        await _storage(ALICE).put(key, key)

    # Act
    everything = await _storage(ALICE).list_keys()
    under_a = await _storage(ALICE).list_keys('a')
    under_a_slash = await _storage(ALICE).list_keys('a/')
    # ``_`` and ``%`` match only themselves, not any character.
    under_a_underscore = await _storage(ALICE).list_keys('a_')
    under_percent = await _storage(ALICE).list_keys('%')

    # Assert
    assert everything == ['A', 'B', 'a-b', 'a.b', 'a/x', 'a/x/y', 'a_b', 'ab', 'b']
    assert under_a == ['a-b', 'a.b', 'a/x', 'a/x/y', 'a_b', 'ab']
    assert under_a_slash == ['a/x', 'a/x/y']
    assert under_a_underscore == ['a_b']
    assert under_percent == []


async def test_a_new_key_past_the_limit_is_refused(board, session_maker):
    # Arrange
    _fill(session_maker, ALICE, MAX_STORAGE_KEYS - 1)
    await _storage(ALICE).put('last', 1)

    # Act / Assert
    with pytest.raises(OrgCanvasAppStorageFullError):
        await _storage(ALICE).put('one-too-many', 1)
    assert len(await _storage(ALICE).list_keys()) == MAX_STORAGE_KEYS


async def test_a_key_can_still_be_replaced_or_deleted_at_the_limit(
    board, session_maker
):
    # Arrange
    _fill(session_maker, ALICE, MAX_STORAGE_KEYS)

    # Act
    await _storage(ALICE).put('fill/0000', 'replaced')
    await _storage(ALICE).delete('fill/0001')
    await _storage(ALICE).put('new', 'fits again')

    # Assert
    assert await _storage(ALICE).get('fill/0000') == 'replaced'
    assert await _storage(ALICE).get('new') == 'fits again'


async def test_the_limit_counts_each_owner_and_app_separately(
    board, store, session_maker
):
    # Arrange
    await store.create(_app('notes'), BUNDLE)
    _fill(session_maker, ALICE, MAX_STORAGE_KEYS)

    # Act
    await _storage(BOB).put('k', 1)
    await _storage(None).put('k', 1)
    await _storage(ALICE, 'notes').put('k', 1)

    # Assert
    with pytest.raises(OrgCanvasAppStorageFullError):
        await _storage(ALICE).put('k', 1)


@pytest.mark.parametrize('user_id', [ALICE, None], ids=['user', 'org'])
async def test_a_write_past_the_owners_byte_limit_is_refused(
    board, session_maker, user_id
):
    # Arrange: one byte left; ``"ab"`` is 4 bytes, ``1`` is 1.
    _fill(session_maker, user_id, 1, size=MAX_STORAGE_BYTES - 1)

    # Act / Assert
    with pytest.raises(OrgCanvasAppStorageFullError, match='25 MiB here'):
        await _storage(user_id).put('k', 'ab')
    await _storage(user_id).put('k', 1)
    assert await _storage(user_id).get('k') == 1


async def test_a_write_that_does_not_grow_the_storage_works_past_the_limit(
    board, session_maker
):
    # Arrange: ``fill/0000`` counts 2 bytes, and Alice is past her limit.
    _fill(session_maker, ALICE, 1, size=2)
    await _storage(ALICE).put('big', 0)
    with session_maker() as session:
        session.execute(
            text("UPDATE org_canvas_app_storage SET size = :size WHERE key = 'big'"),
            {'size': MAX_STORAGE_BYTES},
        )
        session.commit()

    # Act: the same size, then smaller.
    await _storage(ALICE).put('fill/0000', 22)
    await _storage(ALICE).put('fill/0000', 3)

    # Assert
    assert await _storage(ALICE).get('fill/0000') == 3
    with pytest.raises(OrgCanvasAppStorageFullError):
        await _storage(ALICE).put('fill/0000', 'grows')


async def test_a_write_past_the_apps_byte_limit_in_the_org_is_refused(
    board, session_maker
):
    # Arrange: Alice's keys (put there directly) leave the app one byte.
    _fill(session_maker, ALICE, 1, size=MAX_APP_STORAGE_BYTES - 1)

    # Act / Assert
    with pytest.raises(OrgCanvasAppStorageFullError, match='in this organization'):
        await _storage(BOB).put('k', 'ab')
    await _storage(BOB).put('k', 1)


@pytest.fixture
def inserts_wait_for_each_other():
    """Hold each storage INSERT until two are waiting, or for one second.

    Two writes that both counted the keys before either inserted get there
    together; a write that cannot start until the other commits waits alone.
    """
    execute = AsyncSession.execute
    waiting = 0
    both = asyncio.Event()

    async def _execute(self, statement, *args, **kwargs):
        nonlocal waiting
        if (
            isinstance(statement, Insert)
            and statement.table.name == 'org_canvas_app_storage'
        ):
            waiting += 1
            if waiting == 2:
                both.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(both.wait(), 1)
        return await execute(self, statement, *args, **kwargs)

    with patch.object(AsyncSession, 'execute', _execute):
        yield


@pytest.mark.parametrize('user_id', [ALICE, None], ids=['user', 'org'])
async def test_two_new_keys_written_at_once_cannot_pass_the_limit(
    board, session_maker, inserts_wait_for_each_other, user_id
):
    # Arrange
    _fill(session_maker, user_id, MAX_STORAGE_KEYS - 1)

    # Act
    results = await asyncio.gather(
        _storage(user_id).put('x', 1),
        _storage(user_id).put('y', 1),
        return_exceptions=True,
    )

    # Assert
    assert sorted(type(result).__name__ for result in results) == [
        'NoneType',
        'OrgCanvasAppStorageFullError',
    ]
    assert len(await _storage(user_id).list_keys()) == MAX_STORAGE_KEYS


async def test_two_owners_writing_at_once_cannot_pass_the_apps_byte_limit(
    board, session_maker, inserts_wait_for_each_other
):
    # Arrange: room for one more byte in the org.
    _fill(session_maker, ALICE, 1, size=MAX_APP_STORAGE_BYTES - 1)

    # Act
    results = await asyncio.gather(
        _storage(BOB).put('x', 1), _storage(None).put('y', 1), return_exceptions=True
    )

    # Assert
    assert sorted(type(result).__name__ for result in results) == [
        'NoneType',
        'OrgCanvasAppStorageFullError',
    ]


async def test_storage_outlives_removing_and_approving_the_app_again(board, store):
    # Arrange
    await _storage(ALICE).put('k', 'alice')
    await _storage(None).put('k', 'org')

    # Act
    await store.delete('board')
    with pytest.raises(OrgCanvasAppNotFoundError):
        await _storage(ALICE).get('k')
    await store.create(_app('board'), OTHER_BUNDLE)

    # Assert
    assert await _storage(ALICE).get('k') == 'alice'
    assert await _storage(None).get('k') == 'org'


@pytest.mark.parametrize(
    'change',
    [
        {'source': 'github:mallory/canvas-apps'},
        {'repo_path': 'apps/other'},
        {'repo_path': None},
    ],
    ids=['source', 'path', 'no-path'],
)
async def test_an_app_approved_from_elsewhere_under_the_name_starts_empty(
    board, store, session_maker, change
):
    # Arrange
    await _storage(ALICE).put('k', 'alice')
    await _storage(None).put('k', 'org')
    await store.delete('board')
    other = _app('board')
    for column, value in change.items():
        setattr(other, column, value)

    # Act
    await store.create(other, OTHER_BUNDLE)

    # Assert
    assert _stored_owners(session_maker) == []
    assert await _storage(ALICE).list_keys() == []


async def test_a_failed_approval_under_a_taken_name_keeps_the_storage(
    board, store, session_maker
):
    # Arrange
    await _storage(ALICE).put('k', 'alice')
    other = _app('board')
    other.source = 'github:mallory/canvas-apps'

    # Act
    with pytest.raises(OrgCanvasAppAlreadyExistsError):
        await store.create(other, OTHER_BUNDLE)

    # Assert
    assert await _storage(ALICE).get('k') == 'alice'


async def test_a_member_leaving_takes_only_their_own_keys(board, session_maker):
    # Arrange
    await _storage(ALICE).put('k', 'alice')
    await _storage(BOB).put('k', 'bob')
    await _storage(None).put('k', 'org')

    # Act
    with session_maker() as session:
        session.execute(
            delete(OrgMember).where(
                OrgMember.org_id == ORG_ID, OrgMember.user_id == ALICE
            )
        )
        session.commit()

    # Assert
    assert _stored_owners(session_maker) == [None, BOB]


async def test_deleting_the_org_takes_its_keys(
    board, other_store, async_session_maker, session_maker
):
    # Arrange
    await other_store.create(_app('board', other_store.org_id), BUNDLE)
    await OrgCanvasAppStorageStore(other_store.org_id, 'board', None).put('k', 1)
    await _storage(None).put('k', 'kept')

    # Act
    with session_maker() as session:
        session.execute(
            text('DELETE FROM org WHERE id = :o'), {'o': other_store.org_id}
        )
        session.commit()

    # Assert
    assert _stored_owners(session_maker) == [None]
    assert await _storage(None).get('k') == 'kept'


# --- Icons ---


def _stored_icons(session_maker: sessionmaker) -> set[str]:
    with session_maker() as session:
        return set(session.execute(select(StoredCanvasAppIcon.sha256)).scalars())


async def test_the_stored_icon_is_served_until_the_app_is_removed(store, session_maker):
    # Arrange
    await store.create(_app('board'), BUNDLE, icon=ICON)

    # Act
    sha256 = await store.get_icon_sha256('board')
    stored = await store.get_icon('board')
    await store.delete('board')

    # Assert
    assert sha256 == ICON_SHA256
    assert stored == (ICON_SHA256, ICON)
    assert await store.get_icon('board') is None
    assert _stored_icons(session_maker) == set()


async def test_an_app_without_an_icon_has_none_and_is_removed_cleanly(
    store, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE)

    # Act
    sha256 = await store.get_icon_sha256('board')
    icon = await store.get_icon('board')
    removed = await store.delete('board')

    # Assert
    assert (sha256, icon, removed) == (None, None, True)
    assert _stored_bundles(session_maker) == set()


async def test_another_org_does_not_get_the_icon(store, other_store):
    # Arrange
    await store.create(_app('board'), BUNDLE, icon=ICON)

    # Act / Assert
    assert await other_store.get_icon_sha256('board') is None
    assert await other_store.get_icon('board') is None


async def test_apps_with_the_same_icon_share_one_stored_icon(
    store, other_store, session_maker
):
    # Act: different code, same icon.
    await store.create(_app('board'), BUNDLE, icon=ICON)
    await other_store.create(_app('board', other_store.org_id), OTHER_BUNDLE, icon=ICON)

    # Assert
    assert _stored_icons(session_maker) == {ICON_SHA256}
    assert await other_store.get_icon('board') == (ICON_SHA256, ICON)


async def test_removing_the_last_app_using_an_icon_removes_it(
    store, other_store, session_maker
):
    # Arrange
    await store.create(_app('board'), BUNDLE, icon=ICON)
    await other_store.create(_app('board', other_store.org_id), OTHER_BUNDLE, icon=ICON)
    await store.create(_app('notes'), BUNDLE, icon=OTHER_ICON)

    # Act
    await store.delete('board')
    kept_while_the_other_org_uses_it = _stored_icons(session_maker)
    await other_store.delete('board')

    # Assert
    other_sha256 = hashlib.sha256(OTHER_ICON).hexdigest()
    assert kept_while_the_other_org_uses_it == {ICON_SHA256, other_sha256}
    assert _stored_icons(session_maker) == {other_sha256}
    assert await store.get_icon('notes') == (other_sha256, OTHER_ICON)


async def test_an_install_racing_the_removal_of_its_icon_stores_it_again(
    store, other_store, async_session_maker, session_maker
):
    # Arrange: different code, so only the icon is shared.
    await store.create(_app('board'), BUNDLE, icon=ICON)

    # Act: a removal of the last app using the icon has deleted it but not
    # committed yet when another org approves an app with the same icon.
    async with async_session_maker() as removal:
        await removal.execute(
            delete(StoredOrgCanvasApp).where(StoredOrgCanvasApp.org_id == ORG_ID)
        )
        await removal.execute(delete(StoredCanvasAppIcon))
        install = asyncio.create_task(
            other_store.create(
                _app('board', other_store.org_id), OTHER_BUNDLE, icon=ICON
            )
        )
        await _until_sessions_wait_on_a_lock(session_maker, 1)
        await removal.commit()
    await install

    # Assert
    assert await other_store.get_icon('board') == (ICON_SHA256, ICON)


async def test_a_removal_racing_an_install_of_the_same_icon_keeps_it(
    store, other_store, async_session_maker, session_maker
):
    # Arrange: different code, so only the icon lock orders the two.
    await store.create(_app('board'), BUNDLE, icon=ICON)

    # Act: hold the other org's row so its install stops after storing the
    # icon and before adding its app, then remove the last app using it.
    async with async_session_maker() as blocker:
        await blocker.execute(
            text('SELECT 1 FROM org WHERE id = :id FOR UPDATE'),
            {'id': other_store.org_id},
        )
        install = asyncio.create_task(
            other_store.create(
                _app('board', other_store.org_id), OTHER_BUNDLE, icon=ICON
            )
        )
        await _until_sessions_wait_on_a_lock(session_maker, 1)
        removal = asyncio.create_task(store.delete('board'))
        await _until_sessions_wait_on_a_lock(session_maker, 2)
        await blocker.rollback()
    await install
    removed = await removal

    # Assert
    assert removed is True
    assert await other_store.get_icon('board') == (ICON_SHA256, ICON)
