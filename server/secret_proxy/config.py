"""Deployment switch for proxy secret delivery. OFF unless SECRET_PROXY_ENABLED=true;
when OFF nothing is mounted, the secrets API rejects proxy delivery and launches
deliver no placeholders."""

import os
from dataclasses import dataclass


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


def get_settings() -> SecretProxySettings | None:
    if os.environ.get('SECRET_PROXY_ENABLED', '').strip().lower() not in ('1', 'true'):
        return None
    control_token = os.environ.get('SECRET_PROXY_CONTROL_TOKEN', '')
    if not control_token:
        raise SecretProxyConfigError(
            'SECRET_PROXY_CONTROL_TOKEN is required when SECRET_PROXY_ENABLED=true'
        )
    return SecretProxySettings(
        control_token=control_token,
        management_url=os.environ.get('SECRET_PROXY_MANAGEMENT_URL', '').rstrip('/')
        or None,
        management_key=os.environ.get('SECRET_PROXY_MANAGEMENT_KEY') or None,
    )
