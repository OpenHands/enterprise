"""Pilot check for the gateway_config migration (milestone 1, task 1.7).

1. An org whose gateway was set up in customer_gateway_org_config keeps serving through
   the upgrade. A token minted before migration 242 runs is accepted after it. The
   request reaches the customer's gateway with the URL, credential header and model
   that the legacy profile specified.
2. With the deployment switch off, no hook opens a database session or reads the
   sandbox.

Real Postgres, migration, store, registry, relay and authorizer. Only the sandbox
runtime lookup and the customer's gateway (an httpx MockTransport) are stubbed.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from openhands.app_server.utils import customer_gateway_hooks
from openhands.sdk import LLM
from server.customer_gateway import service
from server.customer_gateway.relay import InferenceRelay, RelayConfig
from server.customer_gateway.tokens import mint_inference_token
from storage.customer_gateway import CustomerGatewayOrgConfig
from storage.customer_gateway_store import CustomerGatewayStore
from storage.org_member import OrgMember
from storage.role import Role
from tests import postgres_testdb

from .test_customer_gateway_units import (
    JWT,
    MANAGED_ENV,
    ON_ENV,
    _request,
    remote_runtime,  # noqa: F401
)

KEY = 'sk-pilot-member-0123456789'
LEGACY_PROFILE = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'deepseek': 'deepseek/chat'},
    'credential_header': 'X-Api-Key',
    'default_alias': 'deepseek',
}
ENABLED_SINCE = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def pilot_org(session_maker, async_session_maker, create_org, create_user, monkeypatch):
    for k, v in ON_ENV.items():
        monkeypatch.setenv(k, v)
    org_id, user_id = create_org().id, uuid4()
    with session_maker() as s:
        role = Role(name=f'member-{uuid4().hex[:8]}', rank=3)
        s.add(role)
        s.flush()
        create_user(id=user_id, current_org_id=org_id)
        s.add(
            OrgMember(
                org_id=org_id,
                user_id=user_id,
                role_id=role.id,
                llm_api_key='k',
                status='active',
            )
        )
        s.add(
            CustomerGatewayOrgConfig(
                org_id=org_id,
                gateway_id='gw-pilot',
                enabled=True,
                profile=LEGACY_PROFILE,
                updated_by='op',
                enabled_since=ENABLED_SINCE,
            )
        )
        s.commit()
    with (
        patch('storage.customer_gateway_store.a_session_maker', async_session_maker),
        patch.object(service, '_jwt', return_value=JWT),
    ):
        yield org_id, user_id


def _rerun_242(test_database):
    for direction, rev in (('downgrade', '241'), ('upgrade', 'head')):
        postgres_testdb.run_alembic(
            test_database.server, test_database.name, direction, rev
        )


def _relay_app(upstream_seen):
    def upstream(req):
        upstream_seen.append(req)
        return httpx.Response(
            200,
            stream=httpx.ByteStream(b'{"ok":true}'),
            headers={'content-type': 'application/json'},
        )

    relay = InferenceRelay(
        RelayConfig(),
        service.authorize_inference,
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
    )
    app = FastAPI()
    for r in relay.routes():
        app.add_route(r.path, r.endpoint, methods=list(r.methods))
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://app'
    )


@pytest.mark.usefixtures('remote_runtime')
async def test_migrated_pilot_org_serves_across_the_migration(pilot_org, test_database):
    org_id, user_id = pilot_org
    await CustomerGatewayStore.set_member_credential(
        org_id, user_id, KEY, ['deepseek'], 'op'
    )
    sandbox = SimpleNamespace(
        id='sb-pilot',
        created_by_user_id=str(user_id),
        credential_org_id=org_id,
        status=service.SandboxStatus.RUNNING,
        created_at=ENABLED_SINCE + timedelta(hours=1),
    )
    token = mint_inference_token(
        JWT,
        user_id=str(user_id),
        org_id=str(org_id),
        sandbox_id=sandbox.id,
        gateway_id='gw-pilot',
        policy_version=await CustomerGatewayStore.current_policy_version(
            org_id, user_id
        ),
        ttl=timedelta(minutes=5),
    )

    _rerun_242(test_database)

    seen: list[httpx.Request] = []
    with patch.object(service, 'get_sandbox', AsyncMock(return_value=sandbox)):
        async with _relay_app(seen) as c:
            r = await c.post(
                '/v1/chat/completions',
                headers={'Authorization': f'Bearer {token}'},
                json={'model': 'deepseek', 'messages': []},
            )
            models = await c.get(
                '/v1/models', headers={'Authorization': f'Bearer {token}'}
            )
        bound = await customer_gateway_hooks.bind_profile_llm(
            LLM(model='litellm_proxy/deepseek', usage_id='agent'), sandbox
        )

    assert r.status_code == 200, r.text
    [sent] = seen
    assert str(sent.url) == 'https://gw.customer.example/v1/chat/completions'
    assert sent.headers['x-api-key'] == KEY
    assert 'authorization' not in sent.headers
    assert json.loads(sent.content)['model'] == 'deepseek/chat'
    assert [m['id'] for m in models.json()['data']] == ['deepseek']
    assert (bound.model, bound.base_url) == (
        'openai/deepseek',
        ON_ENV['CUSTOMER_GATEWAY_RELAY_URL'],
    )


async def test_switch_off_hooks_touch_no_database(monkeypatch):
    monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED', raising=False)
    no_db = Mock(side_effect=AssertionError('database touched while the relay is off'))
    org: UUID = uuid4()
    unreadable_sandbox = Mock(spec=[])
    req = _request()
    llm = req.agent.llm
    with (
        patch('storage.customer_gateway_store.a_session_maker', no_db),
        patch.object(service, 'get_sandbox', no_db),
        patch('openhands.app_server.sandbox.session_auth.validate_session_key', no_db),
    ):
        hooks = customer_gateway_hooks
        assert hooks.deployment_switch_on() is False
        assert await hooks.gateway_enabled_for_org(org) is False
        assert await hooks.bind_start_request(req, unreadable_sandbox, 'gui') is req
        assert await hooks.bind_profile_llm(llm, unreadable_sandbox) is llm
        assert await hooks.select_launch_default_llm(llm, org, 'u', 'gui') is None
        env = dict(MANAGED_ENV)
        assert await hooks.sandbox_environment(org, env) == MANAGED_ENV
        assert await hooks.assert_resume_allowed(org, ENABLED_SINCE) is None
        payload = {'org_id': str(org)}
        assert await hooks.sanitize_sandbox_user_export(payload, 'key') is payload
        with pytest.raises(service.CustomerGatewayDenied, match='relay_disabled'):
            await service.authorize_inference(Mock(spec=[]))
    no_db.assert_not_called()
