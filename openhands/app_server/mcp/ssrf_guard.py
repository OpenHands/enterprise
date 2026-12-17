"""Connection-time SSRF guard for the app server's MCP HTTP stack.

The MCP probe routes make the app server open outbound connections to URLs a
user supplies. Checking the URL up front is not enough: the check and the
connection resolve DNS separately (rebinding), and the MCP client opens further
connections of its own (OAuth discovery, registration and token requests;
redirects within an origin). So the guard sits where the connection is made.

``httpx2``, the HTTP client behind ``mcp`` / ``fastmcp``, runs on its own
``httpcore2``. Only the MCP client stack uses it (the user-driven probe routes
and the Tavily MCP proxy, whose host is public), so wrapping
``AutoBackend.connect_tcp`` there covers every MCP connection and no other
traffic. The wrapper resolves the host once, refuses every address that is not
a public unicast address, and connects to the address it checked. TLS still
verifies the certificate against the original host name: httpcore2 takes the
server name from the request origin, not from the address it connects to.

Allowed destinations are public addresses plus private-network addresses
(RFC 1918, CGNAT, ULA) of a host a super admin has put on the proxy allowlist:
that is how a self-hosted deployment approves an MCP server on its internal
network. Loopback, link-local (node and cloud metadata services), unspecified,
multicast and reserved addresses are never allowed that way. Operators can also
list whole networks in ``MCP_PROBE_ALLOWED_CIDRS`` (comma separated, e.g.
``10.20.0.0/16``); do not list loopback or link-local ranges there.
``MCP_TEST_ALLOW_LOCAL_TARGETS=true`` turns the guard off for local development.

An outbound proxy set in the environment (``HTTP_PROXY`` / ``HTTPS_PROXY`` /
``ALL_PROXY``, which httpx2 honours) is permitted: the client then connects to
the proxy instead of the MCP server, and the proxy usually has a private
address. The proxy is operator configuration, so the guard lets connections to
exactly its host and port through and the proxy resolves the MCP server and
enforces its own destination policy. The proxy allowlist still applies to the
MCP server URL. Hosts matched by ``NO_PROXY`` connect directly and are checked
as usual.
"""

import ipaddress
import os
import socket
from collections.abc import Callable, Iterable
from functools import lru_cache
from urllib.parse import urlsplit
from urllib.request import getproxies

import anyio
import httpcore2
from fastmcp.server.auth.ssrf import is_ip_allowed
from httpcore2._backends.auto import AutoBackend
from httpcore2._backends.base import AsyncNetworkStream

ALLOWED_CIDRS_ENV = 'MCP_PROBE_ALLOWED_CIDRS'
ALLOW_LOCAL_TARGETS_ENV = 'MCP_TEST_ALLOW_LOCAL_TARGETS'

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network

_PRIVATE_NETWORKS: tuple[_Network, ...] = tuple(
    ipaddress.ip_network(network)
    for network in (
        '10.0.0.0/8',
        '172.16.0.0/12',
        '192.168.0.0/16',
        '100.64.0.0/10',
        'fc00::/7',
    )
)

# Whether the proxy allowlist approves connecting to this host and port. Set by
# ``install_connect_guard``; the allowlist lives with the SaaS modules.
HostApprover = Callable[[str, int], bool]
_host_approver: HostApprover | None = None


def guard_disabled() -> bool:
    return os.environ.get(ALLOW_LOCAL_TARGETS_ENV, '').lower() in ('1', 'true', 'yes')


@lru_cache(maxsize=8)
def _parse_networks(raw: str) -> tuple[_Network, ...]:
    return tuple(
        ipaddress.ip_network(entry.strip(), strict=False)
        for entry in raw.split(',')
        if entry.strip()
    )


def allowed_networks() -> tuple[_Network, ...]:
    return _parse_networks(os.environ.get(ALLOWED_CIDRS_ENV, ''))


def _in_any(address: _IPAddress, networks: Iterable[_Network]) -> bool:
    return any(
        address.version == network.version and address in network
        for network in networks
    )


def is_host_approved(host: str, port: int) -> bool:
    return _host_approver is not None and _host_approver(host, port)


def is_address_allowed(address: _IPAddress, host_approved: bool = False) -> bool:
    """Whether the app server may connect to ``address`` for an MCP server.

    ``host_approved`` says the host being connected to is on the proxy
    allowlist, which opens private-network addresses (never loopback,
    link-local or other special ranges).
    """
    if guard_disabled():
        return True
    mapped = getattr(address, 'ipv4_mapped', None)
    candidate = mapped or address
    if _in_any(candidate, allowed_networks()):
        return True
    if is_ip_allowed(str(candidate)):
        return True
    return host_approved and _in_any(candidate, _PRIVATE_NETWORKS)


def _configured_proxy_endpoints() -> set[tuple[str, int]]:
    endpoints: set[tuple[str, int]] = set()
    for scheme, proxy_url in getproxies().items():
        if scheme == 'no':
            continue
        try:
            parts = urlsplit(proxy_url if '://' in proxy_url else f'http://{proxy_url}')
            port = parts.port or (443 if parts.scheme == 'https' else 80)
        except ValueError:
            continue
        if parts.hostname:
            endpoints.add((parts.hostname.lower(), port))
    return endpoints


def is_configured_proxy(host: str, port: int) -> bool:
    return (host.lower(), port) in _configured_proxy_endpoints()


def blocked_message(host: str, address: _IPAddress) -> str:
    return (
        f'MCP server host {host!r} resolves to {address}, which cannot be '
        'probed from the app server. Only public addresses are allowed, unless '
        'a super admin adds the host to the proxy allowlist (private networks '
        f'only) or the operator lists the network in {ALLOWED_CIDRS_ENV}. An '
        'outbound proxy set in HTTP_PROXY / HTTPS_PROXY is allowed automatically.'
    )


async def _resolve(host: str, port: int) -> list[_IPAddress]:
    try:
        infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise httpcore2.ConnectError(f'Could not resolve {host!r}: {exc}') from exc
    addresses: dict[_IPAddress, None] = {}
    for info in infos:
        addresses[ipaddress.ip_address(info[4][0])] = None
    return list(addresses)


_original_connect_tcp = AutoBackend.connect_tcp
_original_connect_unix_socket = AutoBackend.connect_unix_socket


async def _guarded_connect_tcp(
    self: AutoBackend,
    host: str,
    port: int,
    timeout: float | None = None,
    local_address: str | None = None,
    socket_options: Iterable | None = None,
) -> AsyncNetworkStream:
    if guard_disabled() or is_configured_proxy(host, port):
        return await _original_connect_tcp(
            self, host, port, timeout, local_address, socket_options
        )
    addresses = await _resolve(host, port)
    host_approved = is_host_approved(host, port)
    allowed = [
        address for address in addresses if is_address_allowed(address, host_approved)
    ]
    if not allowed:
        raise httpcore2.ConnectError(blocked_message(host, addresses[0]))

    last_error: Exception | None = None
    for address in allowed:
        try:
            return await _original_connect_tcp(
                self, str(address), port, timeout, local_address, socket_options
            )
        except (httpcore2.ConnectError, httpcore2.ConnectTimeout) as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


async def _guarded_connect_unix_socket(
    self: AutoBackend,
    path: str,
    timeout: float | None = None,
    socket_options: Iterable | None = None,
) -> AsyncNetworkStream:
    if guard_disabled():
        return await _original_connect_unix_socket(self, path, timeout, socket_options)
    raise httpcore2.ConnectError('Unix socket MCP servers are not supported')


def install_connect_guard(host_approver: HostApprover | None = None) -> None:
    """Wrap httpcore2's TCP connect with the address check. Safe to call twice."""
    global _host_approver
    if host_approver is not None:
        _host_approver = host_approver
    allowed_networks()  # a malformed MCP_PROBE_ALLOWED_CIDRS fails startup
    if AutoBackend.connect_tcp is _guarded_connect_tcp:
        return
    AutoBackend.connect_tcp = _guarded_connect_tcp  # type: ignore[method-assign]
    AutoBackend.connect_unix_socket = _guarded_connect_unix_socket  # type: ignore[method-assign]
