"""Which organizations may use brokered GitLab (OHE-4328).

A Super Admin turns the beta on per organization through the
``ENABLE_GITLAB_RELAY`` database flag: its ``enabled`` switch plus one INCLUDE
rule per organization that names that organization and nothing else.

This gate is deliberately stricter than ``FeatureFlagService``, whose generic
semantics it leaves unchanged:

* No flag row, or the switch off: no organization.
* Only an INCLUDE rule whose ``org_id`` is exactly the organization and whose
  other dimensions (user, email pattern, percentage) are all NULL grants. A
  blanket, user, email or percentage include grants nobody, so turning the
  switch on by itself enables nobody.
* An EXCLUDE rule naming only the organization, or naming nothing at all,
  denies, whatever the includes say.
* No env-var fallback and no cache: every check reads the flag and its rules
  in one SQL statement, so switching off or removing the last rule takes
  effect at the next check. A read error denies.

It never turns brokered GitLab on where the deployment settings in
``server.gitlab_relay.config`` have it off; callers check both.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable
from uuid import UUID

from sqlalchemy import select

from storage.database import a_session_maker
from storage.feature_flag import FeatureFlag, FeatureFlagRule, FeatureFlagRuleEffect

_logger = logging.getLogger(__name__)

GITLAB_RELAY_FLAG_KEY = 'ENABLE_GITLAB_RELAY'


@dataclass(frozen=True)
class RuleSnapshot:
    """The targeting columns of one ``FeatureFlagRule`` row."""

    effect: str
    org_id: str | None = None
    user_id: str | None = None
    email_pattern: str | None = None
    percentage: float | None = None


def _no_other_scope(rule: RuleSnapshot) -> bool:
    return (
        rule.user_id is None and rule.email_pattern is None and rule.percentage is None
    )


def _names_only(rule: RuleSnapshot, org_id: str) -> bool:
    return rule.org_id is not None and rule.org_id == org_id and _no_other_scope(rule)


def _names_nothing(rule: RuleSnapshot) -> bool:
    return rule.org_id is None and _no_other_scope(rule)


def org_allowed(
    *, enabled: bool, org_id: str | None, rules: Iterable[RuleSnapshot]
) -> bool:
    """The gate's decision for ``org_id`` (its canonical UUID string).

    Default deny; an unknown rule effect denies too.
    """
    if not enabled or not org_id:
        return False
    included = False
    for rule in rules:
        if rule.effect == FeatureFlagRuleEffect.EXCLUDE.value:
            if _names_nothing(rule) or _names_only(rule, org_id):
                return False
        elif rule.effect == FeatureFlagRuleEffect.INCLUDE.value:
            if _names_only(rule, org_id):
                included = True
        else:
            return False
    return included


async def _load_flag_snapshot() -> tuple[bool, list[RuleSnapshot]] | None:
    """The flag's switch and rules, read together in one statement.

    None when the flag has no row.
    """
    async with a_session_maker() as session:
        result = await session.execute(
            select(
                FeatureFlag.enabled,
                FeatureFlagRule.effect,
                FeatureFlagRule.org_id,
                FeatureFlagRule.user_id,
                FeatureFlagRule.email_pattern,
                FeatureFlagRule.percentage,
            )
            .select_from(FeatureFlag)
            .outerjoin(FeatureFlagRule, FeatureFlagRule.flag_id == FeatureFlag.id)
            .where(FeatureFlag.key == GITLAB_RELAY_FLAG_KEY)
        )
        rows = result.all()
    if not rows:
        return None
    rules = [
        RuleSnapshot(
            effect=row.effect,
            org_id=row.org_id,
            user_id=row.user_id,
            email_pattern=row.email_pattern,
            percentage=row.percentage,
        )
        for row in rows
        if row.effect is not None
    ]
    return bool(rows[0].enabled), rules


async def gitlab_relay_allowed_for_org(org_id: UUID | None) -> bool:
    """Whether a Super Admin has enabled brokered GitLab for ``org_id``.

    Read uncached on every call. False for no org, no flag row, and any read
    error.
    """
    if org_id is None:
        return False
    try:
        snapshot = await _load_flag_snapshot()
    except Exception:
        _logger.warning('gitlab_relay:org_gate_lookup_failed', exc_info=True)
        return False
    if snapshot is None:
        return False
    enabled, rules = snapshot
    return org_allowed(enabled=enabled, org_id=str(org_id), rules=rules)
