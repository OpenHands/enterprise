"""SlackConversationStore against PostgreSQL: one conversation per Slack thread.

A thread is ``(channel_id, parent_id)``. Starts claim it with a pending row
that only its owner can promote or release. Rows of threads that already had
several rows when revision 232 ran have no status and are never changed.

The holder keeps a heartbeat and must win ``begin_create`` before its start may
ask for the conversation; a pending row never allowed to create is released
once its holder is gone, which also fences that holder.
"""

import asyncio
from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from storage.slack_conversation import (
    SLACK_CONVERSATION_ACTIVE,
    SLACK_CONVERSATION_PENDING,
    SlackConversation,
)
from storage.slack_conversation_store import SlackConversationStore, SlackThreadState

CHANNEL = 'C0SYNTH01'
PARENT = '1700000000.000100'
OWNER = 'kc-owner'


@pytest.fixture
def store(async_session_maker: async_sessionmaker) -> Iterator[SlackConversationStore]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            'storage.slack_conversation_store.a_session_maker', async_session_maker
        )
        yield SlackConversationStore()


async def _claim(store: SlackConversationStore, conversation_id: str | None = None):
    return await store.claim_thread(
        channel_id=CHANNEL,
        parent_id=PARENT,
        conversation_id=conversation_id or uuid4().hex,
        keycloak_user_id=OWNER,
        org_id=None,
    )


async def _rows(async_session_maker) -> list[SlackConversation]:
    async with async_session_maker() as session:
        result = await session.execute(
            select(SlackConversation)
            .where(
                SlackConversation.channel_id == CHANNEL,
                SlackConversation.parent_id == PARENT,
            )
            .order_by(SlackConversation.id)
        )
        return list(result.scalars().all())


async def _insert_unclaimed_row(async_session_maker, conversation_id: str) -> None:
    """A row as revision 232 leaves a thread that already had several: no status."""
    async with async_session_maker() as session:
        await session.execute(
            text(
                'INSERT INTO slack_conversation (conversation_id, channel_id, '
                'keycloak_user_id, parent_id, v1_enabled, status) '
                'VALUES (:conversation_id, :channel_id, :owner, :parent_id, '
                'true, NULL)'
            ),
            {
                'conversation_id': conversation_id,
                'channel_id': CHANNEL,
                'owner': OWNER,
                'parent_id': PARENT,
            },
        )
        await session.commit()


async def _insert_like_older_code(async_session_maker, conversation_id: str) -> None:
    """A row as code older than revision 232 writes it: no status given."""
    async with async_session_maker() as session:
        await session.execute(
            text(
                'INSERT INTO slack_conversation (conversation_id, channel_id, '
                'keycloak_user_id, parent_id, v1_enabled) '
                'VALUES (:conversation_id, :channel_id, :owner, :parent_id, true)'
            ),
            {
                'conversation_id': conversation_id,
                'channel_id': CHANNEL,
                'owner': OWNER,
                'parent_id': PARENT,
            },
        )
        await session.commit()


async def test_unknown_thread_has_no_conversation(store):
    assert (await store.lookup_thread(CHANNEL, PARENT)).state is SlackThreadState.NONE


async def test_claim_then_promote_maps_the_thread(store, async_session_maker):
    claim = await _claim(store, 'conv-a')
    assert claim.state is SlackThreadState.CLAIMED
    assert claim.conversation is not None

    starting = await store.lookup_thread(CHANNEL, PARENT)
    assert starting.state is SlackThreadState.STARTING

    assert await store.promote_claim(claim.conversation.id, 'conv-a') is True

    mapped = await store.lookup_thread(CHANNEL, PARENT)
    assert mapped.state is SlackThreadState.MAPPED
    assert mapped.conversation is not None
    assert mapped.conversation.conversation_id == 'conv-a'
    assert mapped.conversation.keycloak_user_id == OWNER
    (row,) = await _rows(async_session_maker)
    assert row.status == SLACK_CONVERSATION_ACTIVE


async def test_second_claim_sees_the_first(store, async_session_maker):
    first = await _claim(store, 'conv-a')
    assert first.state is SlackThreadState.CLAIMED

    second = await _claim(store, 'conv-b')

    assert second.state is SlackThreadState.STARTING
    assert second.conversation is not None
    assert second.conversation.conversation_id == 'conv-a'
    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-a']


async def test_concurrent_claims_from_separate_sessions_have_one_winner(
    store, async_session_maker
):
    results = await asyncio.gather(*(_claim(store, f'conv-{i}') for i in range(8)))

    winners = [r for r in results if r.state is SlackThreadState.CLAIMED]
    assert len(winners) == 1
    assert all(
        r.state is SlackThreadState.STARTING for r in results if r not in winners
    )
    rows = await _rows(async_session_maker)
    assert len(rows) == 1
    assert winners[0].conversation is not None
    assert rows[0].conversation_id == winners[0].conversation.conversation_id


async def test_release_frees_the_thread_for_a_later_claim(store, async_session_maker):
    first = await _claim(store, 'conv-a')
    assert first.conversation is not None

    assert await store.release_claim(first.conversation.id, 'conv-a') is True
    assert (await store.lookup_thread(CHANNEL, PARENT)).state is SlackThreadState.NONE

    again = await _claim(store, 'conv-b')
    assert again.state is SlackThreadState.CLAIMED
    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-b']


async def test_promote_and_release_only_act_on_the_callers_pending_row(store):
    first = await _claim(store, 'conv-a')
    assert first.conversation is not None
    row_id = first.conversation.id

    assert await store.release_claim(row_id, 'conv-other') is False
    assert await store.promote_claim(row_id, 'conv-other') is False
    assert await store.record_start_task(row_id, 'conv-other', uuid4()) is False

    assert await store.promote_claim(row_id, 'conv-a') is True
    # An active row is no longer anyone's pending claim.
    assert await store.release_claim(row_id, 'conv-a') is False
    assert (await store.lookup_thread(CHANNEL, PARENT)).state is SlackThreadState.MAPPED


async def test_record_start_task_is_visible_on_the_starting_row(store):
    first = await _claim(store, 'conv-a')
    assert first.conversation is not None
    task_id = uuid4()

    assert await store.record_start_task(first.conversation.id, 'conv-a', task_id)

    lookup = await store.lookup_thread(CHANNEL, PARENT)
    assert lookup.state is SlackThreadState.STARTING
    assert lookup.conversation is not None
    assert lookup.conversation.start_task_id == task_id


async def test_single_unclaimed_row_still_maps_and_blocks_a_claim(
    store, async_session_maker
):
    await _insert_unclaimed_row(async_session_maker, 'conv-old')

    lookup = await store.lookup_thread(CHANNEL, PARENT)
    assert lookup.state is SlackThreadState.MAPPED
    assert lookup.conversation is not None
    assert lookup.conversation.conversation_id == 'conv-old'

    claim = await _claim(store, 'conv-new')

    assert claim.state is SlackThreadState.MAPPED
    rows = await _rows(async_session_maker)
    assert [(r.conversation_id, r.status) for r in rows] == [('conv-old', None)]


async def test_already_duplicated_thread_fails_closed_and_is_left_as_is(
    store, async_session_maker
):
    await _insert_unclaimed_row(async_session_maker, 'conv-old-1')
    await _insert_unclaimed_row(async_session_maker, 'conv-old-2')
    before = [
        (r.id, r.conversation_id, r.status) for r in await _rows(async_session_maker)
    ]

    assert (
        await store.lookup_thread(CHANNEL, PARENT)
    ).state is SlackThreadState.DUPLICATE
    assert (await _claim(store, 'conv-new')).state is SlackThreadState.DUPLICATE

    after = [
        (r.id, r.conversation_id, r.status) for r in await _rows(async_session_maker)
    ]
    assert after == before


async def test_row_from_older_code_is_active_and_blocks_a_claim(
    store, async_session_maker
):
    await _insert_like_older_code(async_session_maker, 'conv-old')

    (row,) = await _rows(async_session_maker)
    assert row.status == SLACK_CONVERSATION_ACTIVE
    assert (await _claim(store, 'conv-new')).state is SlackThreadState.MAPPED
    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-old']


async def test_older_code_cannot_add_a_row_beside_a_claim(store, async_session_maker):
    assert (await _claim(store, 'conv-new')).state is SlackThreadState.CLAIMED

    with pytest.raises(IntegrityError):
        await _insert_like_older_code(async_session_maker, 'conv-old')

    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-new']


async def test_database_rejects_a_second_row_with_a_status(async_session_maker):
    async with async_session_maker() as session:
        for conversation_id in ('conv-a', 'conv-b'):
            session.add(
                SlackConversation(
                    conversation_id=conversation_id,
                    channel_id=CHANNEL,
                    keycloak_user_id=OWNER,
                    parent_id=PARENT,
                    status=SLACK_CONVERSATION_PENDING,
                )
            )
        with pytest.raises(IntegrityError):
            await session.commit()


async def test_other_threads_and_channels_are_independent(store):
    assert (await _claim(store)).state is SlackThreadState.CLAIMED
    other_thread = await store.claim_thread(
        channel_id=CHANNEL,
        parent_id='1700000000.000200',
        conversation_id=uuid4().hex,
        keycloak_user_id=OWNER,
        org_id=None,
    )
    other_channel = await store.claim_thread(
        channel_id='C0SYNTH02',
        parent_id=PARENT,
        conversation_id=uuid4().hex,
        keycloak_user_id=OWNER,
        org_id=None,
    )
    assert other_thread.state is SlackThreadState.CLAIMED
    assert other_channel.state is SlackThreadState.CLAIMED


async def test_index_is_partial_on_status(async_session_maker):
    async with async_session_maker() as session:
        definition = await session.scalar(
            text(
                'SELECT indexdef FROM pg_indexes WHERE indexname = '
                "'uq_slack_conversation_thread'"
            )
        )
    assert definition is not None
    assert 'UNIQUE' in definition
    assert 'status IS NOT NULL' in definition


async def _age_heartbeat(async_session_maker, row_id: int) -> None:
    """As if the row's holder had not shown it is alive for an hour."""
    async with async_session_maker() as session:
        await session.execute(
            text(
                'UPDATE slack_conversation SET heartbeat_at = now() - interval '
                "'1 hour' WHERE id = :row_id"
            ),
            {'row_id': row_id},
        )
        await session.commit()


async def _insert_pending_before_233(async_session_maker, conversation_id: str) -> int:
    """A pending row as revision 232 code writes it: no heartbeat."""
    async with async_session_maker() as session:
        row_id = await session.scalar(
            text(
                'INSERT INTO slack_conversation (conversation_id, channel_id, '
                'keycloak_user_id, parent_id, v1_enabled, status) '
                'VALUES (:conversation_id, :channel_id, :owner, :parent_id, '
                "true, 'pending') RETURNING id"
            ),
            {
                'conversation_id': conversation_id,
                'channel_id': CHANNEL,
                'owner': OWNER,
                'parent_id': PARENT,
            },
        )
        await session.commit()
    return row_id


async def test_claim_records_a_heartbeat_and_no_create(store, async_session_maker):
    claim = await _claim(store, 'conv-a')
    assert claim.conversation is not None

    (row,) = await _rows(async_session_maker)
    assert row.heartbeat_at is not None
    assert row.create_started_at is None
    lookup = await store.lookup_thread(CHANNEL, PARENT)
    assert (lookup.state, lookup.holder_stale) == (SlackThreadState.STARTING, False)

    await _age_heartbeat(async_session_maker, claim.conversation.id)
    assert (await store.lookup_thread(CHANNEL, PARENT)).holder_stale is True
    assert await store.heartbeat_claim(claim.conversation.id, 'conv-a') is True
    assert (await store.lookup_thread(CHANNEL, PARENT)).holder_stale is False


async def test_begin_create_is_a_one_time_compare_and_set(store, async_session_maker):
    claim = await _claim(store, 'conv-a')
    assert claim.conversation is not None
    row_id = claim.conversation.id

    assert await store.begin_create(row_id, 'conv-other') is False
    assert await store.begin_create(row_id, 'conv-a') is True
    assert await store.begin_create(row_id, 'conv-a') is False

    (row,) = await _rows(async_session_maker)
    assert row.create_started_at is not None
    assert row.status == SLACK_CONVERSATION_PENDING


async def test_live_claim_before_create_is_not_released(store):
    claim = await _claim(store, 'conv-a')
    assert claim.conversation is not None

    released = await store.release_abandoned_claim(
        claim.conversation.id, 'conv-a', start_stopped=False
    )

    assert released is False
    assert (
        await store.lookup_thread(CHANNEL, PARENT)
    ).state is SlackThreadState.STARTING


@pytest.mark.parametrize('start_stopped', [False, True], ids=['stale', 'stopped'])
async def test_abandoned_claim_before_create_is_released_and_its_holder_fenced(
    store, async_session_maker, start_stopped
):
    old = await _claim(store, 'conv-old')
    assert old.conversation is not None
    if not start_stopped:
        await _age_heartbeat(async_session_maker, old.conversation.id)

    assert await store.release_abandoned_claim(
        old.conversation.id, 'conv-old', start_stopped=start_stopped
    )
    new = await _claim(store, 'conv-new')
    assert new.state is SlackThreadState.CLAIMED

    # The paused old holder resumes: it can neither create nor touch the row.
    assert await store.begin_create(old.conversation.id, 'conv-old') is False
    assert await store.heartbeat_claim(old.conversation.id, 'conv-old') is False
    assert await store.promote_claim(old.conversation.id, 'conv-old') is False
    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-new']


async def test_release_and_begin_create_race_has_one_winner(store, async_session_maker):
    for attempt in range(5):
        claim = await _claim(store, f'conv-{attempt}')
        assert claim.conversation is not None
        await _age_heartbeat(async_session_maker, claim.conversation.id)

        created, released = await asyncio.gather(
            store.begin_create(claim.conversation.id, f'conv-{attempt}'),
            store.release_abandoned_claim(
                claim.conversation.id, f'conv-{attempt}', start_stopped=False
            ),
        )

        assert created != released
        rows = await _rows(async_session_maker)
        if created:
            assert [r.create_started_at is not None for r in rows] == [True]
            assert await store.release_claim(claim.conversation.id, f'conv-{attempt}')
        else:
            assert rows == []


@pytest.mark.parametrize('start_stopped', [False, True], ids=['stale', 'stopped'])
async def test_claim_allowed_to_create_is_never_released_automatically(
    store, async_session_maker, start_stopped
):
    claim = await _claim(store, 'conv-a')
    assert claim.conversation is not None
    assert await store.begin_create(claim.conversation.id, 'conv-a')
    await _age_heartbeat(async_session_maker, claim.conversation.id)

    assert (
        await store.release_abandoned_claim(
            claim.conversation.id, 'conv-a', start_stopped=start_stopped
        )
        is False
    )
    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-a']


async def test_pending_row_from_before_233_is_never_released_as_abandoned(
    store, async_session_maker
):
    row_id = await _insert_pending_before_233(async_session_maker, 'conv-old')

    lookup = await store.lookup_thread(CHANNEL, PARENT)
    assert (lookup.state, lookup.holder_stale) == (SlackThreadState.STARTING, False)
    assert (
        await store.release_abandoned_claim(row_id, 'conv-old', start_stopped=True)
        is False
    )
    assert [r.conversation_id for r in await _rows(async_session_maker)] == ['conv-old']


async def test_stalled_claims_are_listed_but_never_removed(store, async_session_maker):
    claim = await _claim(store, 'conv-a')
    assert claim.conversation is not None
    row_id = claim.conversation.id
    assert await store.begin_create(row_id, 'conv-a')

    # Its start is alive.
    assert await store.list_stalled_claims() == []

    await _age_heartbeat(async_session_maker, row_id)
    assert [r.id for r in await store.list_stalled_claims()] == [row_id]
    # Silence does not fence a holder past begin_create: it stays linked.
    assert (
        await store.release_abandoned_claim(row_id, 'conv-a', start_stopped=True)
        is False
    )
    lookup = await store.lookup_thread(CHANNEL, PARENT)
    assert (lookup.state, lookup.holder_stale) == (SlackThreadState.STARTING, True)


async def test_rows_from_before_233_are_listed_and_active_rows_are_not(
    store, async_session_maker
):
    legacy_id = await _insert_pending_before_233(async_session_maker, 'conv-old')
    active = await store.claim_thread(
        channel_id=CHANNEL,
        parent_id='1700000000.000200',
        conversation_id='conv-active',
        keycloak_user_id=OWNER,
        org_id=None,
    )
    assert active.conversation is not None
    assert await store.promote_claim(active.conversation.id, 'conv-active')
    await _age_heartbeat(async_session_maker, active.conversation.id)

    assert [r.id for r in await store.list_stalled_claims()] == [legacy_id]
