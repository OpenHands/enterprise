"""Resolver org routing on a self-hosted install, against the test database.

A self-hosted install does not use Git organization claims: a mention goes to
the person's only organization or, when they belong to several, to the one
where they last started a conversation in the app.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from integrations.resolver_org_router import (
    org_note_for_reply,
    resolve_org_for_repo,
    resolve_org_for_user,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from storage.org_git_claim import OrgGitClaim
from storage.org_member import OrgMember
from storage.role import Role
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas

_ROUTER = 'integrations.resolver_org_router'
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def self_hosted(async_session_maker):
    with (
        patch(f'{_ROUTER}.DEPLOYMENT_MODE', 'self_hosted'),
        patch(f'{_ROUTER}.a_session_maker', async_session_maker),
        patch('storage.org_member_store.a_session_maker', async_session_maker),
        patch('storage.org_git_claim_store.a_session_maker', async_session_maker),
    ):
        yield


@pytest.fixture
def join(session_maker):
    """Add a user to an org."""

    def _join(user, org, status='active'):
        with session_maker() as session:
            role = Role(name=f'member-{uuid.uuid4().hex[:8]}', rank=3)
            session.add(role)
            session.flush()
            session.add(
                OrgMember(
                    org_id=org.id,
                    user_id=user.id,
                    role_id=role.id,
                    status=status,
                    llm_api_key='k',
                )
            )
            session.commit()

    return _join


@pytest.fixture
def start_conversation(session_maker):
    """Record a conversation the user has in an org."""

    def _start(user, org, trigger, minutes_ago):
        conversation_id = uuid.uuid4().hex
        with session_maker() as session:
            session.add(
                StoredConversationMetadata(
                    conversation_id=conversation_id,
                    conversation_version='V1',
                    trigger=trigger,
                    created_at=NOW - timedelta(minutes=minutes_ago),
                )
            )
            session.add(
                StoredConversationMetadataSaas(
                    conversation_id=conversation_id, user_id=user.id, org_id=org.id
                )
            )
            session.commit()

    return _start


@pytest.fixture
def two_orgs(create_org, create_user, join):
    """A user who belongs to two team orgs, with the first as current org."""
    first = create_org(name='Platform')
    second = create_org(name='Payments')
    user = create_user(current_org_id=first.id)
    join(user, first)
    join(user, second)
    return user, first, second


async def test_goes_to_the_users_only_org(create_org, create_user, join):
    org = create_org()
    user = create_user(current_org_id=org.id)
    join(user, org)

    assert await resolve_org_for_repo('github', 'acme/repo', str(user.id)) == org.id
    assert await org_note_for_reply(str(user.id), org.id) == ''


async def test_goes_to_the_org_of_the_last_conversation_started_in_the_app(
    two_orgs, start_conversation
):
    """The current org is not what decides: Agent Canvas never updates it."""
    user, first, second = two_orgs
    start_conversation(user, first, 'gui', minutes_ago=60)
    start_conversation(user, second, 'gui', minutes_ago=10)

    assert await resolve_org_for_repo('github', 'acme/repo', str(user.id)) == second.id


async def test_conversations_started_for_the_user_do_not_count(
    two_orgs, start_conversation
):
    """A mention or an automation landing in an org is not the user choosing it."""
    user, first, second = two_orgs
    start_conversation(user, first, 'suggested_task', minutes_ago=60)
    for trigger in ('resolver', 'automation', 'slack', 'openhands_api'):
        start_conversation(user, second, trigger, minutes_ago=5)

    assert await resolve_org_for_user(str(user.id)) == first.id


async def test_goes_to_the_current_org_before_any_conversation(two_orgs):
    user, first, _ = two_orgs

    assert await resolve_org_for_user(str(user.id)) == first.id


async def test_a_claim_by_another_org_is_ignored(two_orgs, session_maker):
    """Claims left over from an earlier release no longer route mentions."""
    user, first, second = two_orgs
    with session_maker() as session:
        session.add(
            OrgGitClaim(
                org_id=second.id,
                provider='github',
                git_organization='acme',
                claimed_by=user.id,
                claimed_at=NOW,
            )
        )
        session.commit()

    assert await resolve_org_for_repo('github', 'acme/repo', str(user.id)) == first.id
    # Git event forwarding still reads the claim when it has to fall back.
    assert await resolve_org_for_repo('github', 'acme/') == second.id


async def test_a_suspended_org_and_an_inactive_membership_are_skipped(
    create_org, create_user, join, start_conversation
):
    suspended = create_org(status='suspended')
    inactive = create_org()
    usable = create_org()
    user = create_user(current_org_id=suspended.id)
    join(user, suspended)
    join(user, inactive, status='inactive')
    join(user, usable)
    start_conversation(user, suspended, 'gui', minutes_ago=1)

    assert await resolve_org_for_user(str(user.id)) == usable.id


async def test_a_hidden_personal_workspace_is_not_used(
    create_org, create_user, join, monkeypatch
):
    """With personal workspaces hidden, work goes to a team org even while the
    account's current org is still the personal one."""
    monkeypatch.setenv('HIDE_PERSONAL_WORKSPACES', 'true')
    user_id = uuid.uuid4()
    personal = create_org(id=user_id)
    default_org = create_org(name='Zeta', is_default=True)
    other = create_org(name='Alpha')
    user = create_user(id=user_id, current_org_id=personal.id)
    for org in (personal, default_org, other):
        join(user, org)

    assert await resolve_org_for_user(str(user.id)) == default_org.id


async def test_the_reply_names_the_org_when_the_user_has_several(two_orgs):
    user, _, second = two_orgs

    note = await org_note_for_reply(str(user.id), second.id)

    assert note == ' in the Payments organization'


async def test_cloud_keeps_its_own_routing(two_orgs):
    """OpenHands Cloud still routes by claim and replies as before."""
    user, _, second = two_orgs
    with patch(f'{_ROUTER}.DEPLOYMENT_MODE', 'cloud'):
        assert await resolve_org_for_user(str(user.id)) is None
        assert await resolve_org_for_repo('github', 'acme/repo', str(user.id)) is None
        assert await org_note_for_reply(str(user.id), second.id) == ''
