"""The instance ID: created once, shared by every replica, never changed.

And the audit log retention, whose saves each replace the value before them.

And the resolver label, which is the default until one is saved, and which a
seed sets only while none is saved.
"""

import asyncio
from unittest.mock import patch

import pytest

from storage.instance_settings import InstanceSettings
from storage.instance_settings_store import InstanceSettingsStore


@pytest.fixture
def store_db(async_session_maker):
    with patch('storage.instance_settings_store.a_session_maker', async_session_maker):
        yield async_session_maker


async def test_creates_the_row_and_the_id_when_neither_exists(store_db):
    instance_id = await InstanceSettingsStore.get_or_create_instance_id()

    async with store_db() as session:
        settings = await session.get(InstanceSettings, 1)
    assert settings is not None
    assert settings.instance_id == instance_id


async def test_returns_the_same_id_every_time(store_db):
    first = await InstanceSettingsStore.get_or_create_instance_id()
    second = await InstanceSettingsStore.get_or_create_instance_id()

    assert first == second


async def test_adds_the_id_to_an_existing_row_without_touching_it(store_db):
    async with store_db() as session:
        session.add(InstanceSettings(id=1, company_name='Example Co'))
        await session.commit()

    instance_id = await InstanceSettingsStore.get_or_create_instance_id()

    async with store_db() as session:
        settings = await session.get(InstanceSettings, 1)
    assert settings is not None
    assert settings.instance_id == instance_id
    assert settings.company_name == 'Example Co'


async def test_racing_replicas_all_get_the_first_id(store_db):
    ids = await asyncio.gather(
        *(InstanceSettingsStore.get_or_create_instance_id() for _ in range(8))
    )

    assert len(set(ids)) == 1
    async with store_db() as session:
        settings = await session.get(InstanceSettings, 1)
    assert settings is not None
    assert settings.instance_id == ids[0]


async def test_racing_retention_saves_each_replace_the_value_saved_before_them(
    store_db,
):
    saved = [30, 60, 90, 120, 180, 240, 300, 330]

    replaced = await asyncio.gather(
        *(
            InstanceSettingsStore.replace_audit_log_retention_days(days)
            for days in saved
        )
    )

    # One chain from the default of 365: every value is replaced exactly once,
    # except the last one saved, which is the retention now.
    kept = await InstanceSettingsStore.get_audit_log_retention_days()
    assert sorted(replaced) == sorted({365, *saved} - {kept})


async def test_the_resolver_label_is_openhands_until_one_is_saved(store_db):
    label = await InstanceSettingsStore.get_resolver_label()

    assert label == 'openhands'


async def test_saving_a_resolver_label_returns_the_label_it_replaced(store_db):
    await InstanceSettingsStore.replace_resolver_label('oh-agent')

    replaced = await InstanceSettingsStore.replace_resolver_label('oh-reviewer')

    assert replaced == 'oh-agent'
    assert await InstanceSettingsStore.get_resolver_label() == 'oh-reviewer'


async def test_seeding_sets_the_resolver_label_when_none_is_saved(store_db):
    await InstanceSettingsStore.seed_resolver_label('oh-pinned')

    assert await InstanceSettingsStore.get_resolver_label() == 'oh-pinned'


async def test_seeding_leaves_a_saved_resolver_label_alone(store_db):
    await InstanceSettingsStore.replace_resolver_label('oh-agent')

    await InstanceSettingsStore.seed_resolver_label('oh-pinned')

    assert await InstanceSettingsStore.get_resolver_label() == 'oh-agent'
