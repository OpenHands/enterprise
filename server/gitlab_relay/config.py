"""Settings of the brokered GitLab beta. Read at call time, so tests and a
config reload see the current environment.

Everything defaults to off. With ``GITLAB_RELAY_ENABLED`` unset, no code path
reads the lease store or the sandbox mode, and every flow behaves as before.
"""

from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit
from uuid import UUID

_logger = logging.getLogger(__name__)

_TRUTHY = ('true', '1')

# The capability the Runtime API must declare before a brokered sandbox can be
# launched, and that every pod-identity answer must carry.
POD_IDENTITY_CAPABILITY = 'openhands.pod-identity/v1'

# A pod-identity answer older than this is stale and denies the request.
POD_IDENTITY_MAX_AGE_SECONDS = 30

# A lease outlives no pod (it is pinned to one pod UID), and no working session.
LEASE_TTL_SECONDS = 12 * 60 * 60


def _env_flag(name: str) -> bool:
    return os.getenv(name, 'false').strip().lower() in _TRUTHY


def is_gitlab_relay_enabled() -> bool:
    """Whether the brokered GitLab beta is on for this deployment."""
    return _env_flag('GITLAB_RELAY_ENABLED')


def relay_direct_listener_declared() -> bool:
    """The deployment's declaration that the relay route is served on a
    listener whose ASGI ``client`` is the direct L4 socket peer: no proxy-header
    rewriting, no mesh sidecar, no SNAT and no forward proxy on the
    sandbox-to-relay path. Without it the relay refuses every request: it then
    cannot tell which pod is calling.
    """
    return _env_flag('GITLAB_RELAY_DIRECT_LISTENER')


def gitlab_relay_base_url() -> str | None:
    """The relay's base URL as sandboxes reach it, or None when unusable.

    It must be ``https`` and carry no credentials, query or fragment.
    """
    raw = os.getenv('GITLAB_RELAY_BASE_URL', '').strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if (
        parsed.scheme != 'https'
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        _logger.error('gitlab_relay:invalid_base_url')
        return None
    return raw.rstrip('/')


class _AllOrgs:
    """Every organization: what an unparsable enforcement list means."""


ALL_ORGS = _AllOrgs()


def broker_enforced_org_ids() -> frozenset[UUID] | _AllOrgs:
    """Organizations where only brokered GitLab sandboxes may be launched.

    ``GITLAB_RELAY_ENFORCED_ORG_IDS`` is a comma-separated list of org ids, or
    ``*`` for every org. An entry that does not parse enforces the policy on
    every org rather than on none.
    """
    raw = os.getenv('GITLAB_RELAY_ENFORCED_ORG_IDS', '').strip()
    if not raw:
        return frozenset()
    ids: set[UUID] = set()
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        if item == '*':
            return ALL_ORGS
        try:
            ids.add(UUID(item))
        except ValueError:
            _logger.error('gitlab_relay:invalid_enforced_org_id')
            return ALL_ORGS
    return frozenset(ids)


def is_broker_enforced_for_org(org_id: UUID | None) -> bool:
    """Whether ``org_id`` allows brokered GitLab sandboxes only.

    Off with the beta off. An unknown org (``None``) counts as enforced only
    when every org is.
    """
    if not is_gitlab_relay_enabled():
        return False
    enforced = broker_enforced_org_ids()
    if isinstance(enforced, _AllOrgs):
        return True
    return org_id is not None and org_id in enforced
