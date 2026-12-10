"""Super Admin edits of the brokered GitLab organization list (OHE-4328).

Run against the real flag models on a SQLite file database. SQLite has no
row locks, so these check idempotence and that edits stay scoped to one
organization and leave the instance switch alone.
"""

import asyncio
import uuid

import pytest

pytest.importorskip('aiosqlite')

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    async_sessionmaker,
    create_async_engine,
)

from server.gitlab_relay import org_gate, org_targets  # noqa: E402
from server.gitlab_relay.org_gate import (  # noqa: E402
    GITLAB_RELAY_FLAG_KEY,
    gitlab_relay_allowed_for_org,
)
from storage.feature_flag import FeatureFlag, FeatureFlagRule  # noqa: E402

ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()


@pytest.fixture
async def sessions(tmp_path, monkeypatch):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "flags.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(
            FeatureFlag.metadata.create_all,
            tables=[FeatureFlag.__table__, FeatureFlagRule.__table__],
        )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(org_targets, 'a_session_maker', maker)
    monkeypatch.setattr(org_gate, 'a_session_maker', maker)
    yield maker
    await engine.dispose()


async def _set_enabled(sessions, enabled):
    async with sessions() as session:
        flag = (
            await session.execute(
                select(FeatureFlag).where(FeatureFlag.key == GITLAB_RELAY_FLAG_KEY)
            )
        ).scalar_one()
        flag.enabled = enabled
        await session.commit()


async def test_the_first_include_creates_the_flag_switched_off(sessions):
    targets = await org_targets.include_org(ORG_A)

    assert targets.enabled is False
    assert targets.org_ids == [str(ORG_A)]
    assert await gitlab_relay_allowed_for_org(ORG_A) is False


async def test_including_twice_keeps_one_rule(sessions):
    await org_targets.include_org(ORG_A)
    await org_targets.include_org(ORG_A)

    async with sessions() as session:
        rules = (await session.execute(select(FeatureFlagRule))).scalars().all()
    assert len(rules) == 1


async def test_edits_of_different_orgs_do_not_undo_one_another(sessions):
    await org_targets.include_org(ORG_A)

    await asyncio.gather(org_targets.include_org(ORG_B), org_targets.exclude_org(ORG_A))

    assert (await org_targets.get_org_targets()).org_ids == [str(ORG_B)]


async def test_an_org_edit_never_turns_the_instance_back_on(sessions):
    await org_targets.include_org(ORG_A)
    await _set_enabled(sessions, False)

    targets = await org_targets.include_org(ORG_B)

    assert targets.enabled is False
    assert await gitlab_relay_allowed_for_org(ORG_B) is False


async def test_removing_the_last_org_denies_it_at_once(sessions):
    await org_targets.include_org(ORG_A)
    await _set_enabled(sessions, True)
    assert await gitlab_relay_allowed_for_org(ORG_A) is True

    targets = await org_targets.exclude_org(ORG_A)

    assert targets.org_ids == []
    assert targets.enabled is True
    assert await gitlab_relay_allowed_for_org(ORG_A) is False


async def test_removing_an_absent_org_changes_nothing(sessions):
    targets = await org_targets.exclude_org(ORG_A)

    assert targets.org_ids == []
    async with sessions() as session:
        assert (await session.execute(select(FeatureFlag))).first() is None


async def test_other_rules_are_left_alone(sessions):
    await org_targets.include_org(ORG_A)
    async with sessions() as session:
        flag = (await session.execute(select(FeatureFlag))).scalar_one()
        session.add(
            FeatureFlagRule(flag_id=flag.id, effect='exclude', org_id=str(ORG_A))
        )
        await session.commit()

    await org_targets.exclude_org(ORG_A)

    async with sessions() as session:
        rules = (await session.execute(select(FeatureFlagRule))).scalars().all()
    assert [(rule.effect, rule.org_id) for rule in rules] == [('exclude', str(ORG_A))]
