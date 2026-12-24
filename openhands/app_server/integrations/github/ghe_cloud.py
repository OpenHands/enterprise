"""GitHub Enterprise Cloud with data residency (``TENANT.ghe.com``) hosts.

A data residency tenant serves the browser and Git at ``TENANT.ghe.com`` and
its REST API at ``https://api.TENANT.ghe.com`` (GraphQL under ``/graphql``),
unlike GitHub Enterprise Server, which serves the API under ``/api/v3`` of
its own host. Only a single DNS label under ``ghe.com`` is a tenant: anything
else (another domain, a deeper subdomain such as ``api.TENANT.ghe.com``, a
port, a path) is not treated as one.
"""

import re
from urllib.parse import urlsplit

GHE_CLOUD_DOMAIN = 'ghe.com'

# One DNS label (RFC 1123: letters, digits and inner hyphens, at most 63).
_TENANT_HOST = re.compile(
    r'(?P<tenant>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.ghe\.com',
)


def is_ghe_cloud_host(host: str | None) -> bool:
    """Whether ``host`` is exactly ``TENANT.ghe.com`` (lowercase, bare host)."""
    return bool(host) and _TENANT_HOST.fullmatch(host or '') is not None


def ghe_cloud_api_urls(host: str) -> tuple[str, str]:
    """The (REST, GraphQL) base URLs of the tenant at ``host``."""
    if not is_ghe_cloud_host(host):
        raise ValueError(f'Not a GitHub Enterprise Cloud tenant host: {host!r}')
    api = f'https://api.{host}'
    return api, f'{api}/graphql'


def normalize_ghe_cloud_host(value: str) -> str:
    """``TENANT.ghe.com`` from what an admin typed, or ``ValueError``.

    Accepts the bare host or its ``https://`` URL with at most a trailing
    slash. Refuses any other scheme, credentials, a port, a path, a query or
    fragment, and any host that is not a single tenant label under ghe.com,
    so a stored host can only ever route to that tenant's documented
    endpoints.
    """
    candidate = value.strip()
    if not candidate:
        raise ValueError('GitHub Enterprise Cloud host is empty')
    parsed = urlsplit(candidate if '://' in candidate else f'https://{candidate}')
    if parsed.scheme != 'https':
        raise ValueError('GitHub Enterprise Cloud host must use HTTPS')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('GitHub Enterprise Cloud host must not include credentials')
    no_port = 'GitHub Enterprise Cloud host must not include a port'
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(no_port) from exc
    if port is not None:
        raise ValueError(no_port)
    if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError(
            'GitHub Enterprise Cloud host must be just the host, such as TENANT.ghe.com'
        )
    host = (parsed.hostname or '').lower()
    if not is_ghe_cloud_host(host):
        raise ValueError(
            'GitHub Enterprise Cloud host must be a single tenant under '
            'ghe.com, such as TENANT.ghe.com'
        )
    return host
