import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from storage.org import Org
from storage.org_store import OrgStore


async def _insert_orgs(session_maker: async_sessionmaker, rows) -> None:
    async with session_maker() as session:
        async with session.begin():
            for name, agent_settings in rows:
                session.add(
                    Org(
                        id=uuid.uuid4(),
                        name=name,
                        # Seed legacy rows before write validation.
                        settings={'agent_settings': agent_settings},
                    )
                )


async def _settings_by_name(session_maker: async_sessionmaker) -> dict:
    async with session_maker() as session:
        rows = (await session.execute(select(Org.name, Org.agent_settings))).all()
    return {name: settings for name, settings in rows}


@pytest.mark.asyncio
async def test_reconcile_non_overwrite_updates_only_unset_applicable_rows(
    async_session_maker: async_sessionmaker,
):
    await _insert_orgs(
        async_session_maker,
        [
            ('missing-condenser', {'agent_kind': 'openhands'}),
            ('json-null-condenser', {'condenser': None}),
            ('missing-max-tokens', {'condenser': {'enabled': True}}),
            ('json-null-max-tokens', {'condenser': {'max_tokens': None}}),
            ('existing-max-tokens', {'condenser': {'max_tokens': 123456}}),
            ('legacy-llm-kind', {'agent_kind': 'llm', 'condenser': {}}),
            ('acp-agent', {'agent_kind': 'acp'}),
            ('noop-condenser', {'condenser': {'condenser_kind': 'no_op'}}),
            ('malformed-condenser', {'condenser': ['bad']}),
        ],
    )

    async with async_session_maker() as session:
        async with session.begin():
            result = await OrgStore.reconcile_applicable_org_condenser_max_tokens(
                session,
                max_tokens=200000,
                overwrite_existing=False,
            )

    assert result.updated_count == 6
    assert result.skipped_agent_variant_count == 1
    assert result.skipped_condenser_variant_count == 1
    assert result.malformed_repaired_count == 2

    settings = await _settings_by_name(async_session_maker)
    assert settings['missing-condenser']['condenser']['max_tokens'] == 200000
    assert settings['json-null-condenser']['condenser']['max_tokens'] == 200000
    assert settings['missing-max-tokens']['condenser']['enabled'] is True
    assert settings['missing-max-tokens']['condenser']['max_tokens'] == 200000
    assert settings['json-null-max-tokens']['condenser']['max_tokens'] == 200000
    assert settings['existing-max-tokens']['condenser']['max_tokens'] == 123456
    assert settings['legacy-llm-kind']['condenser']['max_tokens'] == 200000
    assert 'condenser' not in settings['acp-agent']
    assert settings['noop-condenser']['condenser'] == {'condenser_kind': 'no_op'}
    assert settings['malformed-condenser']['condenser'] == {
        'condenser_kind': 'llm_summarizing',
        'max_tokens': 200000,
    }


@pytest.mark.asyncio
async def test_reconcile_overwrite_forces_applicable_existing_values(
    async_session_maker: async_sessionmaker,
):
    await _insert_orgs(
        async_session_maker,
        [
            ('existing-max-tokens', {'condenser': {'max_tokens': 123456}}),
            ('noop-condenser', {'condenser': {'condenser_kind': 'no_op'}}),
            ('acp-agent', {'agent_kind': 'acp'}),
        ],
    )

    async with async_session_maker() as session:
        async with session.begin():
            result = await OrgStore.reconcile_applicable_org_condenser_max_tokens(
                session,
                max_tokens=200000,
                overwrite_existing=True,
            )

    assert result.updated_count == 1
    assert result.skipped_agent_variant_count == 1
    assert result.skipped_condenser_variant_count == 1
    assert result.malformed_repaired_count == 0

    settings = await _settings_by_name(async_session_maker)
    assert settings['existing-max-tokens']['condenser']['max_tokens'] == 200000
    assert settings['noop-condenser']['condenser'] == {'condenser_kind': 'no_op'}
    assert 'condenser' not in settings['acp-agent']


@pytest.mark.asyncio
async def test_reconcile_bumps_updated_at_only_for_changed_rows(
    async_session_maker: async_sessionmaker,
):
    stale = datetime.now(UTC) - timedelta(days=30)
    async with async_session_maker() as session:
        async with session.begin():
            session.add_all(
                [
                    Org(
                        id=uuid.uuid4(),
                        name='changed',
                        agent_settings={'agent_kind': 'openhands'},
                        updated_at=stale,
                    ),
                    Org(
                        id=uuid.uuid4(),
                        name='untouched',
                        agent_settings={'agent_kind': 'acp'},
                        updated_at=stale,
                    ),
                ]
            )

    async with async_session_maker() as session:
        async with session.begin():
            await OrgStore.reconcile_applicable_org_condenser_max_tokens(
                session,
                max_tokens=200000,
                overwrite_existing=False,
            )

    async with async_session_maker() as session:
        rows = dict((await session.execute(select(Org.name, Org.updated_at))).all())

    assert rows['changed'] > stale
    assert rows['untouched'] == stale


async def _wait_for_lock_waiter(session_maker: async_sessionmaker, task) -> None:
    """Return once a backend of this test database waits on a row lock."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10.0
    while True:
        assert not task.done(), 'reconcile finished without waiting on the lock'
        async with session_maker() as session:
            waiting = (
                await session.execute(
                    text(
                        'SELECT count(*) FROM pg_stat_activity '
                        'WHERE datname = current_database() '
                        "AND wait_event_type = 'Lock'"
                    )
                )
            ).scalar()
        if waiting:
            return
        assert loop.time() < deadline, 'reconcile never waited on the row lock'
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_reconcile_waiting_on_a_concurrent_unlink_keeps_it(
    async_session_maker: async_sessionmaker,
):
    """Reconcile classifies orgs from a snapshot taken before it waits on a
    row lock. A competing unlink + provider-connection delete committed while
    it waits must survive: only the condenser subtree is written, onto the
    row as committed, so the old provider connection id does not come back.
    """
    org_id = uuid.uuid4()
    async with async_session_maker() as session:
        async with session.begin():
            session.add(
                Org(
                    id=org_id,
                    name='linked',
                    agent_settings={
                        'agent_kind': 'openhands',
                        'llm': {
                            'model': 'anthropic/claude-3-5-sonnet',
                            'provider_connection_id': 'c1',
                        },
                    },
                    provider_connections={
                        'connections': {
                            'c1': {'id': 'c1', 'display_name': 'S', 'api_key': 'k'}
                        }
                    },
                )
            )

    async def reconcile():
        async with async_session_maker() as session:
            async with session.begin():
                return await OrgStore.reconcile_applicable_org_condenser_max_tokens(
                    session,
                    max_tokens=200000,
                    overwrite_existing=False,
                )

    async with async_session_maker() as competing:
        org = await competing.get(Org, org_id, with_for_update=True)
        llm = dict(org.agent_settings['llm'])
        llm.pop('provider_connection_id')
        org.agent_settings = {**org.agent_settings, 'llm': llm}
        org.provider_connections = {'connections': {}}
        await competing.flush()

        task = asyncio.create_task(reconcile())
        try:
            await _wait_for_lock_waiter(async_session_maker, task)
        except BaseException:
            task.cancel()
            raise
        await competing.commit()
    result = await task

    assert result.updated_count == 1
    async with async_session_maker() as session:
        org = await session.get(Org, org_id)
        agent_settings = dict(org.agent_settings)
        provider_connections = org.provider_connections
    assert agent_settings['condenser']['max_tokens'] == 200000
    assert agent_settings['llm'] == {'model': 'anthropic/claude-3-5-sonnet'}
    assert provider_connections == {'connections': {}}
