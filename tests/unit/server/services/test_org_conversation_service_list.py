"""Sorting and default listing of OrgConversationService.list_org_conversations."""

from datetime import datetime, timedelta, timezone

import pytest

from server.services.org_conversation_service import OrgConversationService
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture
def org_with_conversations(create_org, create_user, async_session_maker):
    org = create_org()
    alice = create_user(current_org_id=org.id, email='alice@acme.test')
    bob = create_user(current_org_id=org.id, email='bob@acme.test')
    rows = [
        # id, user, (prompt, completion), hours ago, minutes long, agent, llm,
        # trigger, status. Last-updated order (c1, c2, c3) differs from every
        # sort below, so a sort that falls back to it fails.
        ('c1', bob, (10, 5), 10, 30, 'openhands', 'gpt-5', 'slack', 'finished'),
        ('c2', alice, (100, 0), 2, 5, 'acp', 'claude-sonnet', 'gui', None),
        ('c3', alice, (1, 1), 3, 120, 'acp', 'gemini-pro', None, 'running'),
    ]

    async def _seed():
        async with async_session_maker() as session:
            for cid, user, tokens, hours, minutes, kind, llm, trig, status in rows:
                prompt, completion = tokens
                created = NOW - timedelta(hours=hours)
                session.add(
                    StoredConversationMetadata(
                        conversation_id=cid,
                        conversation_version='V1',
                        created_at=created,
                        last_updated_at=created + timedelta(minutes=minutes),
                        prompt_tokens=prompt,
                        completion_tokens=completion,
                        agent_kind=kind,
                        llm_model=llm,
                        trigger=trig,
                        execution_status=status,
                    )
                )
                session.add(
                    StoredConversationMetadataSaas(
                        conversation_id=cid, user_id=user.id, org_id=org.id
                    )
                )
            await session.commit()

    return org, _seed


async def _ids(async_session_maker, org_id, **kwargs) -> list[str]:
    async with async_session_maker() as session:
        page = await OrgConversationService(db_session=session).list_org_conversations(
            org_id=org_id, **kwargs
        )
    return [item.id for item in page.items]


@pytest.mark.parametrize(
    ('sort_by', 'expected_asc', 'expected_desc'),
    [
        # Alice's two rows tie and fall back to the conversation id.
        ('user_email', ['c2', 'c3', 'c1'], ['c1', 'c3', 'c2']),
        ('total_tokens', ['c3', 'c1', 'c2'], ['c2', 'c1', 'c3']),
        ('duration', ['c2', 'c1', 'c3'], ['c3', 'c1', 'c2']),
        # Agent labels: c1 OpenHands, c2 Claude, c3 Gemini.
        ('agent', ['c2', 'c3', 'c1'], ['c1', 'c3', 'c2']),
        # A missing trigger sorts last in both directions.
        ('trigger', ['c2', 'c1', 'c3'], ['c1', 'c2', 'c3']),
    ],
)
async def test_sorts_by_each_column(
    org_with_conversations, async_session_maker, sort_by, expected_asc, expected_desc
):
    org, seed = org_with_conversations
    await seed()

    asc = await _ids(async_session_maker, org.id, sort_by=sort_by, sort_order='asc')
    desc = await _ids(async_session_maker, org.id, sort_by=sort_by, sort_order='desc')

    assert asc == expected_asc
    assert desc == expected_desc


async def test_pages_through_ties_without_skipping_rows(
    org_with_conversations, async_session_maker
):
    org, seed = org_with_conversations
    await seed()

    # Every row has the same title (NULL), so only the tiebreaker orders them.
    seen = [
        (
            await _ids(
                async_session_maker, org.id, sort_by='title', page=page, per_page=1
            )
        )[0]
        for page in (1, 2, 3)
    ]

    assert sorted(seen) == ['c1', 'c2', 'c3']


async def test_lists_every_status_when_no_status_filter_is_given(
    org_with_conversations, async_session_maker
):
    org, seed = org_with_conversations
    await seed()

    assert sorted(await _ids(async_session_maker, org.id)) == ['c1', 'c2', 'c3']
    assert await _ids(async_session_maker, org.id, execution_status=['running']) == [
        'c3'
    ]
