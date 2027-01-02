"""The scope gateway's rules. No I/O: every function here only decides."""

from __future__ import annotations

import base64
import binascii
import enum
import ipaddress
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

READ_ONLY_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})
WEB_PORTS = {'http': 80, 'https': 443}
# The gateway's own answers about the test (its scope, the site's TLS).
GATEWAY_HOST = 'scope-gateway.internal'

# A conservative pace: a few requests a second, with room for a page's assets.
REQUESTS_PER_SECOND = 3.0
REQUEST_BURST = 9
# A test reads pages, not archives: what one answer and one whole test may
# carry back. Enough to map and check a site, too little to copy its data.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_RUN_BYTES = 500 * 1024 * 1024


class Refusal(enum.Enum):
    """Why a request was refused. The value is what the sandbox is told."""

    CREDENTIAL = 'credential_not_recognized'
    SANDBOX = 'sandbox_not_recognized'
    ENDED = 'test_ended'
    HOST = 'host_out_of_scope'
    PORT = 'port_not_allowed'
    METHOD = 'method_not_allowed'
    PROTOCOL = 'protocol_not_allowed'
    ADDRESS = 'address_not_allowed'
    RATE = 'rate_limited'
    DATA = 'data_limit_reached'


@dataclass(frozen=True)
class Scope:
    """What one security test may reach."""

    run_id: UUID
    hostname: str
    # A test of a deliberately vulnerable target on a developer's machine.
    local_test: bool = False


def parse_credential(proxy_authorization: str | None) -> tuple[UUID, str] | None:
    """The test's id and its token from a ``Proxy-Authorization`` header."""
    if not proxy_authorization:
        return None
    scheme, _, encoded = proxy_authorization.partition(' ')
    if scheme.lower() != 'basic':
        return None
    try:
        run_id, _, token = (
            base64.b64decode(encoded, validate=True).decode().partition(':')
        )
        return (UUID(run_id), token) if token else None
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def _same_host(scope: Scope, host: str) -> bool:
    return host.lower().rstrip('.') == scope.hostname


def decide_tunnel(scope: Scope, host: str, port: int) -> Refusal | None:
    """An HTTPS tunnel (``CONNECT``): only to the test's hostname, on 443."""
    if not _same_host(scope, host):
        return Refusal.HOST
    if port != WEB_PORTS['https']:
        return Refusal.PORT
    return None


def decide_request(
    scope: Scope,
    *,
    scheme: str,
    host: str,
    port: int,
    method: str,
    host_header: str | None = None,
    is_upgrade: bool = False,
) -> Refusal | None:
    """One request, plain or inside a tunnel: the test's host, and only reading.

    ``host_header`` is the site the request names to the server (``Host``, or
    ``:authority``). It must be the test's hostname too: on an address that
    many sites share, another name would reach someone else's site.
    """
    if not _same_host(scope, host):
        return Refusal.HOST
    if host_header is not None and not _same_host(
        scope, host_header.rsplit(':', 1)[0] if ':' in host_header else host_header
    ):
        return Refusal.HOST
    if WEB_PORTS.get(scheme) != port:
        return Refusal.PORT
    if method.upper() not in READ_ONLY_METHODS:
        return Refusal.METHOD
    if is_upgrade:
        # A WebSocket, or any other protocol switch, is not a read.
        return Refusal.PROTOCOL
    return None


_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        '127.0.0.0/8',
        '10.0.0.0/8',
        '172.16.0.0/12',
        '192.168.0.0/16',
        '::1/128',
        'fc00::/7',
    )
)


def decide_addresses(scope: Scope, addresses: Iterable[str]) -> Refusal | None:
    """Where the hostname resolves to, which the gateway looks up itself.

    A real site must be on the public internet: a name that points inside a
    network is refused, so a verified domain cannot be aimed at someone's
    internal systems. A local test is the opposite: only this machine's own
    networks. One address of the wrong kind refuses the request.
    """
    try:
        parsed = [ipaddress.ip_address(address) for address in addresses]
    except ValueError:
        return Refusal.ADDRESS
    if not parsed:
        return Refusal.ADDRESS
    for address in parsed:
        is_local = any(address in network for network in _LOCAL_NETWORKS)
        if is_local != scope.local_test or (
            not scope.local_test and not address.is_global
        ):
            return Refusal.ADDRESS
    return None


@dataclass
class RateLimit:
    """A token bucket: ``rate`` requests a second, ``burst`` at once."""

    rate: float = REQUESTS_PER_SECOND
    burst: int = REQUEST_BURST
    _tokens: float = field(default=-1.0, init=False)
    _at: float = field(default=0.0, init=False)

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if self._tokens < 0:
            self._tokens = float(self.burst)
        else:
            self._tokens = min(
                float(self.burst), self._tokens + (now - self._at) * self.rate
            )
        self._at = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True
