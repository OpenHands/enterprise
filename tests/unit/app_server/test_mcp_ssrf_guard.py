"""The connection-time SSRF guard, exercised through the real MCP probe.

Nothing on the probe path is mocked except DNS, which stands in for an
attacker-controlled name server. The targets are real sockets on loopback:
the guard must stop a connection before it is made, and must not get in the
way of a connection the operator allowed.
"""

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from ipaddress import ip_address
from unittest.mock import patch

import httpcore2
import pytest
import uvicorn
from fastmcp import FastMCP

from openhands.agent_server.mcp_router import (
    MCPTestFailure,
    MCPTestRequest,
    MCPTestSuccess,
    _probe_mcp_server,
)
from openhands.app_server.mcp import ssrf_guard
from openhands.app_server.mcp.ssrf_guard import (
    ALLOW_LOCAL_TARGETS_ENV,
    ALLOWED_CIDRS_ENV,
    install_connect_guard,
    is_address_allowed,
)

PROXY_ENVS = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY')


@pytest.fixture(autouse=True)
def guard(monkeypatch):
    for name in PROXY_ENVS:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv(ALLOW_LOCAL_TARGETS_ENV, raising=False)
    monkeypatch.delenv(ALLOWED_CIDRS_ENV, raising=False)
    install_connect_guard()


class _Listener:
    """A TCP port that records whether anyone connected to it."""

    def __init__(self, host: str) -> None:
        self._socket = socket.socket()
        self._socket.bind((host, 0))
        self._socket.listen()
        self._socket.settimeout(0.1)
        self.port = self._socket.getsockname()[1]
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._socket.accept()
            except OSError:
                continue
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self._socket.close()


@pytest.fixture
def listener() -> Iterator[_Listener]:
    with closing(_Listener('127.0.0.1')) as listener:
        yield listener


@pytest.fixture
def mcp_server_port() -> Iterator[int]:
    server = FastMCP('target')

    @server.tool()
    def echo() -> str:
        return 'ok'

    config = uvicorn.Config(
        server.http_app(path='/mcp'), host='127.0.0.1', port=0, log_level='error'
    )
    uvicorn_server = uvicorn.Server(config)
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not uvicorn_server.started:
        assert time.monotonic() < deadline, 'test MCP server did not start'
        time.sleep(0.05)
    yield uvicorn_server.servers[0].sockets[0].getsockname()[1]
    uvicorn_server.should_exit = True
    thread.join(timeout=10)


def _probe(url: str):
    request = MCPTestRequest.model_validate(
        {'server': {'url': url, 'transport': 'http'}, 'timeout': 10}
    )
    return _probe_mcp_server(request, None)


def _rebind_to(address: str):
    """Make the connecting client's DNS lookup answer ``address``."""

    async def getaddrinfo(host, port, **kwargs):
        family = socket.AF_INET6 if ':' in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, '', (address, port))]

    return patch.object(ssrf_guard.anyio, 'getaddrinfo', getaddrinfo)


def test_refuses_a_loopback_target_without_connecting(listener):
    result = _probe(f'http://127.0.0.1:{listener.port}/mcp')

    assert isinstance(result, MCPTestFailure)
    assert listener.connections == 0


def test_refuses_a_name_that_resolves_to_loopback_at_connect_time(listener):
    # The pre-check can have seen a public answer for the same name.
    with _rebind_to('127.0.0.1'):
        result = _probe(f'http://rebound.example.com:{listener.port}/mcp')

    assert isinstance(result, MCPTestFailure)
    assert listener.connections == 0


@pytest.mark.parametrize('address', ['169.254.169.254', '10.0.0.7', '::1', 'fd00::1'])
def test_refuses_every_non_public_address_class(address, listener):
    with _rebind_to(address):
        result = _probe(f'http://internal.example.com:{listener.port}/mcp')

    assert isinstance(result, MCPTestFailure)
    assert listener.connections == 0


def test_the_network_backend_itself_refuses_blocked_addresses():
    # Every request of the MCP client, OAuth discovery included, connects
    # through this backend.
    with pytest.raises(httpcore2.ConnectError, match='cannot be probed'):
        asyncio.run(_connect('127.0.0.1', 9))


async def _connect(host: str, port: int):
    backend = ssrf_guard.AutoBackend()
    return await backend.connect_tcp(host, port, timeout=2)


def test_connects_to_the_listed_private_network(mcp_server_port, monkeypatch):
    monkeypatch.setenv(ALLOWED_CIDRS_ENV, '127.0.0.1/32')

    result = _probe(f'http://localhost:{mcp_server_port}/mcp')

    assert isinstance(result, MCPTestSuccess)
    assert result.tools == ['echo']


def test_a_listed_network_does_not_cover_other_addresses(listener, monkeypatch):
    monkeypatch.setenv(ALLOWED_CIDRS_ENV, '10.20.0.0/16')

    result = _probe(f'http://127.0.0.1:{listener.port}/mcp')

    assert isinstance(result, MCPTestFailure)
    assert listener.connections == 0


def test_the_development_switch_turns_the_guard_off(mcp_server_port, monkeypatch):
    monkeypatch.setenv(ALLOW_LOCAL_TARGETS_ENV, 'true')

    result = _probe(f'http://127.0.0.1:{mcp_server_port}/mcp')

    assert isinstance(result, MCPTestSuccess)


def test_connects_to_a_configured_proxy_on_a_private_address(listener, monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', f'http://127.0.0.1:{listener.port}')

    stream = asyncio.run(_connect('127.0.0.1', listener.port))

    assert stream is not None


def test_a_proxy_setting_does_not_open_other_ports_on_the_proxy_host(
    listener, monkeypatch
):
    monkeypatch.setenv('HTTPS_PROXY', f'http://127.0.0.1:{listener.port + 1}')

    with pytest.raises(httpcore2.ConnectError, match='cannot be probed'):
        asyncio.run(_connect('127.0.0.1', listener.port))


def test_a_proxy_setting_does_not_open_other_hosts(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://10.20.30.40:3128')

    with pytest.raises(httpcore2.ConnectError, match='cannot be probed'):
        asyncio.run(_connect('10.20.30.41', 3128))


def test_the_mcp_client_connects_to_the_configured_proxy(listener, monkeypatch):
    # The MCP SDK's own client honours HTTP_PROXY: it connects to the proxy's
    # private address, which the guard must not mistake for the MCP server's.
    monkeypatch.setenv('HTTP_PROXY', f'http://127.0.0.1:{listener.port}')

    result = _probe('http://mcp.example.com/mcp')

    assert isinstance(result, MCPTestFailure)
    assert 'cannot be probed' not in result.error
    assert listener.connections >= 1


@pytest.fixture
def host_approver(monkeypatch):
    """Approve the host ``approved.example.com`` the way the allowlist would."""
    monkeypatch.setattr(
        ssrf_guard, '_host_approver', lambda host, port: host == 'approved.example.com'
    )


@pytest.mark.parametrize('address', ['10.1.2.3', '172.16.0.5', '100.64.0.1', 'fd00::1'])
def test_a_host_the_allowlist_approves_may_use_a_private_address(
    address, host_approver, monkeypatch
):
    connected: list[str] = []

    async def record(self, host, port, *args, **kwargs):
        connected.append(host)
        return object()

    monkeypatch.setattr(ssrf_guard, '_original_connect_tcp', record)
    with _rebind_to(address):
        asyncio.run(_connect('approved.example.com', 443))

    assert connected == [address]


def test_an_unapproved_host_may_not_use_a_private_address(host_approver):
    with _rebind_to('10.1.2.3'):
        with pytest.raises(httpcore2.ConnectError, match='cannot be probed'):
            asyncio.run(_connect('other.example.com', 443))


@pytest.mark.parametrize(
    'address', ['127.0.0.1', '169.254.169.254', '::1', '0.0.0.0', '224.0.0.1']
)
def test_approval_never_opens_special_addresses(address, host_approver, listener):
    with _rebind_to(address):
        with pytest.raises(httpcore2.ConnectError, match='cannot be probed'):
            asyncio.run(_connect('approved.example.com', listener.port))

    assert listener.connections == 0


@pytest.mark.parametrize(
    ('address', 'allowed'),
    [
        ('93.184.216.34', True),
        ('2606:2800:220:1:248:1893:25c8:1946', True),
        ('127.0.0.1', False),
        ('10.1.2.3', False),
        ('100.64.0.1', False),
        ('169.254.169.254', False),
        ('224.0.0.1', False),
        ('::ffff:10.1.2.3', False),
        ('::ffff:93.184.216.34', True),
        ('64:ff9b::7f00:1', False),
        ('2002:7f00:1::1', False),
    ],
)
def test_address_policy(address, allowed):
    assert is_address_allowed(ip_address(address)) is allowed


def test_a_malformed_allow_list_fails_startup(monkeypatch):
    monkeypatch.setenv(ALLOWED_CIDRS_ENV, '10.0.0.0/8, not-a-network')

    with pytest.raises(ValueError):
        install_connect_guard()
