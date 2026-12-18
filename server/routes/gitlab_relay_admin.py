"""Super Admin API for the brokered GitLab organization list (OHE-4328).

One organization per request; the instance switch stays with the generic
``/api/admin/feature-flags/ENABLE_GITLAB_RELAY`` toggle, like Factories.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from server.auth.authorization import Permission, require_permission
from server.gitlab_relay import org_targets
from server.gitlab_relay.org_gate import GITLAB_RELAY_FLAG_KEY
from server.services.audit_service import (
    CATEGORY_FEATURE_FLAG,
    FEATURE_FLAG_RULE_ADDED,
    FEATURE_FLAG_RULE_REMOVED,
    TARGET_FEATURE_FLAG,
    audit_snapshot,
    field_changes,
    record_audit_event,
)
from server.services.feature_flag_service import feature_flag_service
from storage.feature_flag import FeatureFlagRuleEffect

gitlab_relay_admin_router = APIRouter(prefix='/api/admin/gitlab-relay', tags=['Admin'])


class GitLabRelayTargetsModel(BaseModel):
    enabled: bool
    org_ids: list[str]


def _model(targets: org_targets.OrgTargets) -> GitLabRelayTargetsModel:
    return GitLabRelayTargetsModel(enabled=targets.enabled, org_ids=targets.org_ids)


async def _record(
    request: Request,
    user_id: str,
    org_id: UUID,
    before: org_targets.OrgTargets | None,
    *,
    include: bool,
) -> None:
    """Record that the include rule of ``org_id`` was added or removed.

    Adding an included organization or removing an absent one changes nothing
    and records nothing. ``before`` is ``None`` when the list could not be
    read: the edit is then recorded, since it may have changed the list.
    """
    if before is not None and (str(org_id) in before.org_ids) == include:
        return
    rule = {'effect': FeatureFlagRuleEffect.INCLUDE.value, 'org_id': str(org_id)}
    await record_audit_event(
        request,
        user_id=user_id,
        # The rule names one organization, so the event is stored under it.
        org_id=org_id,
        action=FEATURE_FLAG_RULE_ADDED if include else FEATURE_FLAG_RULE_REMOVED,
        category=CATEGORY_FEATURE_FLAG,
        target_type=TARGET_FEATURE_FLAG,
        target_id=GITLAB_RELAY_FLAG_KEY,
        target_name=GITLAB_RELAY_FLAG_KEY,
        changes=field_changes(
            TARGET_FEATURE_FLAG,
            None if include else rule,
            rule if include else None,
        ),
    )


@gitlab_relay_admin_router.get('/organizations', response_model=GitLabRelayTargetsModel)
async def list_gitlab_relay_organizations(
    _: str = Depends(require_permission(Permission.MANAGE_FEATURE_FLAGS)),
) -> GitLabRelayTargetsModel:
    return _model(await org_targets.get_org_targets())


@gitlab_relay_admin_router.put(
    '/organizations/{org_id}', response_model=GitLabRelayTargetsModel
)
async def include_gitlab_relay_organization(
    request: Request,
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.MANAGE_FEATURE_FLAGS)),
) -> GitLabRelayTargetsModel:
    before = await audit_snapshot(org_targets.get_org_targets())
    targets = await org_targets.include_org(org_id)
    feature_flag_service.invalidate(GITLAB_RELAY_FLAG_KEY)
    await _record(request, user_id, org_id, before, include=True)
    return _model(targets)


@gitlab_relay_admin_router.delete(
    '/organizations/{org_id}', response_model=GitLabRelayTargetsModel
)
async def exclude_gitlab_relay_organization(
    request: Request,
    org_id: UUID,
    user_id: str = Depends(require_permission(Permission.MANAGE_FEATURE_FLAGS)),
) -> GitLabRelayTargetsModel:
    before = await audit_snapshot(org_targets.get_org_targets())
    targets = await org_targets.exclude_org(org_id)
    feature_flag_service.invalidate(GITLAB_RELAY_FLAG_KEY)
    await _record(request, user_id, org_id, before, include=False)
    return _model(targets)
