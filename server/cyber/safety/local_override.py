"""A stand-in for DNS verification, for local development only.

A security test needs a verified hostname, and a deliberately vulnerable test
target on a developer's machine has no public DNS. ``CYBER_LOCAL_TEST_HOSTNAMES``
lists names that count as verified without a DNS record. It works only when
every one of these holds, and the server refuses to start otherwise:

- this server's own address (``WEB_HOST``) is a local one;
- each name ends in ``.test`` or ``.localhost``, which can never be public
  hosts (RFC 6761).

A listed name must also resolve, at the time of each test, only to this
machine or a private network. The deployment charts never set this variable,
and a test that used it is recorded as a local test.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Mapping

ENV_VAR = 'CYBER_LOCAL_TEST_HOSTNAMES'
_LOCAL_SUFFIXES = ('.test', '.localhost')
_LOCAL_APP_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
# This machine and private networks, spelled out: ``is_private`` would also
# accept ranges that are merely reserved.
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

Resolve = Callable[[str], Awaitable[list[str]]]


class LocalOverrideRefused(RuntimeError):
    """The setting is present where it must not be, or lists a name it may not."""


def _is_local_app_address(web_host: str) -> bool:
    host = web_host.strip().lower()
    if host.startswith('['):  # [::1]:3000
        host = host[1:].split(']', 1)[0]
    elif host.count(':') == 1:  # localhost:3000
        host = host.split(':', 1)[0]
    return host in _LOCAL_APP_HOSTS or host.endswith('.localhost')


def local_test_hostnames(
    environ: Mapping[str, str], *, web_host: str
) -> frozenset[str]:
    """The names that count as verified without a DNS record: none, normally.

    Raises:
        LocalOverrideRefused: The setting is present on a server that is not
            at a local address, or it lists a name that could be a real host.
    """
    names = frozenset(
        name.strip().lower()
        for name in environ.get(ENV_VAR, '').split(',')
        if name.strip()
    )
    if not names:
        return frozenset()
    if not _is_local_app_address(web_host):
        raise LocalOverrideRefused(
            f'{ENV_VAR} is set, but this server is not at a local address. '
            'Remove it: it is for local development only.'
        )
    if not all(name.endswith(_LOCAL_SUFFIXES) for name in names):
        raise LocalOverrideRefused(
            f'{ENV_VAR} may only list names that end in .test or .localhost.'
        )
    return names


async def _system_resolve(hostname: str) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    return [str(sockaddr[0]) for *_, sockaddr in found]


async def resolves_only_to_local_addresses(
    hostname: str, resolve: Resolve = _system_resolve
) -> bool:
    """Whether every address of ``hostname`` is this machine or a private network."""
    try:
        addresses = [
            ipaddress.ip_address(address) for address in await resolve(hostname)
        ]
    except (OSError, ValueError):
        return False
    return bool(addresses) and all(
        any(address in network for network in _LOCAL_NETWORKS) for address in addresses
    )
