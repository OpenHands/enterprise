import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import user_auth as user_auth_module
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.saas_user_auth import SaasUserAuth
from storage.api_key_store import ApiKeyStore
from storage.org_member import OrgMember
from storage.role import Role

GATEWAY_CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'alias-a': 'upstream-a', 'alias-b': 'upstream-b'},
}
GATEWAY_KEY = 'sk-member-0123456789'


@pytest.fixture(autouse=True)
def customer_gateway_enabled(monkeypatch):
    """The deployment switch is on; flag-off tests delete it."""
    monkeypatch.setenv('CUSTOMER_GATEWAY_ENABLED', 'true')


@pytest.fixture
def gateway_org(session_maker, async_session_maker, create_org, create_user):
    """An org with an owner, an admin and a member."""
    org = create_org()
    ranks = {'owner': 10, 'admin': 20, 'member': 1000}
    people = {role: create_user(current_org_id=org.id).id for role in ranks}
    with session_maker() as session:
        roles = {r.name: r for r in session.execute(select(Role)).scalars()}
        for name, rank in ranks.items():
            roles.setdefault(name, Role(name=name, rank=rank))
            session.add(roles[name])
        session.flush()
        for role, user_id in people.items():
            session.add(
                OrgMember(
                    org_id=org.id,
                    user_id=user_id,
                    role_id=roles[role].id,
                    llm_api_key='k',
                    status='active',
                )
            )
        session.commit()
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)]
    )
    with (
        patch('storage.customer_gateway_store.a_session_maker', async_session_maker),
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt),
    ):
        yield SimpleNamespace(id=org.id, **people)


@pytest.fixture
def org(gateway_org, async_session_maker):
    """``gateway_org`` with real SaaS auth (sessions and API keys) on the test database."""
    with (
        patch.object(
            user_auth_module.server_config,
            'user_auth_class',
            'server.auth.saas_user_auth.SaasUserAuth',
        ),
        patch('server.auth.saas_user_auth.rate_limiter', None),
        patch('server.auth.saas_user_auth.a_session_maker', async_session_maker),
        patch('storage.api_key_store.a_session_maker', async_session_maker),
        patch('storage.org_member_store.a_session_maker', async_session_maker),
        patch('storage.role_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
    ):
        yield gateway_org


def signed_in(user_id) -> SaasUserAuth:
    return SaasUserAuth(
        user_id=str(user_id),
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        _active_user_validated=True,
    )


async def api_key(org, user_id, token_role) -> str:
    return await ApiKeyStore.get_instance().create_api_key(
        str(user_id), 'k', org_id=org.id, token_role=token_role
    )


class _FakeGateway(BaseHTTPRequestHandler):
    """Answers ``GET /v1/models``: 200 for ``GATEWAY_KEY`` or no key, 401 for any other.
    ``keys_seen`` records every key sent to it."""

    keys_seen: list[str]

    def do_GET(self) -> None:
        auth = self.headers.get('Authorization')
        if auth is not None:
            self.keys_seen.append(auth.removeprefix('Bearer '))
        accepted = auth is None or auth == f'Bearer {GATEWAY_KEY}'
        self.send_response(200 if accepted else 401)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def gateway_keys_seen() -> list[str]:
    """Every key ``fake_gateway`` received, in order."""
    return []


@pytest.fixture
def fake_gateway(monkeypatch, gateway_keys_seen) -> Iterator[str]:
    """The base_url of a local gateway; plain http on loopback is allowed for it."""
    monkeypatch.setenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY', 'true')
    handler = type('Gateway', (_FakeGateway,), {'keys_seen': gateway_keys_seen})
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/v1'
    finally:
        server.shutdown()
        server.server_close()
