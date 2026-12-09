"""Super Admin API for the brokered GitLab organization list (OHE-4328).

One organization per request; the instance switch stays with the generic
``/api/admin/feature-flags/ENABLE_GITLAB_RELAY`` toggle, like Factories.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from server.auth.authorization import Permission, require_permission
from server.gitlab_relay import org_targets
from server.gitlab_relay.org_gate import GITLAB_RELAY_FLAG_KEY
from server.services.feature_flag_service import feature_flag_service

gitlab_relay_admin_router = APIRouter(prefix='/api/admin/gitlab-relay', tags=['Admin'])


class GitLabRelayTargetsModel(BaseModel):
    enabled: bool
    org_ids: list[str]


def _model(targets: org_targets.OrgTargets) -> GitLabRelayTargetsModel:
    return GitLabRelayTargetsModel(enabled=targets.enabled, org_ids=targets.org_ids)


@gitlab_relay_admin_router.get('/organizations', response_model=GitLabRelayTargetsModel)
async def list_gitlab_relay_organizations(
    _: str = Depends(require_permission(Permission.MANAGE_FEATURE_FLAGS)),
) -> GitLabRelayTargetsModel:
    return _model(await org_targets.get_org_targets())


@gitlab_relay_admin_router.put(
    '/organizations/{org_id}', response_model=GitLabRelayTargetsModel
)
async def include_gitlab_relay_organization(
    org_id: UUID,
    _: str = Depends(require_permission(Permission.MANAGE_FEATURE_FLAGS)),
) -> GitLabRelayTargetsModel:
    targets = await org_targets.include_org(org_id)
    feature_flag_service.invalidate(GITLAB_RELAY_FLAG_KEY)
    return _model(targets)


@gitlab_relay_admin_router.delete(
    '/organizations/{org_id}', response_model=GitLabRelayTargetsModel
)
async def exclude_gitlab_relay_organization(
    org_id: UUID,
    _: str = Depends(require_permission(Permission.MANAGE_FEATURE_FLAGS)),
) -> GitLabRelayTargetsModel:
    targets = await org_targets.exclude_org(org_id)
    feature_flag_service.invalidate(GITLAB_RELAY_FLAG_KEY)
    return _model(targets)
