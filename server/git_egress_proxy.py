"""An optional, operator-configured egress proxy for Git Smart HTTP forwarding.

Provider-neutral: a relay calls :func:`git_egress_client` only for the final,
already authorized Git request it forwards to the provider. Provider API
calls made by the app itself (lookups, token refresh) never use it.

Settings (environment, read at call time):

- ``GIT_EGRESS_PROXY_URL``: ``http://host:port`` of an explicit HTTP
  ``CONNECT`` proxy (for example Iron Proxy's tunnel listener). Absent: no
  egress proxy, and callers keep their previous behavior. Present but blank:
  misconfigured, as is a bundle without a URL or a blank bundle.
- ``GIT_EGRESS_PROXY_CA_BUNDLE``: optional path to a PEM bundle that is then
  the *only* trust for the TLS session inside the tunnel (for a proxy that
  terminates and re-signs TLS). Unset: the certifi public trust bundle.

When the URL is set, the client reaches the provider only through that proxy:
``trust_env`` is off and TLS uses an explicit trust file, so proxy settings
and ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` from the environment are ignored, and there is no fallback to a direct connection. Any setting that
does not validate raises :class:`GitEgressProxyMisconfigured`, so the caller
fails closed. TLS to the provider is always verified (hostname and chain);
redirects are never followed. The proxy URL can carry no credentials, path or
query, and neither the URL nor the bundle path is ever logged.
"""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass
from urllib.parse import urlsplit

import certifi
import httpx

PROXY_URL_ENV = 'GIT_EGRESS_PROXY_URL'
CA_BUNDLE_ENV = 'GIT_EGRESS_PROXY_CA_BUNDLE'


class GitEgressProxyMisconfigured(Exception):
    """The egress proxy is set but unusable. The message is a fixed reason code
    and never holds a setting's value."""


@dataclass(frozen=True)
class GitEgressProxySettings:
    proxy_url: str
    ca_bundle: str | None


def git_egress_proxy_settings() -> GitEgressProxySettings | None:
    """The configured egress proxy, or None when neither setting is present.

    A setting that is present but blank is an incomplete opt-in, not an absent
    one: it refuses rather than connect directly.
    """
    url_value = os.environ.get(PROXY_URL_ENV)
    ca_value = os.environ.get(CA_BUNDLE_ENV)
    if url_value is None:
        if ca_value is not None:
            raise GitEgressProxyMisconfigured('ca_bundle_without_proxy')
        return None
    raw_url = url_value.strip()
    if not raw_url:
        raise GitEgressProxyMisconfigured('proxy_url')
    ca_bundle = None
    if ca_value is not None:
        ca_bundle = ca_value.strip()
        if not ca_bundle:
            raise GitEgressProxyMisconfigured('ca_bundle')
    try:
        parsed = urlsplit(raw_url)
        port = parsed.port
    except ValueError as exc:
        raise GitEgressProxyMisconfigured('proxy_url') from exc
    if (
        parsed.scheme != 'http'
        or not parsed.hostname
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ('', '/')
        or parsed.query
        or parsed.fragment
    ):
        raise GitEgressProxyMisconfigured('proxy_url')
    if ca_bundle is not None and not os.path.isabs(ca_bundle):
        raise GitEgressProxyMisconfigured('ca_bundle')
    return GitEgressProxySettings(
        proxy_url=f'http://{parsed.netloc}', ca_bundle=ca_bundle
    )


def _tls_context(ca_bundle: str | None) -> ssl.SSLContext:
    try:
        # Passing a file explicitly prevents OpenSSL from reading ambient
        # trust settings. Hostname checking and CERT_REQUIRED stay on.
        context = ssl.create_default_context(cafile=ca_bundle or certifi.where())
    except (OSError, ssl.SSLError) as exc:
        raise GitEgressProxyMisconfigured('ca_bundle') from exc
    if not context.get_ca_certs():
        raise GitEgressProxyMisconfigured('ca_bundle')
    return context


def build_git_egress_client(
    settings: GitEgressProxySettings, timeout: httpx.Timeout
) -> httpx.AsyncClient:
    """A client that reaches ``https://`` upstreams only through ``CONNECT`` to
    the configured proxy, with verified TLS inside the tunnel."""
    return httpx.AsyncClient(
        proxy=httpx.Proxy(settings.proxy_url),
        verify=_tls_context(settings.ca_bundle),
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    )


_clients: dict[GitEgressProxySettings, httpx.AsyncClient] = {}


def git_egress_client(timeout: httpx.Timeout) -> httpx.AsyncClient | None:
    """The egress client for the current settings, or None when no egress
    proxy is configured. Raises :class:`GitEgressProxyMisconfigured`."""
    settings = git_egress_proxy_settings()
    if settings is None:
        return None
    client = _clients.get(settings)
    if client is None:
        client = build_git_egress_client(settings, timeout)
        _clients[settings] = client
    return client


async def aclose_git_egress_clients() -> None:
    """Close every egress client, at listener shutdown."""
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        await client.aclose()
