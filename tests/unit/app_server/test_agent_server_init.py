"""Tests for signed init, against the pinned agent server's own auth check."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from pydantic import SecretStr

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import get_config
from openhands.agent_server.env_parser import from_env
from openhands.agent_server.init_router import InitRequest, check_init_api_key
from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox import agent_server_init
from openhands.app_server.sandbox.agent_server_init import (
    init_signing_keys,
    post_init,
)
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey

SECRET = 'the-app-secret'
OLD_SECRET = 'the-app-secret-before-a-rotation'
URL = 'http://agent-server'
BODY = {'session_api_keys': ['session-key']}


def _jwt_service(secret: str = SECRET, *fallbacks: str, **fallback) -> JwtService:
    return JwtService(
        keys=[
            EncryptionKey(id='current', key=SecretStr(secret)),
            *(
                EncryptionKey(
                    id=f'fallback-{i}', key=SecretStr(old), active=False, **fallback
                )
                for i, old in enumerate(fallbacks)
            ),
        ]
    )


def _template_env(secret: str = SECRET) -> dict[str, str]:
    return init_signing_keys(_jwt_service(secret))[0].template_env()


@pytest.fixture
def agent_server(monkeypatch):
    """Boot a dormant agent server from env. Returns a client and what it accepted."""

    def _boot(env: dict[str, str]) -> SimpleNamespace:
        with monkeypatch.context() as patched:
            for name in ('SESSION_API_KEY', 'OH_SESSION_API_KEYS_0', 'OH_SECRET_KEY'):
                patched.delenv(name, raising=False)
            for name, value in env.items():
                patched.setenv(name, value)
            config = from_env(Config, 'OH')
        app = FastAPI()
        add_domain_error_handler(app)
        app.dependency_overrides[get_config] = lambda: config
        accepted: list[InitRequest] = []

        @app.post('/api/init', dependencies=[Depends(check_init_api_key)])
        async def _init(request: InitRequest):
            accepted.append(request)
            return {'state': 'ready'}

        return SimpleNamespace(
            client=httpx.AsyncClient(transport=httpx.ASGITransport(app)),
            accepted=accepted,
        )

    return _boot


@pytest.mark.asyncio
async def test_a_template_with_the_public_key_accepts_the_app(agent_server):
    server = agent_server(_template_env())

    response = await post_init(server.client, URL, BODY, _jwt_service())

    assert response.status_code == 200
    assert [r.session_api_keys for r in server.accepted] == [['session-key']]


@pytest.mark.asyncio
async def test_a_template_of_another_install_rejects_the_app(agent_server):
    server = agent_server(_template_env('another-install'))

    response = await post_init(server.client, URL, BODY, _jwt_service())

    assert response.status_code == 401
    assert server.accepted == []


@pytest.mark.asyncio
async def test_a_template_from_before_a_secret_rotation_still_works(agent_server):
    server = agent_server(_template_env(OLD_SECRET))

    response = await post_init(
        server.client, URL, BODY, _jwt_service(SECRET, OLD_SECRET)
    )

    assert response.status_code == 200
    assert len(server.accepted) == 1


@pytest.mark.asyncio
async def test_a_recovery_secret_does_not_sign(agent_server):
    """It is kept only to decrypt, because it may have leaked."""
    server = agent_server(_template_env(OLD_SECRET))

    response = await post_init(
        server.client,
        URL,
        BODY,
        _jwt_service(SECRET, OLD_SECRET, verify_signatures=False),
    )

    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'template_env',
    [{'OH_SECRET_KEY': 'static-key'}, _template_env()],
    ids=['template built with the key', 'template rebuilt with the public key'],
)
async def test_a_configured_init_key_covers_old_and_rebuilt_templates(
    agent_server, template_env
):
    server = agent_server(template_env)

    response = await post_init(
        server.client, URL, BODY, _jwt_service(), init_api_key='static-key'
    )

    assert response.status_code == 200
    assert len(server.accepted) == 1


@pytest.mark.asyncio
async def test_a_template_that_anyone_can_initialize_is_refused(agent_server):
    server = agent_server({})

    with pytest.raises(SandboxError, match='without a credential'):
        await post_init(server.client, URL, BODY, _jwt_service())

    assert server.accepted == []


def test_the_key_never_changes():
    """A changed key would lock the app out of every template already built."""
    env = _template_env()

    assert json.loads(env.pop('OH_AUTH_PUBLIC_KEYS_0_PUBLIC_KEY')) == {
        'kty': 'OKP',
        'crv': 'Ed25519',
        'x': 'GFAZ-UQrYVVIIRfFuXjPVNTSHuzk1-NTcI_jKfZBW0g',
    }
    assert env == {
        'OH_AUTH_PUBLIC_KEYS_0_KID': '3ae746e85e1d491a',
        'OH_AUTH_PUBLIC_KEYS_0_ISSUER': 'openhands',
        'OH_AUTH_PUBLIC_KEYS_0_AUDIENCE': 'openhands:dormant-agent-server',
        'OH_AUTH_PUBLIC_KEYS_0_SCOPES': '["init"]',
    }


def test_the_command_prints_only_the_template_settings(monkeypatch, capsys):
    injector = SimpleNamespace(get_jwt_service=_jwt_service)
    monkeypatch.setattr(
        'openhands.app_server.config.get_global_config',
        lambda: SimpleNamespace(jwt=injector),
    )

    assert agent_server_init.main() == 0

    printed = dict(line.split('=', 1) for line in capsys.readouterr().out.splitlines())
    assert printed == _template_env()


def test_derived_keys_start_with_the_newest():
    old = EncryptionKey(
        id='old', key=SecretStr('old'), created_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    new = EncryptionKey(
        id='new', key=SecretStr('new'), created_at=datetime(2026, 2, 1, tzinfo=UTC)
    )

    derived = JwtService(keys=[old, new]).derive_keys(b'purpose')

    assert derived[0] == JwtService(keys=[new]).derive_keys(b'purpose')[0]
    assert derived[1] == JwtService(keys=[old]).derive_keys(b'purpose')[0]
    assert derived[0] != JwtService(keys=[new]).derive_keys(b'another purpose')[0]
