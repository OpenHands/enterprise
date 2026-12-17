"""Who may still receive a GitLab credential (OHE-4328).

Server-side, fail-closed decisions shared by every path that releases a
GitLab token or mints a grant for one: the credential-helper and
``LookupSecret`` exchange (``GET /api/v1/webhooks/secrets``), the
sandbox-scoped provider-secret lookup, and the conversation start.

A sandbox's persisted GitLab access mode (``v1_remote_sandbox.gitlab_access``)
is honored on every credential path whatever ``GITLAB_RELAY_ENABLED`` says:
the deployment switch gates new brokered offers, relay traffic and new lease
issuance, never whether a sandbox created brokered may start receiving its
owner's GitLab credentials. A lookup failure denies, with the switch on or
off. With the switch off, a sandbox without a row counts as direct: brokered
rows are written only by the Runtime API backend and never change mode, and
the broker-only org list is not applied.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from enum import Enum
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

    True for a brokered sandbox, whatever the deployment switch says, and,
    with the switch on, for any sandbox of an org where only brokered GitLab
    access is allowed. True when the sandbox row cannot be read. A missing row
    (or no sandbox) is suppressed only with the switch on: with it off such a
    sandbox was never brokered.
    """
    relay_enabled = is_gitlab_relay_enabled()
    if not sandbox_id:
        return relay_enabled
    try:
        from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

        record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
    except Exception:
        _logger.warning('gitlab_relay:sandbox_mode_lookup_failed', exc_info=True)
        return True
    if record is None:
        return relay_enabled
    if record.gitlab_access != SandboxGitLabAccess.DIRECT.value:
        return True
    return is_broker_enforced_for_org(record.credential_org_id)


async def github_suppressed_for_sandbox(
    sandbox_id: str, *, require_record: bool = False
) -> bool:
    from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

    try:
        record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
    except Exception:
        _logger.warning('github_broker:sandbox_mode_lookup_failed', exc_info=True)
        return True
    if record is None:
        return require_record
    return record.gitlab_access == SandboxGitLabAccess.BROKERED_GITHUB.value


async def withheld_sandbox_secret_names(
    sandbox_id: str, names: Iterable[str], *, require_record: bool = False
) -> set[str]:
    from openhands.app_server.user.auth_user_context import (
        is_broker_withheld_secret_name,
    )

    candidates = set(names)
    if candidates and await github_suppressed_for_sandbox(
        sandbox_id, require_record=require_record
    ):
        # A saved custom secret can contain a GitHub credential under any name.
        return candidates
    gitlab = {name for name in candidates if is_broker_withheld_secret_name(name)}
    if gitlab and await gitlab_suppressed_for_sandbox(sandbox_id):
        return gitlab
    return set()


class GitLabCredentialScopeError(Exception):
    """A user context that must withhold GitLab credentials cannot."""


async def scope_user_context_to_sandbox(user_context: object, sandbox_id: str) -> None:
    """Bind a user context's GitLab handling to ``sandbox_id``.

    For a sandbox that must receive no GitLab credential, the context then
    yields no GitLab token, handler, env var, named OAuth secret or
    authenticated URL. Raises ``GitLabCredentialScopeError`` when it would have
    to and cannot. Applies with the deployment switch off too, so a sandbox
    created brokered never turns direct (the context is still bound to the
    sandbox, so its GitLab grants name it).
    """
    suppressed = await gitlab_suppressed_for_sandbox(sandbox_id)
    scope = getattr(user_context, 'scope_gitlab_credentials', None)
    if callable(scope):
        scope(sandbox_id, suppressed)
    elif suppressed:
        raise GitLabCredentialScopeError(
            'GitLab credentials cannot be withheld for this sandbox'
        )
    auth = getattr(user_context, 'user_auth', None)
    is_service_account = getattr(auth, 'is_service_account', None)
    service_account = callable(is_service_account) and is_service_account() is True
    if await github_suppressed_for_sandbox(sandbox_id, require_record=service_account):
        suppress = getattr(user_context, 'suppress_github_broker_credentials', None)
        if not callable(suppress):
            raise GitLabCredentialScopeError(
                'GitHub credentials cannot be withheld for this sandbox'
            )
        suppress()


class GitLabGrantScope(str, Enum):
    """What a GitLab grant without a ``sandbox_id`` claim resolves (OHE-4328).

    ``USER``: the user's own provider token (``provider_type`` or a named
    ``oauth_provider_id``). It is stored per user and provider, not per org,
    so an ``org_id`` signed into the envelope does not narrow whose credential
    it releases: it is judged like a legacy reference.
    ``ORG``: a custom ``GITLAB_TOKEN`` read from the signed org's own secret
    store, judged by that org only.

    Callers pass the scope explicitly; the default is ``USER``, the stricter.
    """

    USER = 'user'
    ORG = 'org'


async def _user_in_enforced_org(user_id: str) -> bool:
    from storage.org_member_store import OrgMemberStore

    memberships = await OrgMemberStore.get_user_orgs(UUID(user_id))
    return any(is_broker_enforced_for_org(m.org_id) for m in memberships)


async def gitlab_grant_allowed(
    user_id: str,
    *,
    sandbox_id: str | None,
    org_id: UUID | None = None,
    scope: GitLabGrantScope = GitLabGrantScope.USER,
) -> bool:
    """Whether a GitLab grant of ``user_id`` may be exchanged for a token.

    A grant naming a sandbox is honored only for a direct sandbox: with the
    deployment switch on, a direct sandbox of that user outside any
    broker-only org; with it off, a direct sandbox of that user or a legacy
    sandbox with no stored row. A grant naming none cannot be tied to a sandbox,
    so it is judged by its principal:

    * any reference signed for a broker-only org (``org_id``) is refused.
    * an org-scoped reference (``scope=ORG``: a custom ``GITLAB_TOKEN`` of the
      signed org's secret store) is refused when its user has a brokered
      sandbox whose credentials belong to that org. Memberships and brokered
      sandboxes of other orgs do not matter: it reads that org's secrets only.
    * a user-scoped reference (``scope=USER``: ``provider_type`` or a named
      ``oauth_provider_id``, org-bound or not) and a legacy reference (no
      org) release the user's own token, so they are refused while the user
      has any brokered sandbox, in any org or with no recorded org, or, with
      the switch on, belongs to a broker-only org.

    Brokered sandboxes are counted whatever the switch says, so switching the
    beta off never hands a brokered sandbox's project a direct credential.
    Any lookup failure refuses.
    """
    relay_enabled = is_gitlab_relay_enabled()
    try:
        from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

        if org_id is not None and is_broker_enforced_for_org(org_id):
            return False
        if sandbox_id is not None:
            record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
            if record is None:
                return not relay_enabled
            return (
                record.created_by_user_id == user_id
                and record.gitlab_access == SandboxGitLabAccess.DIRECT.value
                and not is_broker_enforced_for_org(record.credential_org_id)
            )
        if org_id is not None and scope == GitLabGrantScope.ORG:
            return not await GitLabRelayLeaseStore.user_has_brokered_sandbox(
                user_id, credential_org_id=org_id
            )
        if await GitLabRelayLeaseStore.user_has_brokered_sandbox(user_id):
            return False
        if not relay_enabled:
            return True
        return not await _user_in_enforced_org(user_id)
    except Exception:
        _logger.warning('gitlab_relay:grant_policy_failed', exc_info=True)
        return False


async def gitlab_bound_service_grant_allowed(org_id: UUID) -> bool:
    """Whether a GitLab reference bound to the automations service may resolve.

    The caller has verified the service key at redemption, so the token goes
    to the service's own preflight and to no sandbox: the user's brokered
    sandboxes do not matter. Only the signed org's policy applies: a
    broker-only org is refused. Any failure refuses.
    """
    try:
        return not is_broker_enforced_for_org(org_id)
    except Exception:
        _logger.warning('gitlab_relay:bound_service_policy_failed', exc_info=True)
        return False


async def gitlab_bound_sandbox_grant_allowed(
    user_id: str, *, sandbox_id: str, org_id: UUID
) -> bool:
    """Whether a GitLab reference bound to one sandbox may resolve (OHE-4328).

    The caller has verified that the request's callback key (or, for a sandbox
    without one, its session key) belongs to ``sandbox_id``. That sandbox's
    persisted row must exist, belong to ``user_id``, hold its credentials in the
    signed ``org_id`` and be direct; the org must not be broker-only. There is
    no missing-row fallback, with the deployment switch on or off, and brokered
    sandboxes of the user in other orgs do not matter: the token reaches only
    this sandbox. Any failure refuses.
    """
    try:
        from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore

        if is_broker_enforced_for_org(org_id):
            return False
        record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
        if record is None:
            return False
        return (
            record.sandbox_id == sandbox_id
            and record.created_by_user_id == user_id
            and record.credential_org_id == org_id
            and record.gitlab_access == SandboxGitLabAccess.DIRECT.value
        )
    except Exception:
        _logger.warning('gitlab_relay:bound_sandbox_policy_failed', exc_info=True)
        return False


async def is_gitlab_oauth_provider(oauth_provider_id: int) -> bool:
    """Whether a named OAuth secret's provider row is a GitLab provider.

    True when the row cannot be read, so the caller treats it as GitLab and
    applies the GitLab policy. Answered with the deployment switch off too:
    named OAuth secrets of a brokered sandbox stay withheld (OHE-4328).
    """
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
