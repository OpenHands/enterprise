"""Who may still receive a GitLab credential (OHE-4328).

Server-side, fail-closed decisions shared by every path that releases a
GitLab token or mints a grant for one: the credential-helper and
``LookupSecret`` exchange (``GET /api/v1/webhooks/secrets``), the
sandbox-scoped provider-secret lookup, and the conversation start.

With the beta off every answer is "allowed" and nothing is read. With it on,
a lookup failure denies.
"""

from __future__ import annotations

import logging
from uuid import UUID

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_store import SandboxGitLabAccess
from server.gitlab_relay.config import (
    is_broker_enforced_for_org,
    is_gitlab_relay_enabled,
)

_logger = logging.getLogger(__name__)

# The JWT claim that names the sandbox a GitLab grant was minted for. Grants
# minted before the beta, or with it off, carry none.
SANDBOX_CLAIM = 'sandbox_id'


async def gitlab_suppressed_for_sandbox(sandbox_id: str | None) -> bool:
    """Whether a sandbox must receive no GitLab credential at all.

    True for a brokered sandbox and for any sandbox of an org where only
    brokered GitLab access is allowed. False with the beta off. True when the
    sandbox row cannot be read.
    """
    if not is_gitlab_relay_enabled():
        return False
    if not sandbox_id:
        return True
    try:
        from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

        record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
    except Exception:
        _logger.warning('gitlab_relay:sandbox_mode_lookup_failed', exc_info=True)
        return True
    if record is None:
        return True
    if record.gitlab_access != SandboxGitLabAccess.DIRECT.value:
        return True
    return is_broker_enforced_for_org(record.credential_org_id)


class GitLabCredentialScopeError(Exception):
    """A user context that must withhold GitLab credentials cannot."""


async def scope_user_context_to_sandbox(user_context: object, sandbox_id: str) -> None:
    """Bind a user context's GitLab handling to ``sandbox_id``.

    For a sandbox that must receive no GitLab credential, the context then
    yields no GitLab token, handler, env var, named OAuth secret or
    authenticated URL. Raises ``GitLabCredentialScopeError`` when it would have
    to and cannot. No-op with the beta off.
    """
    if not is_gitlab_relay_enabled():
        return
    suppressed = await gitlab_suppressed_for_sandbox(sandbox_id)
    scope = getattr(user_context, 'scope_gitlab_credentials', None)
    if callable(scope):
        scope(sandbox_id, suppressed)
    elif suppressed:
        raise GitLabCredentialScopeError(
            'GitLab credentials cannot be withheld for this sandbox'
        )


async def _user_in_enforced_org(user_id: str) -> bool:
    from storage.org_member_store import OrgMemberStore

    memberships = await OrgMemberStore.get_user_orgs(UUID(user_id))
    return any(is_broker_enforced_for_org(m.org_id) for m in memberships)


async def gitlab_grant_allowed(
    user_id: str,
    *,
    sandbox_id: str | None,
    org_id: UUID | None = None,
) -> bool:
    """Whether a GitLab grant of ``user_id`` may be exchanged for a token.

    A grant naming a sandbox is honored only for a direct sandbox of that
    user outside any broker-only org. A grant naming none (minted before the
    beta, or by an older runtime) cannot be tied to a sandbox, so it is
    refused while its user has any brokered sandbox or belongs to a
    broker-only org: a legacy grant must not reach a brokered sandbox's
    project around the relay. ``org_id`` is the org an org-bound reference
    names.
    """
    if not is_gitlab_relay_enabled():
        return True
    try:
        from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

        if org_id is not None and is_broker_enforced_for_org(org_id):
            return False
        if sandbox_id is not None:
            record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
            return (
                record is not None
                and record.created_by_user_id == user_id
                and record.gitlab_access == SandboxGitLabAccess.DIRECT.value
                and not is_broker_enforced_for_org(record.credential_org_id)
            )
        if await GitLabRelayLeaseStore.user_has_brokered_sandbox(user_id):
            return False
        return not await _user_in_enforced_org(user_id)
    except Exception:
        _logger.warning('gitlab_relay:grant_policy_failed', exc_info=True)
        return False


async def is_gitlab_oauth_provider(oauth_provider_id: int) -> bool:
    """Whether a named OAuth secret's provider row is a GitLab provider.

    True when the row cannot be read (with the beta on), so the caller treats
    it as GitLab and applies the GitLab policy.
    """
    if not is_gitlab_relay_enabled():
        return False
    try:
        from storage.auth_provider_details import OAuthProviderDetails
        from storage.auth_provider_store import AuthProviderStore

        provider = await AuthProviderStore().get_by_id(oauth_provider_id)
    except Exception:
        _logger.warning('gitlab_relay:oauth_provider_lookup_failed', exc_info=True)
        return True
    if provider is None:
        return False
    details = provider.details
    return (
        isinstance(details, OAuthProviderDetails)
        and details.provider_type == ProviderType.GITLAB
    )
