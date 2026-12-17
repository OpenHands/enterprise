"""Launching and resuming brokered GitLab sandboxes (OHE-4328).

A brokered launch is interactive only, names one exact private GitLab project
and an access mode (read by default), always starts a new sandbox, and mints a
lease only once the Runtime API has pinned the new sandbox's pod. An owner
resume re-checks the project and the owner's role and mints a fresh lease for
the new pod. No step reads a GitLab token into anything the sandbox receives.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

from openhands.app_server.integrations.service_types import ProviderType
from server.gitlab_relay.config import (
    LEASE_TTL_SECONDS,
    gitlab_relay_base_url,
    is_broker_enforced_for_org,
    is_gitlab_relay_enabled,
    relay_direct_listener_declared,
)
from server.gitlab_relay.org_gate import gitlab_relay_allowed_for_org
from server.gitlab_relay.runtime_identity import (
    PodIdentityUnavailable,
    lookup_pod_identity,
    runtime_declares_pod_identity,
)
from storage.gitlab_relay_lease import (
    LEASE_ACCESS_READ,
    LEASE_ACCESS_READ_WRITE,
    LEASE_ACCESS_VALUES,
    GitLabRelayLease,
)

_logger = logging.getLogger(__name__)

# GitLab access levels: Reporter can read a private project's code, Developer
# can push to it.
_REPORTER = 20
_DEVELOPER = 30
_REQUIRED_LEVEL = {LEASE_ACCESS_READ: _REPORTER, LEASE_ACCESS_READ_WRITE: _DEVELOPER}

_SEGMENT = r'[A-Za-z0-9_][A-Za-z0-9_.-]*'
_PROJECT_PATH = re.compile(rf'^{_SEGMENT}(?:/{_SEGMENT})+$')


class GitLabBrokerError(Exception):
    """A brokered launch or resume that must not proceed."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def valid_project_path(path: str) -> bool:
    """A ``group[/subgroup]/project`` path, without ``.git`` or dot segments."""
    return (
        bool(_PROJECT_PATH.match(path))
        and not path.endswith('.git')
        and '..' not in path
        and len(path) <= 1024
    )


@dataclass(frozen=True)
class BrokeredScope:
    """A confirmed project choice: what a lease will be scoped to."""

    user_id: UUID
    org_id: UUID
    git_provider_id: int | None
    gitlab_host: str
    project_id: int
    project_path: str
    access: str


def relay_project_url(base_url: str, project_id: int, project_path: str) -> str:
    """The relay URL git uses for the project. It carries no credential."""
    return f'{base_url}/p/{project_id}/{project_path}.git'


def gitlab_project_url(gitlab_host: str, project_path: str) -> str:
    """The plain GitLab URL the sandbox's remote keeps, credential-free."""
    return f'https://{gitlab_host}/{project_path}.git'


def _access_level(project: dict[str, Any]) -> int:
    permissions = project.get('permissions')
    if not isinstance(permissions, dict):
        return 0
    levels = []
    for key in ('project_access', 'group_access'):
        entry = permissions.get(key)
        if isinstance(entry, dict) and isinstance(entry.get('access_level'), int):
            levels.append(entry['access_level'])
    return max(levels, default=0)


def normalize_gitlab_host(protocol: str, host: str) -> str:
    if protocol != 'https' or not host:
        raise GitLabBrokerError(
            422, 'gitlab_relay_insecure_host', 'GitLab must be reached over HTTPS.'
        )
    parsed = urlsplit(f'https://{host}')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise GitLabBrokerError(
            422, 'gitlab_relay_invalid_host', 'The GitLab host is not usable.'
        )
    netloc = (parsed.hostname or '').lower()
    if parsed.port is not None:
        netloc = f'{netloc}:{parsed.port}'
    return netloc + parsed.path.rstrip('/')


async def confirm_scope(
    user_context: Any,
    *,
    user_id: UUID,
    org_id: UUID,
    git_provider_id: int | None,
    project_ref: str | int,
    access: str,
    expected_project_id: int | None = None,
    expected_project_path: str | None = None,
    expected_host: str | None = None,
) -> BrokeredScope:
    """Check, with the user's own GitLab authorization, that the project is
    private, exactly the one named, and that the user's role allows ``access``.

    ``project_ref`` is a ``path_with_namespace`` at launch and the numeric id
    on resume, when ``expected_*`` must still match (a renamed or moved
    project, or another GitLab host, stops the resume).
    """
    if access not in LEASE_ACCESS_VALUES:
        raise GitLabBrokerError(422, 'gitlab_relay_invalid_access', 'Invalid access.')
    provider_handler = await user_context.get_provider_handler(git_provider_id)
    if ProviderType.GITLAB not in provider_handler.provider_tokens:
        raise GitLabBrokerError(
            422, 'gitlab_relay_not_connected', 'Connect GitLab before choosing it.'
        )
    protocol, host = provider_handler.get_git_host(ProviderType.GITLAB)
    gitlab_host = normalize_gitlab_host(protocol, host)
    if expected_host is not None and gitlab_host != expected_host:
        raise GitLabBrokerError(
            409, 'gitlab_relay_host_changed', 'The GitLab connection changed.'
        )
    service = provider_handler.get_service(ProviderType.GITLAB)
    try:
        project, _ = await service._make_request(
            f'{service.BASE_URL}/projects/{quote(str(project_ref), safe="")}'
        )
    except Exception as exc:
        raise GitLabBrokerError(
            422,
            'gitlab_relay_project_unavailable',
            'The GitLab project is not available to you.',
        ) from exc
    if not isinstance(project, dict):
        raise GitLabBrokerError(
            422,
            'gitlab_relay_project_unavailable',
            'The GitLab project is not available.',
        )
    project_id = project.get('id')
    project_path = project.get('path_with_namespace')
    if not isinstance(project_id, int) or not isinstance(project_path, str):
        raise GitLabBrokerError(
            422,
            'gitlab_relay_project_unavailable',
            'The GitLab project is not available.',
        )
    if isinstance(project_ref, str) and project_path != project_ref:
        raise GitLabBrokerError(
            422, 'gitlab_relay_project_mismatch', 'Name the project exactly.'
        )
    if (expected_project_id is not None and project_id != expected_project_id) or (
        expected_project_path is not None and project_path != expected_project_path
    ):
        raise GitLabBrokerError(
            409, 'gitlab_relay_project_changed', 'The GitLab project was moved.'
        )
    if not valid_project_path(project_path):
        raise GitLabBrokerError(
            422, 'gitlab_relay_project_unsupported', 'The project path is unsupported.'
        )
    if project.get('visibility') != 'private':
        raise GitLabBrokerError(
            422,
            'gitlab_relay_project_not_private',
            'Only private projects are brokered.',
        )
    if _access_level(project) < _REQUIRED_LEVEL[access]:
        raise GitLabBrokerError(
            403,
            'gitlab_relay_role_insufficient',
            'Your GitLab role does not allow this access.',
        )
    return BrokeredScope(
        user_id=user_id,
        org_id=org_id,
        git_provider_id=provider_handler.auth_provider_ids.get(ProviderType.GITLAB),
        gitlab_host=gitlab_host,
        project_id=project_id,
        project_path=project_path,
        access=access,
    )


async def require_brokered_launch_available() -> str:
    """The relay base URL, once the deployment can run brokered sandboxes.

    Refused (503) unless the beta is on, the relay is configured, its listener
    is declared direct, and the Runtime API declares pod identity.
    """
    base_url = gitlab_relay_base_url()
    if (
        not is_gitlab_relay_enabled()
        or base_url is None
        or not relay_direct_listener_declared()
    ):
        raise GitLabBrokerError(
            503, 'gitlab_relay_unavailable', 'Brokered GitLab access is not available.'
        )
    if not await runtime_declares_pod_identity():
        raise GitLabBrokerError(
            503,
            'gitlab_relay_runtime_unsupported',
            'The sandbox runtime cannot verify sandbox identity.',
        )
    return base_url


async def authorize_gitlab_launch(
    user_context: Any,
    *,
    org_id: UUID | None,
    git_provider_id: int | None,
    project_ref: str | int,
    access: str,
) -> BrokeredScope:
    """Authorize an exact GitLab project before a new sandbox is provisioned.

    The caller supplies the authenticated organization context and checks relay
    availability and trigger-specific launch constraints first.
    """
    if org_id is None:
        raise GitLabBrokerError(
            403, 'gitlab_relay_no_org', 'Brokered GitLab needs an organization.'
        )
    # Before anything reads the user's GitLab authorization. Never falls back
    # to a direct start: the caller gets the refusal.
    if not await gitlab_relay_allowed_for_org(org_id):
        raise GitLabBrokerError(
            403,
            'gitlab_relay_org_not_enabled',
            'Brokered GitLab is not enabled for this organization.',
        )
    user_id = await user_context.get_user_id()
    if not user_id:
        raise GitLabBrokerError(401, 'gitlab_relay_no_user', 'Sign in first.')
    return await confirm_scope(
        user_context,
        user_id=UUID(str(user_id)),
        org_id=org_id,
        git_provider_id=git_provider_id,
        project_ref=project_ref,
        access=access,
    )


async def plan_brokered_launch(
    request: Any,
    user_context: Any,
    org_id: UUID | None,
    *,
    brokered_automation: Any = None,
) -> BrokeredScope:
    """Validate a start request's GitLab broker choice."""
    from openhands.app_server.app_conversation.app_conversation_models import (
        ConversationTrigger,
    )

    choice = request.gitlab_broker
    await require_brokered_launch_available()
    trigger = (
        ConversationTrigger.AUTOMATION
        if brokered_automation is not None
        else ConversationTrigger.GUI
    )
    if request.trigger != trigger:
        raise GitLabBrokerError(
            400, 'gitlab_relay_interactive_only', 'Brokered GitLab is interactive only.'
        )
    if brokered_automation is not None and (
        request.source_conversation_id is not None
        or request.plugins
        or request.secrets
        or request.client_tools
        or request.git_provider_id is None
    ):
        raise GitLabBrokerError(
            400,
            'gitlab_relay_automation_scope',
            'Unsupported brokered automation start.',
        )
    if (
        request.sandbox_id is not None
        or request.parent_conversation_id is not None
        or request.additional_repositories
    ):
        raise GitLabBrokerError(
            400,
            'gitlab_relay_new_sandbox_only',
            'Brokered GitLab starts a new sandbox for one repository.',
        )
    if request.selected_repository != choice.project or request.git_provider not in (
        None,
        ProviderType.GITLAB,
    ):
        raise GitLabBrokerError(
            400,
            'gitlab_relay_project_mismatch',
            'The selected repository must be the brokered GitLab project.',
        )
    if not valid_project_path(choice.project):
        raise GitLabBrokerError(
            422, 'gitlab_relay_project_unsupported', 'The project path is unsupported.'
        )
    project_ref = (
        brokered_automation.project_id
        if brokered_automation is not None
        else choice.project
    )
    scope = await authorize_gitlab_launch(
        user_context,
        org_id=org_id,
        git_provider_id=request.git_provider_id,
        project_ref=project_ref,
        access=choice.access,
    )
    if brokered_automation is not None and (
        scope.project_id != brokered_automation.project_id
        or scope.gitlab_host != brokered_automation.host
        or scope.project_path != choice.project
    ):
        raise GitLabBrokerError(
            409,
            'gitlab_relay_automation_scope_changed',
            'The saved GitLab project changed.',
        )
    return scope


def refuse_direct_gitlab_in_enforced_org(
    org_id: UUID | None, git_providers: list[ProviderType | None]
) -> None:
    """Refuse a direct launch that names GitLab where only brokered is allowed."""
    if is_broker_enforced_for_org(org_id) and ProviderType.GITLAB in git_providers:
        raise GitLabBrokerError(
            409,
            'gitlab_relay_broker_only',
            'This organization allows GitLab only through brokered access.',
        )


async def mint_lease_for_current_pod(
    scope: BrokeredScope,
    sandbox_id: str,
    conversation_id: UUID,
    *,
    automation_attempt: bool = False,
) -> tuple[str, GitLabRelayLease]:
    """Bind the sandbox's current pod, then mint its lease.

    The pod UID comes from the Runtime API's live answer; without one nothing
    is minted.
    """
    from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore, LeaseScope

    try:
        pod = await lookup_pod_identity(sandbox_id)
    except PodIdentityUnavailable as exc:
        raise GitLabBrokerError(
            503,
            'gitlab_relay_identity_unavailable',
            'The sandbox identity could not be verified.',
        ) from exc
    lease, row = await GitLabRelayLeaseStore.mint(
        LeaseScope(
            user_id=scope.user_id,
            org_id=scope.org_id,
            conversation_id=conversation_id,
            sandbox_id=sandbox_id,
            git_provider_id=scope.git_provider_id,
            gitlab_host=scope.gitlab_host,
            project_id=scope.project_id,
            project_path=scope.project_path,
            access=scope.access,
            provider=getattr(scope, 'provider', 'gitlab'),
            github_app_id=getattr(scope, 'github_app_id', None),
            github_installation_id=getattr(scope, 'github_installation_id', None),
            github_connection_version=getattr(scope, 'github_connection_version', None),
        ),
        pod_uid=pod.pod_uid,
        ttl=timedelta(seconds=LEASE_TTL_SECONDS),
        automation_attempt=automation_attempt,
    )
    _logger.info(
        'gitlab_relay:lease_minted',
        extra={
            'lease_id': str(row.id),
            'sandbox_id': sandbox_id,
            'project_id': scope.project_id,
            'access': scope.access,
        },
    )
    return lease, row


async def reconfirm_after_owner_resume(
    user_context: Any, sandbox_id: str, resumer_user_id: str | None
) -> tuple[BrokeredScope, UUID] | None:
    """Revoke a brokered sandbox's lease and, for its owner, re-check the
    project choice. Returns the confirmed scope and conversation to mint a new
    lease for, or None when the sandbox is direct or nothing may be minted.

    Revocation comes first and is unconditional: a resumed sandbox has a new
    pod, so its old lease must not survive whatever happens next.
    """
    from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

    if not is_gitlab_relay_enabled():
        return None
    record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
    if record is None or record.gitlab_access != 'brokered':
        return None
    await GitLabRelayLeaseStore.revoke_for_sandbox(sandbox_id)
    latest = await GitLabRelayLeaseStore.get_latest_for_sandbox(sandbox_id)
    if (
        latest is None
        or resumer_user_id is None
        or str(latest.user_id) != str(resumer_user_id)
        or record.created_by_user_id != str(resumer_user_id)
        or record.credential_org_id != latest.org_id
    ):
        _logger.info(
            'gitlab_relay:resume_without_lease', extra={'sandbox_id': sandbox_id}
        )
        return None
    from server.gitlab_relay.automation_attempt import is_automation_attempt
    from server.services.secret_lookup_service import is_active_org_member

    # An automation gets Git only through its original run. Resume can
    # never reissue a leased credential after that run is retired.
    if await is_automation_attempt(
        latest.user_id, latest.org_id, latest.conversation_id
    ):
        return None
    if not await is_active_org_member(str(latest.user_id), latest.org_id):
        return None
    # The sandbox stays brokered, so it gets no direct GitLab credential
    # either; it resumes without GitLab access.
    if not await gitlab_relay_allowed_for_org(latest.org_id):
        _logger.info(
            'gitlab_relay:resume_org_not_enabled', extra={'sandbox_id': sandbox_id}
        )
        return None
    await require_brokered_launch_available()
    scope = await confirm_scope(
        user_context,
        user_id=latest.user_id,
        org_id=latest.org_id,
        git_provider_id=latest.git_provider_id,
        project_ref=latest.project_id,
        access=latest.access,
        expected_project_id=latest.project_id,
        expected_project_path=latest.project_path,
        expected_host=latest.gitlab_host,
    )
    return scope, latest.conversation_id
