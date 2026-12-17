"""The dedicated GitLab relay listener (OHE-4328): ``server.gitlab_relay.asgi:app``
and its launcher ``python -m server.gitlab_relay``."""

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi.routing import APIRoute

from server.routes import gitlab_relay

# Importing the standalone listener selects its server config. Keep that
# selection out of the pytest worker and subprocesses started by other tests.
with patch.dict(os.environ):
    from server.gitlab_relay import __main__ as launcher
    from server.gitlab_relay import asgi


def _client(app=None, base_url='https://relay.internal'):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app or asgi.create_app(), client=('10.20.30.40', 51000)
        ),
        base_url=base_url,
    )


def test_the_module_exposes_the_listener_app():
    assert asgi.app.title == 'OpenHands GitLab relay'


def test_only_health_and_the_relay_are_served():
    app = asgi.create_app()

    paths = sorted(
        (route.path, tuple(sorted(route.methods)))
        for route in app.router.routes
        if isinstance(route, APIRoute)
    )

    assert paths == [
        ('/api/git-relay/gitlab/{relay_path:path}', ('GET', 'POST')),
        ('/health', ('GET',)),
    ]
    assert app.openapi_url is None
    assert app.docs_url is None
    assert app.redoc_url is None


@pytest.mark.parametrize('enabled', ['true', 'false'])
async def test_health_answers_whether_or_not_the_relay_is_on(monkeypatch, enabled):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', enabled)
    async with _client() as client:
        response = await client.get(asgi.HEALTH_PATH)

    assert response.status_code == 200
    assert response.text == 'OK'


@pytest.mark.parametrize(
    'path', ['/', '/api/v1/users/me', '/openapi.json', '/docs', '/ready', '/alive']
)
async def test_nothing_else_is_served(path):
    async with _client() as client:
        response = await client.get(path)

    assert response.status_code == 404


async def test_the_relay_is_off_by_default(monkeypatch):
    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    with patch.object(
        gitlab_relay, 'GitLabRelayLeaseStore', new=Mock(get_active=AsyncMock())
    ) as store:
        async with _client() as client:
            response = await client.get(
                '/api/git-relay/gitlab/p/1/g/p.git/info/refs',
                params={'service': 'git-upload-pack'},
            )

    assert response.status_code == 404
    store.get_active.assert_not_awaited()


async def test_health_needs_this_listeners_tls_too():
    async with _client(base_url='http://relay.internal') as client:
        response = await client.get(asgi.HEALTH_PATH)

    assert response.status_code == 421


async def test_a_forwarded_request_is_refused_on_every_path():
    async with _client() as client:
        response = await client.get(
            asgi.HEALTH_PATH, headers={'X-Forwarded-For': '10.0.0.1'}
        )

    assert response.status_code == 403


async def test_admitted_requests_are_marked_for_the_relay():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope)

    guard = asgi.DirectTLSListenerGuard(inner)
    await guard(
        {'type': 'http', 'scheme': 'https', 'headers': [(b'host', b'relay')]},
        AsyncMock(),
        AsyncMock(),
    )

    assert seen[0][gitlab_relay.RELAY_LISTENER_SCOPE_KEY] is True


async def test_a_websocket_is_closed_without_reaching_the_app():
    inner = AsyncMock()
    send = AsyncMock()

    await asgi.DirectTLSListenerGuard(inner)(
        {'type': 'websocket', 'scheme': 'wss', 'headers': []}, AsyncMock(), send
    )

    inner.assert_not_awaited()
    send.assert_awaited_once_with({'type': 'websocket.close', 'code': 1008})


async def test_lifespan_scopes_pass_through_the_guard():
    inner = AsyncMock()
    scope = {'type': 'lifespan'}

    await asgi.DirectTLSListenerGuard(inner)(scope, 'receive', 'send')

    inner.assert_awaited_once_with(scope, 'receive', 'send')


async def test_the_lifespan_loads_the_enterprise_config_and_closes_what_it_used():
    db_session = SimpleNamespace(close=AsyncMock())
    with (
        patch(
            'openhands.app_server.config.get_global_config',
            return_value=SimpleNamespace(db_session=db_session),
        ) as get_config,
        patch.object(gitlab_relay, 'aclose_upstream_client', new=AsyncMock()) as close,
    ):
        async with asgi._lifespan(asgi.create_app()):
            get_config.assert_called_once_with()
            close.assert_not_awaited()

    close.assert_awaited_once_with()
    db_session.close.assert_awaited_once_with()


async def test_a_config_that_does_not_load_fails_startup():
    with patch(
        'openhands.app_server.config.get_global_config',
        side_effect=RuntimeError('bad config'),
    ):
        with pytest.raises(RuntimeError):
            async with asgi._lifespan(asgi.create_app()):
                pass


async def test_the_upstream_client_is_closed_and_forgotten(monkeypatch):
    client = Mock(aclose=AsyncMock())
    monkeypatch.setattr(gitlab_relay, '_upstream_client', client)

    await gitlab_relay.aclose_upstream_client()
    await gitlab_relay.aclose_upstream_client()

    client.aclose.assert_awaited_once_with()
    assert gitlab_relay._upstream_client is None


# --- python -m server.gitlab_relay -------------------------------------------


@pytest.fixture
def tls_files(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_TLS_CERT_FILE', '/etc/relay-tls/tls.crt')
    monkeypatch.setenv('GITLAB_RELAY_TLS_KEY_FILE', '/etc/relay-tls/tls.key')
    monkeypatch.delenv('GITLAB_RELAY_LISTEN_HOST', raising=False)
    monkeypatch.delenv('GITLAB_RELAY_LISTEN_PORT', raising=False)


def test_the_launcher_serves_tls_with_proxy_headers_off(tls_files):
    options = launcher.uvicorn_options()

    assert options == {
        'host': '0.0.0.0',
        'port': 8443,
        'ssl_certfile': '/etc/relay-tls/tls.crt',
        'ssl_keyfile': '/etc/relay-tls/tls.key',
        'proxy_headers': False,
        'forwarded_allow_ips': '',
        'server_header': False,
        'ws': 'none',
        'lifespan': 'on',
    }


def test_the_launcher_takes_its_address_from_the_environment(tls_files, monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_LISTEN_HOST', '127.0.0.1')
    monkeypatch.setenv('GITLAB_RELAY_LISTEN_PORT', '9443')

    options = launcher.uvicorn_options()

    assert (options['host'], options['port']) == ('127.0.0.1', 9443)


@pytest.mark.parametrize(
    'missing', ['GITLAB_RELAY_TLS_CERT_FILE', 'GITLAB_RELAY_TLS_KEY_FILE']
)
def test_the_launcher_refuses_to_serve_without_tls(tls_files, monkeypatch, missing):
    monkeypatch.delenv(missing)

    with pytest.raises(launcher.RelayListenerConfigError):
        launcher.uvicorn_options()


@pytest.mark.parametrize('port', ['0', '65536', 'https'])
def test_the_launcher_refuses_a_bad_port(tls_files, monkeypatch, port):
    monkeypatch.setenv('GITLAB_RELAY_LISTEN_PORT', port)

    with pytest.raises(launcher.RelayListenerConfigError):
        launcher.uvicorn_options()


def test_main_runs_the_listener_app(tls_files):
    with patch('uvicorn.run') as run:
        assert launcher.main() == 0

    run.assert_called_once_with(
        'server.gitlab_relay.asgi:app', **launcher.uvicorn_options()
    )


def test_main_exits_without_serving_when_misconfigured(monkeypatch):
    monkeypatch.delenv('GITLAB_RELAY_TLS_CERT_FILE', raising=False)
    with patch('uvicorn.run') as run:
        assert launcher.main() == 2

    run.assert_not_called()
