import contextlib
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.sandbox.sandbox_jwt import mint_agent_token
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.sandbox.sandbox_store import hash_session_api_key
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import user_auth as user_auth_module
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.saas_user_auth import SaasUserAuth
from storage.api_key_store import ApiKeyStore
from storage.org_member import OrgMember
from storage.role import Role
from tests.jwt_support import make_jwt_service

GATEWAY_CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'alias-a': 'upstream-a', 'alias-b': 'upstream-b'},
}
GATEWAY_KEY = 'sk-member-0123456789'
AGENT_SANDBOX_ID = 'sbx-agent'
AGENT_SESSION_KEY = 'session-key-1'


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
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.audit_event_store.a_session_maker', async_session_maker),
        patch('server.services.audit_service.a_session_maker', async_session_maker),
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


@contextlib.contextmanager
def running_sandbox(org, level):
    """An admin's running sandbox, for the real agent token checks. Yields the agent
    token it holds as ``OPENHANDS_API_KEY``."""
    record = SandboxRecord(
        id=AGENT_SANDBOX_ID,
        created_by_user_id=str(org.admin),
        credential_org_id=org.id,
        sandbox_permission_level=level,
        session_api_key_hash=hash_session_api_key(AGENT_SESSION_KEY),
    )

    class _Sandboxes:
        async def get_sandbox_record(self, sandbox_id):
            return record if sandbox_id == record.id else None

    @contextlib.asynccontextmanager
    async def sandboxes(state, request=None):
        yield _Sandboxes()

    @contextlib.asynccontextmanager
    async def jwt(state, request=None):
        yield make_jwt_service()

    with (
        patch(
            'openhands.app_server.sandbox.session_auth.get_sandbox_service', sandboxes
        ),
        patch('openhands.app_server.sandbox.session_auth.get_jwt_service', jwt),
    ):
        yield mint_agent_token(
            make_jwt_service(),
            sandbox_id=AGENT_SANDBOX_ID,
            user_id=str(org.admin),
            org_id=str(org.id),
            level=level,
            session_api_key=AGENT_SESSION_KEY,
        )


class _FakeGateway(BaseHTTPRequestHandler):
    """Answers ``GET /v1/models``: 200 for ``GATEWAY_KEY``, 401 for any other key or
    none (with ``open_models``, 200 to anything). ``keys_seen`` records every key."""

    keys_seen: list[str]
    open_models = False

    def do_GET(self) -> None:
        auth = self.headers.get('Authorization')
        if auth is not None:
            self.keys_seen.append(auth.removeprefix('Bearer '))
        accepted = self.open_models or auth == f'Bearer {GATEWAY_KEY}'
        self.send_response(200 if accepted else 401)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def gateway_keys_seen() -> list[str]:
    """Every key ``fake_gateway`` received, in order."""
    return []


@contextlib.contextmanager
def _serving(keys_seen: list[str], *, open_models: bool) -> Iterator[str]:
    handler = type(
        'Gateway',
        (_FakeGateway,),
        {'keys_seen': keys_seen, 'open_models': open_models},
    )
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f'http://127.0.0.1:{server.server_address[1]}/v1'
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def fake_gateway(monkeypatch, gateway_keys_seen) -> Iterator[str]:
    """The base_url of a local gateway; plain http on loopback is allowed for it."""
    monkeypatch.setenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY', 'true')
    with _serving(gateway_keys_seen, open_models=False) as url:
        yield url


@pytest.fixture
def open_models_gateway(monkeypatch, gateway_keys_seen) -> Iterator[str]:
    """Like ``fake_gateway``, but on another port and ``/models`` needs no key."""
    monkeypatch.setenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY', 'true')
    with _serving(gateway_keys_seen, open_models=True) as url:
        yield url
