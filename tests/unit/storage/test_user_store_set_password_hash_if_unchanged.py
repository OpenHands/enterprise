"""DB-backed tests for ``UserStore.set_password_hash_if_unchanged``.

The one-time sign-up link (``server.routes.idp``) writes the new password
through it, so two simultaneous uses of one link cannot both succeed.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from storage.user import User
from storage.user_store import UserStore


@pytest.fixture
def patched_user_session(async_session_maker):
    """Patch ``a_session_maker`` in ``storage.user_store`` to the test DB."""
    with patch('storage.user_store.a_session_maker', async_session_maker) as p:
        yield p


def _stored_hash(session_maker, user_id) -> str | None:
    with session_maker() as session:
        return session.get(User, user_id).password_hash


@pytest.mark.asyncio
async def test_sets_the_hash_of_an_account_without_a_password(
    patched_user_session, session_maker, create_user
):
    user = create_user(password_hash=None)

    changed = await UserStore.set_password_hash_if_unchanged(str(user.id), 'new', None)

    assert changed is True
    assert _stored_hash(session_maker, user.id) == 'new'


@pytest.mark.asyncio
async def test_sets_the_hash_when_it_is_the_expected_one(
    patched_user_session, session_maker, create_user
):
    user = create_user(password_hash='old')

    changed = await UserStore.set_password_hash_if_unchanged(str(user.id), 'new', 'old')

    assert changed is True
    assert _stored_hash(session_maker, user.id) == 'new'


@pytest.mark.asyncio
async def test_leaves_the_hash_alone_when_it_was_changed_meanwhile(
    patched_user_session, session_maker, create_user
):
    user = create_user(password_hash='changed-by-someone-else')

    changed = await UserStore.set_password_hash_if_unchanged(str(user.id), 'new', 'old')

    assert changed is False
    assert _stored_hash(session_maker, user.id) == 'changed-by-someone-else'


@pytest.mark.asyncio
async def test_a_password_appearing_meanwhile_blocks_a_write_expecting_none(
    patched_user_session, session_maker, create_user
):
    user = create_user(password_hash='set-by-someone-else')

    changed = await UserStore.set_password_hash_if_unchanged(str(user.id), 'new', None)

    assert changed is False
    assert _stored_hash(session_maker, user.id) == 'set-by-someone-else'


@pytest.mark.asyncio
async def test_an_expected_hash_does_not_match_an_account_without_a_password(
    patched_user_session, session_maker, create_user
):
    user = create_user(password_hash=None)

    changed = await UserStore.set_password_hash_if_unchanged(str(user.id), 'new', 'old')

    assert changed is False
    assert _stored_hash(session_maker, user.id) is None


@pytest.mark.asyncio
async def test_two_uses_of_one_link_cannot_both_succeed(
    patched_user_session, session_maker, create_user
):
    """Both requests read ``old`` before either writes."""
    user = create_user(password_hash='old')

    first = await UserStore.set_password_hash_if_unchanged(str(user.id), 'first', 'old')
    second = await UserStore.set_password_hash_if_unchanged(
        str(user.id), 'second', 'old'
    )

    assert (first, second) == (True, False)
    assert _stored_hash(session_maker, user.id) == 'first'


@pytest.mark.asyncio
async def test_false_for_an_unknown_user(patched_user_session):
    changed = await UserStore.set_password_hash_if_unchanged(
        str(uuid.uuid4()), 'new', None
    )

    assert changed is False
