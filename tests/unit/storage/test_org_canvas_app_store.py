"""Real-DB tests for OrgCanvasAppStore (Agent Canvas Apps approved for an org)."""

import asyncio
import hashlib
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import sessionmaker

from storage.org_canvas_app import (
    StoredCanvasAppBundle,
    StoredCanvasAppIcon,
    StoredOrgCanvasApp,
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
