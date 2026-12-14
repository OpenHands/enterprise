"""Super Admin edits of the brokered GitLab organization list (OHE-4328).

Each edit adds or removes the include rule of one organization on the
``ENABLE_GITLAB_RELAY`` flag and never touches the flag's ``enabled`` switch,
which only the instance toggle writes. So edits of different organizations
never undo one another, and an organization edit never turns a switched-off
instance back on. Edits lock the flag row (``SELECT ... FOR UPDATE``) and are
idempotent: adding an included organization or removing an absent one
changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from server.gitlab_relay.org_gate import GITLAB_RELAY_FLAG_KEY
from storage.database import a_session_maker
from storage.feature_flag import FeatureFlag, FeatureFlagRule, FeatureFlagRuleEffect

_DESCRIPTION = 'Enable GitLab HTTPS Relay (beta) for chosen organizations'
_INCLUDE = FeatureFlagRuleEffect.INCLUDE.value


@dataclass(frozen=True)
class OrgTargets:
    enabled: bool
    org_ids: list[str]


def _org_only_include():
    """Rules the brokered GitLab gate honors: include, organization only."""
    return (
        FeatureFlagRule.effect == _INCLUDE,
        FeatureFlagRule.org_id.is_not(None),
        FeatureFlagRule.user_id.is_(None),
        FeatureFlagRule.email_pattern.is_(None),
        FeatureFlagRule.percentage.is_(None),
    )


async def _targets(session: AsyncSession, flag: FeatureFlag | None) -> OrgTargets:
    if flag is None:
        return OrgTargets(enabled=False, org_ids=[])
    result = await session.execute(
        select(FeatureFlagRule.org_id)
        .where(FeatureFlagRule.flag_id == flag.id, *_org_only_include())
        .distinct()
        .order_by(FeatureFlagRule.org_id)
    )
    org_ids = [value for value in result.scalars() if value is not None]
    return OrgTargets(enabled=bool(flag.enabled), org_ids=org_ids)


async def get_org_targets() -> OrgTargets:
    async with a_session_maker() as session:
        result = await session.execute(
            select(FeatureFlag).where(FeatureFlag.key == GITLAB_RELAY_FLAG_KEY)
        )
        return await _targets(session, result.scalars().first())


async def _locked_flag(session: AsyncSession, *, create: bool) -> FeatureFlag | None:
    stmt = (
        select(FeatureFlag)
        .where(FeatureFlag.key == GITLAB_RELAY_FLAG_KEY)
        .with_for_update()
    )
    flag = (await session.execute(stmt)).scalars().first()
    if flag is None and create:
        # Created switched off: listing organizations enables nobody until
        # the instance toggle is turned on.
        session.add(
            FeatureFlag(
                key=GITLAB_RELAY_FLAG_KEY, description=_DESCRIPTION, enabled=False
            )
        )
        await session.flush()
        flag = (await session.execute(stmt)).scalars().first()
    return flag


async def _edit(org_id: UUID, *, include: bool) -> OrgTargets:
    org = str(org_id)
    # A concurrent first edit may create the flag row first (unique key):
    # then this one starts again and finds it.
    for attempt in range(2):
        try:
            async with a_session_maker() as session:
                flag = await _locked_flag(session, create=include)
                if flag is not None:
                    result = await session.execute(
                        select(FeatureFlagRule.id).where(
                            FeatureFlagRule.flag_id == flag.id,
                            FeatureFlagRule.org_id == org,
                            *_org_only_include(),
                        )
                    )
                    existing = result.scalars().all()
                    if include and not existing:
                        session.add(
                            FeatureFlagRule(
                                flag_id=flag.id, effect=_INCLUDE, org_id=org
                            )
                        )
                    elif not include and existing:
                        await session.execute(
                            delete(FeatureFlagRule).where(
                                FeatureFlagRule.id.in_(existing)
                            )
                        )
                    await session.flush()
                targets = await _targets(session, flag)
                await session.commit()
                return targets
        except IntegrityError:
            if attempt:
                raise
    raise AssertionError('unreachable')


async def include_org(org_id: UUID) -> OrgTargets:
    """Enable brokered GitLab for ``org_id`` (once the instance switch is on)."""
    return await _edit(org_id, include=True)


async def exclude_org(org_id: UUID) -> OrgTargets:
    """Stop brokered GitLab for ``org_id``: removes its include rules."""
    return await _edit(org_id, include=False)
