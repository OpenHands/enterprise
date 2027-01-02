"""The scope gateway applied to connections and requests (``server.cyber.gateway.addon``).

mitmproxy's own test flows stand in for connections, and a small in-memory
store for the database. No connection is opened.
"""

import base64
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from mitmproxy.test import tflow, tutils

from server.cyber.gateway.addon import REFUSAL_HEADER, ScopeGateway
from server.cyber.gateway.policy import MAX_RESPONSE_BYTES
from server.cyber.launch import gateway_token_digest

NOW = datetime.now(timezone.utc)
POD_IP = '10.1.2.3'


class _Store:
    """The part of the Cyber store the gateway uses, in memory."""

    def __init__(self):
        self.runs = {}
        self.requests = {}

    def add(self, hostname='app.example.com', **fields):
        # Each test has its own credential, as the database requires.
        token = uuid.uuid4().hex
        run = SimpleNamespace(
            id=uuid.uuid4(),
            org_id=uuid.uuid4(),
            domain_id=None,
            hostname=hostname,
            local_test=False,
            sandbox_id='sandbox-1',
            status='running',
            gateway_token_digest=gateway_token_digest(token),
            started_at=NOW,
            created_at=NOW,
            token=token,
        )
        vars(run).update(fields)
        self.runs[run.id] = run
        return run

    async def get_run_by_gateway_token(self, digest):
        return next(
            (r for r in self.runs.values() if r.gateway_token_digest == digest), None
        )

    async def get_run(self, org_id, run_id):
        return self.runs[run_id]

    async def ended_run_ids(self, run_ids):
        return {i for i in run_ids if self.runs[i].status != 'running'}

    async def add_run_requests(self, run_id, allowed, refused):
        self.requests[run_id] = (allowed, refused)


def _flow(
    run=None,
    *,
    method='GET',
    scheme='https',
    host=None,
    port=443,
    path='/',
    connection=None,
    peer=POD_IP,
    headers=None,
):
    """A request as mitmproxy hands it to the gateway."""
    headers = dict(headers or {})
    if run is not None:
        credential = base64.b64encode(f'{run.id}:{run.token}'.encode()).decode()
        headers['Proxy-Authorization'] = f'Basic {credential}'
    request = tutils.treq(
        method=method.encode(),
        scheme=scheme.encode(),
        host=host or (run.hostname if run else 'app.example.com'),
        port=port,
        path=path.encode(),
        headers=tuple((k.encode(), v.encode()) for k, v in headers.items()),
    )
    flow = (
        tflow.tflow(req=request)
        if connection is None
        else tflow.tflow(req=request, client_conn=connection)
    )
    flow.client_conn.peername = (peer, 50000)
    return flow


def _refusal(flow) -> str | None:
    return flow.response.headers.get(REFUSAL_HEADER) if flow.response else None


@pytest.fixture
def store() -> _Store:
    return _Store()


@pytest.fixture
def gateway(store) -> ScopeGateway:
    async def resolve(hostname):
        return ['203.0.113.7']

    async def pod_ip(sandbox_id):
        return POD_IP

    return ScopeGateway(store, resolve=resolve, pod_ip=pod_ip)


async def test_a_tests_read_of_its_own_host_passes_without_its_credential(
    gateway, store
):
    # Arrange
    flow = _flow(store.add())

    # Act
    await gateway.requestheaders(flow)

    # Assert
    assert flow.response is None
    assert 'Proxy-Authorization' not in flow.request.headers


@pytest.mark.parametrize(
    ('change', 'reason'),
    [
        ({'method': 'POST'}, 'method_not_allowed'),
        ({'host': 'cdn.example.net'}, 'host_out_of_scope'),
        ({'headers': {'Host': 'other.example.net'}}, 'host_out_of_scope'),
        ({'port': 8443}, 'port_not_allowed'),
        ({'headers': {'Upgrade': 'websocket'}}, 'protocol_not_allowed'),
        # Not from the pod of the test's sandbox.
        ({'peer': '10.9.9.9'}, 'sandbox_not_recognized'),
    ],
)
async def test_what_the_rules_do_not_allow_is_answered_with_a_refusal(
    gateway, store, change, reason
):
    # Arrange
    flow = _flow(store.add(), **change)

    # Act
    await gateway.requestheaders(flow)

    # Assert
    assert flow.response.status_code == 403
    assert _refusal(flow) == reason


async def test_a_connection_without_a_tests_credential_reaches_nothing(gateway, store):
    # Arrange
    run = store.add()
    anonymous = _flow()
    run.token = 'a-guessed-token'
    guessed = _flow(run)

    # Act
    await gateway.requestheaders(anonymous)
    await gateway.requestheaders(guessed)

    # Assert
    assert _refusal(anonymous) == 'credential_not_recognized'
    assert _refusal(guessed) == 'credential_not_recognized'


async def test_requests_inside_a_tunnel_are_read_and_held_to_the_same_rules(
    gateway, store
):
    # Arrange
    run = store.add()
    tunnel = _flow(run, method='CONNECT')
    await gateway.http_connect(tunnel)
    read = _flow(connection=tunnel.client_conn, path='/admin')
    write = _flow(connection=tunnel.client_conn, method='DELETE', path='/admin')

    # Act
    await gateway.requestheaders(read)
    await gateway.requestheaders(write)

    # Assert
    assert tunnel.response is None
    assert read.response is None
    assert _refusal(write) == 'method_not_allowed'


async def test_a_tunnel_to_any_other_host_is_refused(gateway, store):
    # Arrange
    tunnel = _flow(store.add(), method='CONNECT', host='cdn.example.net')

    # Act
    await gateway.http_connect(tunnel)

    # Assert
    assert _refusal(tunnel) == 'host_out_of_scope'


async def test_the_site_is_reached_at_the_address_the_gateway_checked(
    gateway, store, monkeypatch
):
    # Arrange
    # No real address is used: "public" is stood in for the documentation range.
    monkeypatch.setattr('ipaddress.IPv4Address.is_global', property(lambda self: True))
    flow = _flow(store.add())
    await gateway.requestheaders(flow)
    connecting = SimpleNamespace(
        client=flow.client_conn,
        server=SimpleNamespace(address=('app.example.com', 443), error=None, sni=None),
    )

    # Act
    await gateway.server_connect(connecting)

    # Assert
    assert connecting.server.address == ('203.0.113.7', 443)
    assert connecting.server.sni == 'app.example.com'
    assert connecting.server.error is None


async def test_a_name_that_points_inside_a_network_is_not_connected_to(gateway, store):
    # Arrange
    async def resolve(hostname):
        return ['10.0.0.8']

    gateway._resolve = resolve
    flow = _flow(store.add())
    await gateway.requestheaders(flow)
    connecting = SimpleNamespace(
        client=flow.client_conn,
        server=SimpleNamespace(address=('app.example.com', 443), error=None, sni=None),
    )

    # Act
    await gateway.server_connect(connecting)

    # Assert
    assert connecting.server.error == 'address_not_allowed'
    assert connecting.server.address == ('app.example.com', 443)


async def test_stopping_a_test_refuses_its_next_request_and_closes_its_open_ones(
    gateway, store
):
    # Arrange
    run = store.add()
    tunnel = _flow(run, method='CONNECT')
    await gateway.http_connect(tunnel)
    open_request = _flow(connection=tunnel.client_conn)
    await gateway.requestheaders(open_request)

    # Act
    run.status = 'stopped'
    await gateway._cut_off_ended_tests()
    after = _flow(connection=tunnel.client_conn)
    await gateway.requestheaders(after)

    # Assert
    assert _refusal(after) == 'test_ended'
    assert open_request.error is not None


async def test_requests_faster_than_the_tests_pace_are_told_to_wait(gateway, store):
    # Arrange
    run = store.add()

    # Act
    answers = []
    for _ in range(12):
        flow = _flow(run)
        await gateway.requestheaders(flow)
        answers.append(flow.response.status_code if flow.response else None)

    # Assert
    assert answers[:9] == [None] * 9
    assert answers[9:] == [429] * 3


async def test_an_answer_is_cut_at_the_size_a_page_can_have(gateway, store):
    # Arrange
    flow = _flow(store.add())
    await gateway.requestheaders(flow)
    flow.response = tutils.tresp()

    # Act
    gateway.responseheaders(flow)
    first = flow.response.stream(b'a' * (MAX_RESPONSE_BYTES - 10))
    rest = flow.response.stream(b'b' * 100)

    # Assert
    assert len(first) == MAX_RESPONSE_BYTES - 10
    assert rest == b'b' * 10


async def test_a_local_test_needs_no_pod_but_only_reaches_local_addresses(store):
    # Arrange
    async def resolve(hostname):
        return ['172.18.0.5']

    async def no_pod(sandbox_id):
        raise AssertionError('a local test has no pod to ask about')

    gateway = ScopeGateway(store, resolve=resolve, pod_ip=no_pod)
    flow = _flow(store.add('shop.test', local_test=True), scheme='http', port=80)
    await gateway.requestheaders(flow)
    connecting = SimpleNamespace(
        client=flow.client_conn,
        server=SimpleNamespace(address=('shop.test', 80), error=None, sni=None),
    )

    # Act
    await gateway.server_connect(connecting)

    # Assert
    assert flow.response is None
    assert connecting.server.address == ('172.18.0.5', 80)
