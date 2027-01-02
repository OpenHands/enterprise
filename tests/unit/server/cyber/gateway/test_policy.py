"""The scope gateway's rules (``server.cyber.gateway.policy``)."""

import base64
import uuid

import pytest

from server.cyber.gateway.policy import (
    RateLimit,
    Refusal,
    Scope,
    decide_addresses,
    decide_request,
    decide_tunnel,
    parse_credential,
)

# Fixed, because it is part of a test's name and every test worker must
# collect the same names.
RUN_ID = uuid.UUID('45d9704d-2650-45c1-8623-b90a49bebcdf')
SCOPE = Scope(RUN_ID, 'app.example.com')
LOCAL = Scope(RUN_ID, 'shop.test', local_test=True)


def _basic(value: str) -> str:
    return f'Basic {base64.b64encode(value.encode()).decode()}'


def _request(**changes):
    request = {
        'scheme': 'https',
        'host': 'app.example.com',
        'port': 443,
        'method': 'GET',
    }
    return decide_request(SCOPE, **{**request, **changes})


def test_a_test_reads_its_own_hostname():
    # Act
    https = _request()
    http = _request(scheme='http', port=80, method='HEAD', host='APP.example.com.')

    # Assert
    assert https is None
    assert http is None


@pytest.mark.parametrize(
    'host',
    [
        'example.com',
        'www.app.example.com',
        'app.example.com.attacker.example',
        'cdn.example.net',
        '203.0.113.7',
    ],
)
def test_every_other_host_is_out_of_scope(host):
    # Act
    request = _request(host=host)
    tunnel = decide_tunnel(SCOPE, host, 443)

    # Assert
    assert request is Refusal.HOST
    assert tunnel is Refusal.HOST


@pytest.mark.parametrize('method', ['POST', 'PUT', 'PATCH', 'DELETE', 'TRACE', 'post'])
def test_a_request_that_could_change_something_is_refused(method):
    # Act
    decision = _request(method=method)

    # Assert
    assert decision is Refusal.METHOD


def test_only_the_webs_own_ports_are_reached():
    # Act
    other_port = _request(port=8443)
    plain_on_443 = _request(scheme='http', port=443)
    tunnel_to_ssh = decide_tunnel(SCOPE, 'app.example.com', 22)

    # Assert
    assert other_port is Refusal.PORT
    assert plain_on_443 is Refusal.PORT
    assert tunnel_to_ssh is Refusal.PORT


def test_switching_to_another_protocol_is_not_a_read():
    # Act
    decision = _request(is_upgrade=True)

    # Assert
    assert decision is Refusal.PROTOCOL


@pytest.mark.parametrize(
    ('scope', 'addresses', 'refusal'),
    [
        # Synthetic public addresses; nothing is contacted.
        (SCOPE, ['198.18.0.0'], Refusal.ADDRESS),
        (SCOPE, ['10.0.0.8'], Refusal.ADDRESS),
        (SCOPE, ['127.0.0.1'], Refusal.ADDRESS),
        (SCOPE, ['169.254.169.254'], Refusal.ADDRESS),
        (SCOPE, [], Refusal.ADDRESS),
        (LOCAL, ['172.18.0.5'], None),
        (LOCAL, ['172.18.0.5', '203.0.113.7'], Refusal.ADDRESS),
    ],
)
def test_a_name_must_point_where_its_kind_of_test_may_go(scope, addresses, refusal):
    # Act
    decision = decide_addresses(scope, addresses)

    # Assert
    assert decision is refusal


def test_a_real_site_at_a_public_address_is_reached(monkeypatch):
    # Arrange
    # No real address is used in a test: the check for "public" is stood in.
    monkeypatch.setattr('ipaddress.IPv4Address.is_global', property(lambda self: True))

    # Act
    decision = decide_addresses(SCOPE, ['203.0.113.7'])

    # Assert
    assert decision is None


def test_the_credential_names_the_test_and_carries_its_token():
    # Act
    credential = parse_credential(_basic(f'{RUN_ID}:token-1'))

    # Assert
    assert credential == (RUN_ID, 'token-1')


@pytest.mark.parametrize(
    'header',
    [
        None,
        '',
        'Bearer token-1',
        'Basic not-base64!',
        _basic('not-a-uuid:token-1'),
        _basic(f'{RUN_ID}:'),
    ],
)
def test_anything_else_is_not_a_credential(header):
    # Act
    credential = parse_credential(header)

    # Assert
    assert credential is None


def test_requests_are_held_to_the_tests_pace():
    # Arrange
    limit = RateLimit(rate=2.0, burst=3)

    # Act
    burst = [limit.allow(now=100.0) for _ in range(4)]
    after_a_second = [limit.allow(now=101.0) for _ in range(3)]

    # Assert
    assert burst == [True, True, True, False]
    assert after_a_second == [True, True, False]
