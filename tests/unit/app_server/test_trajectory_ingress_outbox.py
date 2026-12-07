import asyncio
import logging
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from ddtrace.internal.settings._agent import config as datadog_agent_config
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update

from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    StoredConversationMetadata,
)
from openhands.app_server.event_callback import trajectory_ingress_outbox as outbox
from openhands.app_server.event_callback.trajectory_lifecycle import (
    StoredTrajectoryLifecycle,
    publish_next_lifecycle,
)
from tests import postgres_testdb

pytestmark = pytest.mark.usefixtures('app_db_session')


async def test_four_drainers_preserve_reference_order_with_a_parked_predecessor(
    async_session_maker,
    caplog,
    capsys,
):
    caplog.set_level(logging.INFO, logger=outbox.__name__)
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
        assert parked.parked_reason == 'HTTP 409' and not parked.retry_scheduled
    await outbox.print_ingress_gaps()
    assert capsys.readouterr().out == (
        f'sequence={parked.sequence} phase=requested attempts=1 reason=HTTP 409 '
        'retry_at=manual\n'
    )
    await outbox.print_ingress_gaps(after_sequence=parked.sequence)
    assert capsys.readouterr().out == ''
    assert await outbox.retry_parked_ingress(parked.sequence)
    assert not await outbox.retry_parked_ingress(parked.sequence)
    await outbox.maintain_ingress_outbox(now=now)

    recovered = []

    async def recovered_publisher(entry):
        recovered.append((entry.reference, entry.phase))

    while await outbox.publish_next_ingress(recovered_publisher, now=now):
        pass
    assert recovered == [
        (blocked, phase)
        for phase in ('requested', 'dispatched', 'accepted', 'completed')
    ]
    await outbox.maintain_ingress_outbox(now=now)
    assert [
        record.unresolved_gap_count
        for record in caplog.records
        if record.message == 'trajectory_ingress_gap_backlog'
    ] == [1, 0]
    assert [
        (record.message, record.sequence, record.phase)
        for record in caplog.records
        if record.message
        in {'trajectory_ingress_gap_parked', 'trajectory_ingress_gap_recovered'}
    ] == [
        ('trajectory_ingress_gap_parked', parked.sequence, 'requested'),
        ('trajectory_ingress_gap_recovered', parked.sequence, 'requested'),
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
    recovery_at = (
        now + timedelta(minutes=outbox._MAX_FAILURES - 1) + outbox._PARKED_RETRY_DELAY
    )
    assert not await outbox.publish_next_ingress(
        publish, now=recovery_at - timedelta(seconds=1)
    )
    assert attempts.count(broken) == outbox._MAX_FAILURES
    for _ in range(3):
        assert (
            sum(
                await asyncio.gather(
                    *(
                        outbox.publish_next_ingress(publish, now=recovery_at)
                        for _ in range(4)
                    )
                )
            )
            == 1
        )
        recovery_at += outbox._PARKED_RETRY_DELAY
        assert not await outbox.publish_next_ingress(
            publish, now=recovery_at - timedelta(seconds=1)
        )
    assert attempts.count(broken) == outbox._MAX_FAILURES + 3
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
        assert broken_row.retry_scheduled and broken_row.ready_at == recovery_at

    async def recovered(entry):
        assert entry.reference == broken

    assert await outbox.publish_next_ingress(recovered, now=recovery_at)
    assert not await outbox.publish_next_ingress(recovered, now=recovery_at)
    assert 'private provider response' not in caplog.text


async def test_stalled_maintenance_and_lifecycle_do_not_block_ingress_publisher(
    monkeypatch, async_session_maker
):
    maintenance_started = asyncio.Event()
    maintenance_stopped = asyncio.Event()
    lifecycle_started = asyncio.Event()
    conversation, reference = uuid4(), uuid4()
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', {}
    )
    deleted = uuid4()
    async with async_session_maker.begin() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id=str(deleted), deleted_at=datetime.now(UTC)
            )
        )
        session.add(StoredTrajectoryLifecycle(owner='owner', conversation_id=deleted))

    async def hold_maintenance():
        maintenance_started.set()
        try:
            await asyncio.Future()
        finally:
            maintenance_stopped.set()

    async def publish(entry):
        assert entry.reference == reference
        await maintenance_started.wait()
        await lifecycle_started.wait()

    async def hold_lifecycle(*_args):
        lifecycle_started.set()
        await asyncio.Future()

    monkeypatch.setattr(outbox, 'maintain_ingress_outbox', hold_maintenance)
    task = asyncio.create_task(outbox.publish_ingress_outbox(publish, hold_lifecycle))
    try:
        row = outbox.StoredTrajectoryIngress
        async with asyncio.timeout(5):
            while True:
                async with async_session_maker() as session:
                    published = await session.scalar(
                        select(row.published).where(row.reference == reference)
                    )
                if published:
                    break
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert maintenance_stopped.is_set()


@pytest.fixture
def dogstatsd_receiver(monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(('127.0.0.1', 0))
        receiver.setblocking(False)
        port = receiver.getsockname()[1]
        monkeypatch.setattr(
            datadog_agent_config, 'dogstatsd_url', f'udp://127.0.0.1:{port}'
        )
        outbox._gap_metrics.cache_clear()
        try:
            yield receiver
        finally:
            outbox._gap_metrics.cache_clear()


@pytest.mark.parametrize('error_code', [503, 409])
async def test_deleted_gaps_keep_evidence_and_have_separate_backlog(
    error_code, async_session_maker, monkeypatch, capsys, caplog, dogstatsd_receiver
):
    caplog.set_level(logging.INFO, logger=outbox.__name__)
    monkeypatch.setattr(outbox, '_MAX_FAILURES', 1)
    conversation, reference = uuid4(), uuid4()
    evidence = {'proof': 'preserve'}
    now = datetime.now(UTC) + timedelta(seconds=2)
    async with async_session_maker.begin() as session:
        session.add(StoredConversationMetadata(conversation_id=str(conversation)))
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', evidence
    )

    async def unavailable(_entry):
        raise HTTPException(error_code)

    async def assert_backlog(live, deleted, at=now):
        await outbox.maintain_ingress_outbox(now=at)
        records = [
            record
            for record in caplog.records
            if record.message == 'trajectory_ingress_gap_backlog'
        ]
        assert records[-1].unresolved_gap_count == live
        assert records[-1].deleted_gap_count == deleted
        packets = {}
        loop = asyncio.get_running_loop()
        async with asyncio.timeout(3):
            while len(packets) < 2:
                data, _ = await loop.sock_recvfrom(dogstatsd_receiver, 4096)
                for line in data.decode().splitlines():
                    if not line.startswith(
                        'openhands.trajectory_ingress.unresolved_gaps:'
                    ):
                        continue
                    metric, metric_type, tags, *_ = line.split('|')
                    assert metric_type == 'g'
                    state = next(
                        tag
                        for tag in tags.removeprefix('#').split(',')
                        if tag.startswith('conversation_state:')
                    )
                    packets[state] = int(metric.split(':')[1])
        assert packets == {
            'conversation_state:live': live,
            'conversation_state:deleted': deleted,
        }

    assert await outbox.publish_next_ingress(unavailable, now=now)
    await assert_backlog(live=1, deleted=0)
    async with async_session_maker.begin() as session:
        await session.execute(update(StoredConversationMetadata).values(deleted_at=now))
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'accepted', evidence
    )
    recovery_at = now + outbox._PARKED_RETRY_DELAY
    assert not await outbox.publish_next_ingress(unavailable, now=recovery_at)
    await assert_backlog(live=0, deleted=2)
    await outbox.print_ingress_gaps()
    assert capsys.readouterr().out == ''
    await outbox.print_ingress_gaps(deleted=True)
    deleted_gap, held_successor = capsys.readouterr().out.splitlines()
    assert f'phase=requested attempts=1 reason=HTTP {error_code}' in deleted_gap
    sequence = int(deleted_gap.split()[0].split('=')[1])
    successor = int(held_successor.split()[0].split('=')[1])
    assert f'conversation_id={conversation}' in held_successor
    assert 'phase=accepted attempts=0 reason=unknown' in held_successor
    assert not await outbox.retry_parked_ingress(successor)
    assert (
        await outbox.read_ingress('owner', conversation, reference, 'requested')
        == evidence
    )
    assert (
        await outbox.read_ingress('owner', conversation, reference, 'accepted')
        == evidence
    )
    async with async_session_maker() as session:
        gap = await session.get(outbox.StoredTrajectoryIngress, sequence)
        assert gap.parked and gap.retry_scheduled is (error_code == 503)

    recovered = []

    async def available(entry):
        recovered.append(entry.phase)

    for day in (1, 2, 30):
        later = recovery_at + timedelta(days=day)
        await assert_backlog(live=0, deleted=2, at=later)
        assert not await outbox.publish_next_ingress(available, now=later)
    marker = AsyncMock()
    assert await publish_next_lifecycle(marker, now=recovery_at)
    marker.assert_awaited_once_with('owner', conversation, now)
    if error_code == 409:
        assert not await outbox.publish_next_ingress(available, now=recovery_at)
        assert await outbox.retry_parked_ingress(sequence)
    assert await outbox.publish_next_ingress(available, now=recovery_at)
    assert await outbox.publish_next_ingress(available, now=recovery_at)
    assert recovered == ['requested', 'accepted']
    await assert_backlog(live=0, deleted=0)
    caplog.clear()
    await outbox.maintain_ingress_outbox(now=now + timedelta(days=1))
    assert not any(
        record.message == 'trajectory_ingress_gap_backlog' for record in caplog.records
    )
    for model in (outbox.StoredTrajectoryIngress, outbox.StoredPublishedIngress):
        async with async_session_maker() as session:
            assert await session.scalar(select(func.count()).select_from(model)) == 0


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
    await outbox.maintain_ingress_outbox(now=now + timedelta(days=8))
    await outbox.maintain_ingress_outbox(now=now + timedelta(days=365 * 5))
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

    await outbox.maintain_ingress_outbox(now=now)
    assert await publish_next_lifecycle(AsyncMock(), now=now)
    await outbox.maintain_ingress_outbox(now=now)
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


async def test_batch_retry_deleted_ingress_skips_conflicts_and_preserves_phase_order(
    async_session_maker, monkeypatch
):
    monkeypatch.setattr(outbox, '_GAP_LIST_PAGE_SIZE', 2)
    deleted, live = uuid4(), uuid4()
    blocked_reference, ordered_reference = uuid4(), uuid4()
    row = outbox.StoredTrajectoryIngress
    ready_at = datetime.now(UTC) - timedelta(days=400)
    rows = [
        (deleted, blocked_reference, 'requested', 'HTTP 409'),
        (deleted, blocked_reference, 'accepted', 'HTTP 503'),
        (deleted, uuid4(), 'requested', 'HTTP 404'),
        (deleted, uuid4(), 'requested', 'unknown'),
        (deleted, ordered_reference, 'requested', 'HTTP 503'),
        (deleted, ordered_reference, 'accepted', None),
        (deleted, uuid4(), 'requested', 'TimeoutError'),
        (deleted, uuid4(), 'requested', 'HTTP 429'),
        (live, uuid4(), 'requested', 'HTTP 503'),
    ]
    entries = [
        row(
            owner='owner',
            conversation_id=conversation,
            reference=reference,
            phase=phase,
            evidence={'phase': phase},
            parked=reason is not None,
            parked_reason=reason,
            failures=int(reason is not None),
            ready_at=ready_at,
        )
        for conversation, reference, phase, reason in rows
    ]
    async with async_session_maker.begin() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id=str(deleted), deleted_at=ready_at
            )
        )
        session.add_all(entries)
        await session.flush()
        sequences = [entry.sequence for entry in entries]

    first = await outbox.retry_deleted_ingress_gaps()
    assert first == [sequences[4], sequences[6]]
    second = await asyncio.gather(
        outbox.retry_deleted_ingress_gaps(first[-1]),
        outbox.retry_deleted_ingress_gaps(first[-1]),
    )
    assert sorted(second) == [[], [sequences[7]]]
    assert not await outbox.retry_deleted_ingress_gaps()
    await outbox.maintain_ingress_outbox()
    assert await publish_next_lifecycle(AsyncMock())

    observed = []

    async def publish(entry):
        observed.append((entry.sequence, entry.reference, entry.phase))

    while await outbox.publish_next_ingress(publish):
        pass
    assert {sequence for sequence, _, _ in observed} == {
        sequences[index] for index in (4, 5, 6, 7)
    }
    assert [
        phase for _, reference, phase in observed if reference == ordered_reference
    ] == [
        'requested',
        'accepted',
    ]
    await outbox.maintain_ingress_outbox()
    async with async_session_maker() as session:
        held = await session.scalars(select(row.sequence).order_by(row.sequence))
        assert list(held) == [sequences[index] for index in (0, 1, 2, 3, 8)]


async def test_concurrent_delete_waits_for_marker_before_automatic_delivery(
    async_session_maker,
):
    row = outbox.StoredTrajectoryIngress
    conversation, reference = uuid4(), uuid4()
    async with async_session_maker.begin() as session:
        session.add(StoredConversationMetadata(conversation_id=str(conversation)))
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', {'proof': 'preserve'}
    )
    publish = AsyncMock()

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with async_session_maker.begin() as deletion:
            await deletion.execute(
                update(StoredConversationMetadata)
                .where(StoredConversationMetadata.conversation_id == str(conversation))
                .values(deleted_at=func.now())
            )
            deleting_pid = await deletion.scalar(select(func.pg_backend_pid()))
            task = tasks.create_task(outbox.publish_next_ingress(publish))
            async with async_session_maker() as observer:
                while not await observer.scalar(
                    text(
                        'SELECT EXISTS (SELECT FROM pg_stat_activity '
                        'WHERE datname = current_database() '
                        'AND :deleting_pid = ANY(pg_blocking_pids(pid)))'
                    ),
                    {'deleting_pid': deleting_pid},
                ):
                    assert not task.done()
                    await asyncio.sleep(0.01)
            publish.assert_not_awaited()

    assert not await outbox.publish_next_ingress(publish)
    publish.assert_not_awaited()
    async with async_session_maker() as session:
        held = await session.scalar(select(row))
        assert held and not held.published and held.evidence == {'proof': 'preserve'}
    await outbox.maintain_ingress_outbox()
    marker = AsyncMock()
    assert await publish_next_lifecycle(marker)
    marker.assert_awaited_once()
    assert await outbox.publish_next_ingress(publish)
    publish.assert_awaited_once()


async def test_lifecycle_deletion_only_backfill_scopes_concurrent_retries(
    async_session_maker, monkeypatch
):
    due = datetime.now(UTC) + timedelta(seconds=2)
    enrolled, timeout, cooldown, conflict, unenrolled, live = (
        uuid4() for _ in range(6)
    )
    monkeypatch.setenv('OPENHANDS_TRAJECTORY_CLOUD_IDS', str(enrolled))
    marker = StoredTrajectoryLifecycle
    async with async_session_maker.begin() as session:
        session.add_all(
            StoredConversationMetadata(
                conversation_id=str(conversation),
                deleted_at=None if conversation == live else due,
            )
            for conversation in (
                enrolled,
                timeout,
                cooldown,
                conflict,
                unenrolled,
                live,
            )
        )
        session.add_all(
            [
                marker(owner='owner', conversation_id=conversation)
                for conversation in (timeout, cooldown, conflict, live)
            ]
        )
    await outbox.maintain_ingress_outbox(now=due)
    attempts = []
    release = asyncio.Event()
    all_started = asyncio.Event()

    async def publish(owner, conversation_id, deleted_at):
        assert deleted_at == due
        attempts.append((owner, conversation_id))
        if len(attempts) == 4:
            all_started.set()
        await release.wait()
        if conversation_id == timeout:
            raise TimeoutError
        if conversation_id == cooldown:
            raise HTTPException(503, headers={'Retry-After': '60'})
        if conversation_id == conflict:
            raise HTTPException(409)

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        workers = [
            tasks.create_task(publish_next_lifecycle(publish, now=due))
            for _ in range(4)
        ]
        await all_started.wait()
        assert not await publish_next_lifecycle(publish, now=due)
        release.set()
    assert all(worker.result() for worker in workers)
    assert set(attempts) == {
        ('root', enrolled),
        ('owner', timeout),
        ('owner', cooldown),
        ('owner', conflict),
    }
    async with async_session_maker() as session:
        entries = {
            entry.conversation_id: entry
            for entry in await session.scalars(select(marker))
        }
        assert entries[enrolled].published_at == due
        assert entries[timeout].reason == 'TimeoutError'
        assert entries[cooldown].ready_at == due + timedelta(seconds=60)
        assert entries[conflict].reason == 'HTTP 409' and entries[conflict].blocked
        assert entries[live].published_at is None
        assert unenrolled not in entries

    recover = AsyncMock()
    assert not await publish_next_lifecycle(recover, now=due + timedelta(seconds=1))
    assert await publish_next_lifecycle(recover, now=due + timedelta(seconds=2))
    recover.assert_awaited_once_with('owner', timeout, due)
    assert not await publish_next_lifecycle(recover, now=due + timedelta(seconds=59))
    assert await publish_next_lifecycle(recover, now=due + timedelta(seconds=60))
    assert recover.await_args.args == ('owner', cooldown, due)
    assert not await publish_next_lifecycle(recover, now=due + timedelta(days=1))
    assert await outbox.reconcile_deleted_lifecycle('owner', conflict)
    assert await publish_next_lifecycle(recover, now=due + timedelta(days=1))
    assert recover.await_args.args == ('owner', conflict, due)


@pytest.mark.parametrize('operation', ['retry', 'resume'])
async def test_ingress_batch_limit_with_nested_loops_and_locked_rows(
    async_session_maker, monkeypatch, operation
):
    row = outbox.StoredTrajectoryIngress
    batch_size = 100
    monkeypatch.setattr(outbox, '_CLEANUP_BATCH_SIZE', batch_size)
    conversation = uuid4()
    now = datetime.now(UTC)
    entries = [
        row(
            owner='owner',
            conversation_id=conversation,
            reference=uuid4(),
            phase='requested',
            evidence={},
            parked=True,
            parked_reason='HTTP 503',
            failures=25,
            ready_at=now + timedelta(seconds=index),
        )
        for index in range(250)
    ]
    async with async_session_maker.begin() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id=str(conversation),
                deleted_at=None if operation == 'resume' else now,
            )
        )
        session.add_all(entries)
        await session.flush()
        sequences = [entry.sequence for entry in entries]
    for _ in range(3):
        async with async_session_maker.begin() as session:
            await session.execute(update(row).values(failures=row.failures + 1))
    async with async_session_maker.begin() as session:
        await session.execute(text('ANALYZE trajectory_ingress_outbox'))

    async def run_batch(session, after_sequence=0):
        for planner in ('hashjoin', 'mergejoin', 'material', 'hashagg', 'sort'):
            await session.execute(text(f'SET LOCAL enable_{planner} = off'))
        if operation == 'retry':

            @asynccontextmanager
            async def begin():
                yield session

            with monkeypatch.context() as patch:
                patch.setattr(
                    outbox,
                    'ingress_sessions',
                    AsyncMock(return_value=SimpleNamespace(begin=begin)),
                )
                return await outbox.retry_deleted_ingress_gaps(after_sequence)

        await outbox._resume_exhausted_transient_gaps(session)
        changed = await session.scalars(select(row.sequence).where(row.retry_scheduled))
        changed = set(changed)
        return [sequence for sequence in sequences if sequence in changed]

    async with asyncio.timeout(10):
        async with async_session_maker() as session:
            assert await run_batch(session) == sequences[:batch_size]
        async with async_session_maker.begin() as locker:
            await locker.execute(
                select(row.sequence)
                .where(row.sequence == sequences[0])
                .with_for_update()
            )
            async with async_session_maker.begin() as first:
                assert await run_batch(first) == sequences[1:101]
                async with async_session_maker.begin() as second:
                    assert await run_batch(second) == sequences[101:201]

        async with async_session_maker.begin() as session:
            if operation == 'retry':
                assert await run_batch(session, sequences[200]) == sequences[201:]
                assert await run_batch(session) == sequences[:1]
                assert not await run_batch(session)
            else:
                assert await run_batch(session) == sequences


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


async def test_migration_adopts_a_preexisting_parked_gap(
    async_session_maker, test_database, capsys
):
    async def migrate(command, revision):
        await asyncio.to_thread(
            postgres_testdb.run_alembic,
            test_database.server,
            test_database.name,
            command,
            revision,
        )

    conversation, reference = uuid4(), uuid4()
    evidence = {'proof': 'preserve'}
    assert await outbox.enqueue_ingress(
        'owner', conversation, reference, 'requested', evidence
    )

    async def conflict(_entry):
        raise HTTPException(409)

    assert await outbox.publish_next_ingress(conflict)
    await migrate('downgrade', '235')
    async with async_session_maker() as session:
        sequence = await session.scalar(
            text('SELECT sequence FROM trajectory_ingress_outbox WHERE parked')
        )
    await migrate('upgrade', 'head')
    await outbox.print_ingress_gaps()
    assert capsys.readouterr().out == (
        f'sequence={sequence} phase=requested attempts=1 reason=unknown retry_at=manual\n'
    )
    assert await outbox.retry_parked_ingress(sequence)

    async def publish(entry):
        assert entry.evidence == evidence

    assert await outbox.publish_next_ingress(publish)
    assert not await outbox.publish_next_ingress(publish)


async def test_maintenance_resumes_only_known_live_exhausted_transient_gaps(
    async_session_maker, monkeypatch
):
    row = outbox.StoredTrajectoryIngress
    transient = {'HTTP 408', 'HTTP 425', 'HTTP 429', 'HTTP 503', 'TimeoutError'}
    terminal = {'HTTP 404', 'HTTP 409', 'unknown', None}
    now = datetime.now(UTC)
    deleted_conversation = uuid4()
    monkeypatch.setattr(outbox, '_CLEANUP_BATCH_SIZE', len(transient))
    async with async_session_maker.begin() as session:
        session.add(
            StoredConversationMetadata(
                conversation_id=str(deleted_conversation), deleted_at=now
            )
        )
        session.add_all(
            row(
                owner='owner',
                conversation_id=deleted_conversation,
                reference=uuid4(),
                phase='requested',
                evidence={'proof': 'deleted'},
                parked=True,
                parked_reason='HTTP 503',
                failures=25,
                ready_at=now,
            )
            for _ in transient
        )
        await session.flush()
        session.add_all(
            row(
                owner='owner',
                conversation_id=uuid4(),
                reference=uuid4(),
                phase='requested',
                evidence={'proof': reason},
                parked=True,
                parked_reason=reason,
                failures=25,
                ready_at=now,
            )
            for reason in transient | terminal
        )
    published = set()

    async def publish(entry):
        published.add(entry.evidence['proof'])

    assert not await outbox.publish_next_ingress(publish, now=now)
    await outbox.maintain_ingress_outbox(now=now)
    await outbox.maintain_ingress_outbox(now=now)
    while await outbox.publish_next_ingress(publish, now=now):
        pass
    assert published == transient
    await outbox.maintain_ingress_outbox(now=now + timedelta(hours=2))
    assert not await outbox.publish_next_ingress(publish, now=now + timedelta(hours=2))
    async with async_session_maker() as session:
        remaining = await session.scalars(
            select(row.parked_reason).where(
                row.parked, row.conversation_id != deleted_conversation
            )
        )
        assert set(remaining) == terminal


async def test_downgrade_restores_compacted_receipts_and_refuses_unpublished_loss(
    async_session_maker,
    test_database,
):
    async def migrate(command, revision):
        await asyncio.to_thread(
            postgres_testdb.run_alembic,
            test_database.server,
            test_database.name,
            command,
            revision,
        )

    conversation, reference = uuid4(), uuid4()
    ids = {'conversation': conversation, 'reference': reference}
    await migrate('downgrade', '235')
    async with async_session_maker.begin() as session:
        await session.execute(
            text("""
                INSERT INTO trajectory_ingress_published_receipts
                    (owner, conversation_id, reference, receipts)
                VALUES ('owner', :conversation, :reference,
                        '{"requested":{"proof":"published"}}')
            """),
            ids,
        )
        await session.execute(
            text("""
                INSERT INTO trajectory_ingress_outbox
                    (owner, conversation_id, reference, phase, evidence, published,
                     failures)
                VALUES ('owner', :conversation, :reference, 'accepted',
                        '{"proof":"unpublished"}', false, 0)
            """),
            ids,
        )
    select_receipts = text(
        'SELECT phase, evidence, published FROM trajectory_ingress_outbox ORDER BY phase'
    )
    expected = [
        ('accepted', {'proof': 'unpublished'}, False),
        ('requested', {'proof': 'published'}, True),
    ]
    await migrate('downgrade', '234')
    async with async_session_maker() as session:
        assert (await session.execute(select_receipts)).all() == expected

    with pytest.raises(
        postgres_testdb.PostgresUnavailableError, match='unpublished receipts'
    ):
        await migrate('downgrade', '231')
    async with async_session_maker.begin() as session:
        assert (await session.execute(select_receipts)).all() == expected
        await session.execute(
            text('UPDATE trajectory_ingress_outbox SET published=true')
        )

    await migrate('downgrade', '231')
    async with async_session_maker() as session:
        assert (await session.execute(select_receipts)).all() == [
            (phase, evidence, True) for phase, evidence, _ in expected
        ]
    await migrate('upgrade', 'head')
    assert await outbox.read_ingress('owner', conversation, reference, 'accepted') == {
        'proof': 'unpublished'
    }
    assert await outbox.read_ingress('owner', conversation, reference, 'requested') == {
        'proof': 'published'
    }
