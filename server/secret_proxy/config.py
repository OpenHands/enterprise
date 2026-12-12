"""Deployment switch for proxy secret delivery. OFF unless SECRET_PROXY_ENABLED=true;
when OFF nothing is mounted, the secrets API rejects proxy delivery and launches
deliver no placeholders."""

import os
import re
from dataclasses import dataclass

# A Kubernetes label value as runtime-api names egress groups (DNS label).
_EGRESS_GROUP = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


class SecretProxyConfigError(ValueError):
    """Deployment misconfiguration caught at startup, not at the first sync."""


@dataclass(frozen=True)
class SecretProxySettings:
    # Bearer token the proxy presents to the sync endpoint (its IRON_PROXY_TOKEN).
    control_token: str
    # The proxy's management API, used to make it pull new config at once.
    # Without it a new placeholder works after the proxy's next poll.
    management_url: str | None
    management_key: str | None
    # Kubernetes (runtime-api) deployments: the egress group a sandbox must be
    # verified to run in before it gets a placeholder. Unset (standalone
    # Docker and every deployment that routes egress otherwise): no check.
    required_egress_group: str | None = None


def get_settings() -> SecretProxySettings | None:
    if os.environ.get('SECRET_PROXY_ENABLED', '').strip().lower() not in ('1', 'true'):
        return None
    control_token = os.environ.get('SECRET_PROXY_CONTROL_TOKEN', '')
    if not control_token:
        raise SecretProxyConfigError(
            'SECRET_PROXY_CONTROL_TOKEN is required when SECRET_PROXY_ENABLED=true'
        )
    required_egress_group = (
        os.environ.get('SECRET_PROXY_REQUIRED_EGRESS_GROUP', '').strip() or None
    )
    if required_egress_group and not _EGRESS_GROUP.fullmatch(required_egress_group):
        raise SecretProxyConfigError(
            'SECRET_PROXY_REQUIRED_EGRESS_GROUP must be a DNS label such as '
            'secret-proxy'
        )
    return SecretProxySettings(
        control_token=control_token,
        required_egress_group=required_egress_group,
        management_url=os.environ.get('SECRET_PROXY_MANAGEMENT_URL', '').rstrip('/')
        or None,
        management_key=os.environ.get('SECRET_PROXY_MANAGEMENT_KEY') or None,
    )
