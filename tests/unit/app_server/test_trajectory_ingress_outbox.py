import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.event_callback import trajectory_ingress_outbox as outbox
from tests import postgres_testdb

pytestmark = pytest.mark.usefixtures('app_db_session')


async def test_four_drainers_preserve_reference_order_with_a_parked_predecessor(
    async_session_maker,
):
    conversation = uuid4()
    references = [uuid4() for _ in range(5)]
    blocked = references[0]
    for reference in references:
        for phase in ('requested', 'dispatched', 'accepted', 'completed'):
            assert await outbox.enqueue_ingress(
                'owner', conversation, reference, phase, {}
            )

    attempts = []

    async def publish(entry):
        attempts.append((entry.reference, entry.phase))
        await asyncio.sleep(0.01)
        if entry.reference == blocked:
            raise HTTPException(409, 'wrong immutable receipt')

    now = datetime.now(UTC) + timedelta(seconds=2)

    async def drain():
        while await outbox.publish_next_ingress(publish, now=now):
            pass

    await asyncio.gather(drain(), drain(), drain(), drain())
    for reference in references[1:]:
        assert [phase for ref, phase in attempts if ref == reference] == [
            'requested',
            'dispatched',
            'accepted',
            'completed',
        ]
    assert [phase for ref, phase in attempts if ref == blocked] == ['requested']
    assert not await outbox.publish_next_ingress(publish, now=now + timedelta(days=1))

    async with async_session_maker() as session:
        parked = await session.scalar(
            select(outbox.StoredTrajectoryIngress).where(
                outbox.StoredTrajectoryIngress.parked
            )
        )
        assert parked is not None
        assert not parked.published and parked.failures == 1
    assert await outbox.retry_parked_ingress(parked.sequence)
    assert not await outbox.retry_parked_ingress(parked.sequence)

    recovered = []

    async def recovered_publisher(entry):
        recovered.append((entry.reference, entry.phase))

    while await outbox.publish_next_ingress(recovered_publisher, now=now):
        pass
    assert recovered == [
        (blocked, phase)
        for phase in ('requested', 'dispatched', 'accepted', 'completed')
    ]


@pytest.mark.parametrize('error_code', [503, 429, None])
async def test_retry_budget_and_unexpected_failure_do_not_block_other_refs(
    error_code, async_session_maker, caplog
):
    conversation, broken, healthy = (uuid4() for _ in range(3))
    assert await outbox.enqueue_ingress(
        'owner', conversation, broken, 'requested', {'proof': 'preserve'}
    )
    assert await outbox.enqueue_ingress('owner', conversation, healthy, 'requested', {})
    attempts = []

    async def publish(entry):
        attempts.append(entry.reference)
        if entry.reference == broken:
            if error_code is None:
                raise RuntimeError('private provider response')
            raise HTTPException(error_code, 'private provider response')

    now = datetime.now(UTC) + timedelta(seconds=2)
    assert await outbox.publish_next_ingress(publish, now=now)
    assert await outbox.publish_next_ingress(publish, now=now)
    assert not await outbox.publish_next_ingress(publish, now=now)
    assert attempts == [broken, healthy]
    for retry in range(1, outbox._MAX_FAILURES):
        assert await outbox.publish_next_ingress(
            publish, now=now + timedelta(minutes=retry)
        )
    assert not await outbox.publish_next_ingress(publish, now=now + timedelta(days=1))
    assert attempts.count(broken) == outbox._MAX_FAILURES
    assert await outbox.read_ingress('owner', conversation, broken, 'requested') == {
        'proof': 'preserve'
    }
    async with async_session_maker() as session:
        broken_row = await session.scalar(
            select(outbox.StoredTrajectoryIngress).where(
                outbox.StoredTrajectoryIngress.reference == broken
            )
        )
        assert broken_row is not None and broken_row.parked and not broken_row.published
    assert 'private provider response' not in caplog.text


async def test_compaction_replays_idempotently_and_removes_deleted_conversations(
    async_session_maker,
):
    conversation, reference = uuid4(), uuid4()
    phases = {'requested': {'input_sha256': 'hash'}, 'dispatched': {'claim': 'first'}}
    now = datetime.now(UTC) + timedelta(seconds=2)
    async with async_session_maker.begin() as session:
        session.add(StoredConversationMetadata(conversation_id=str(conversation)))
    for phase, evidence in phases.items():
        assert await outbox.enqueue_ingress(
            'owner', conversation, reference, phase, evidence
        )

    async def publish(_entry):
        pass

    for _ in phases:
        assert await outbox.publish_next_ingress(publish, now=now)
    await outbox.prune_published_ingress(now=now + timedelta(days=8))
    async with async_session_maker() as session:
        history = await session.scalar(select(outbox.StoredPublishedIngress))
        assert history is not None and history.receipts == phases
        assert (
            await session.scalar(
                select(func.count()).select_from(outbox.StoredTrajectoryIngress)
            )
            == 0
        )

    for phase, evidence in phases.items():
        assert (
            await outbox.read_ingress('owner', conversation, reference, phase)
            == evidence
        )
        assert await outbox.enqueue_ingress(
            'owner', conversation, reference, phase, evidence
        )
        assert not await outbox.enqueue_ingress(
            'owner', conversation, reference, phase, {'different': True}
        )
    assert not await outbox.publish_next_ingress(publish, now=now + timedelta(days=9))
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'accepted', {}
    )
    assert await outbox.publish_next_ingress(publish, now=now)
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'completed', {'proof': 'preserve'}
    )

    async with async_session_maker.begin() as session:
        await session.execute(update(StoredConversationMetadata).values(deleted_at=now))

    await outbox.prune_published_ingress(now=now)
    assert (
        await outbox.read_ingress('owner', conversation, reference, 'requested') is None
    )
    assert (
        await outbox.read_ingress('owner', conversation, reference, 'accepted') is None
    )
    assert await outbox.read_ingress('owner', conversation, reference, 'completed') == {
        'proof': 'preserve'
    }
    assert not await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', phases['requested']
    )


async def test_enqueue_waiting_on_compaction_cannot_admit_duplicate(
    async_session_maker,
):
    conversation, reference = uuid4(), uuid4()
    evidence = {'proof': 'preserve'}
    row = outbox.StoredTrajectoryIngress
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', evidence
    )

    async def publish(_entry):
        pass

    assert await outbox.publish_next_ingress(publish)
    async with asyncio.timeout(10):
        async with async_session_maker.begin() as session:
            session.add(
                outbox.StoredPublishedIngress(
                    owner='owner',
                    conversation_id=conversation,
                    reference=reference,
                    receipts={'requested': evidence},
                )
            )
            await session.flush()
            await session.execute(delete(row).where(row.reference == reference))
            contender = asyncio.create_task(
                outbox.enqueue_ingress(
                    'owner', conversation, reference, 'requested', {'proof': 'changed'}
                )
            )
            while True:
                async with async_session_maker() as monitor:
                    waiting = await monitor.scalar(
                        text("""
                        SELECT count(*) FROM pg_stat_activity
                        WHERE datname = current_database() AND wait_event_type = 'Lock'
                            AND query LIKE 'INSERT INTO trajectory_ingress_outbox (%'
                    """)
                    )
                if waiting:
                    break
                await asyncio.sleep(0.01)
        assert not await contender
    assert (
        await outbox.read_ingress('owner', conversation, reference, 'requested')
        == evidence
    )
    assert not await outbox.publish_next_ingress(publish)


async def test_downgrade_restores_compacted_receipts_and_refuses_unpublished_loss(
    async_session_maker,
    test_database,
):
    conversation, reference = uuid4(), uuid4()
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', {'proof': 'published'}
    )

    async def publish(_entry):
        pass

    assert await outbox.publish_next_ingress(publish)
    await outbox.prune_published_ingress(now=datetime.now(UTC) + timedelta(days=8))
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'accepted', {'proof': 'unpublished'}
    )
    await asyncio.to_thread(
        postgres_testdb.run_alembic,
        test_database.server,
        test_database.name,
        'downgrade',
        '233',
    )
    async with async_session_maker() as session:
        rows = (
            await session.execute(
                text(
                    'SELECT phase, evidence, published FROM trajectory_ingress_outbox ORDER BY phase'
                )
            )
        ).all()
        assert rows == [
            ('accepted', {'proof': 'unpublished'}, False),
            ('requested', {'proof': 'published'}, True),
        ]

    with pytest.raises(
        postgres_testdb.PostgresUnavailableError, match='unpublished receipts'
    ):
        await asyncio.to_thread(
            postgres_testdb.run_alembic,
            test_database.server,
            test_database.name,
            'downgrade',
            '231',
        )
    await asyncio.to_thread(
        postgres_testdb.run_alembic,
        test_database.server,
        test_database.name,
        'upgrade',
        'head',
    )
    assert await outbox.read_ingress('owner', conversation, reference, 'accepted') == {
        'proof': 'unpublished'
    }
    assert await outbox.publish_next_ingress(publish)
    await asyncio.to_thread(
        postgres_testdb.run_alembic,
        test_database.server,
        test_database.name,
        'downgrade',
        '231',
    )
    async with async_session_maker() as session:
        assert (
            await session.scalar(
                text("SELECT to_regclass('trajectory_ingress_outbox')")
            )
            is None
        )
