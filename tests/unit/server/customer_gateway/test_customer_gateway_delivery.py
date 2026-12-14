"""The bind hooks act on the driver's delivery, found through get_gateway (DB-free);
the "is the gateway on" checks read the row alone, whatever its kind or delivery.

Only relay delivery has a driver today. ``_DirectDriver`` stands in for the first
direct-delivered one, so the refusal path runs through the real registry and hooks.
"""

import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from openhands.app_server.utils import customer_gateway_hooks
from openhands.sdk import LLM
from server.customer_gateway import service
from server.llm_gateway import registry
from server.llm_gateway.contract import Delivery
from server.llm_gateway.openai_compatible import OpenAICompatibleGatewayClient
from storage.customer_gateway_store import CustomerGatewayDenied, OrgGateway

from .test_customer_gateway_units import (
    JWT,
    MANAGED_ENV,
    ON_ENV,
    _mint,
    _request,
    _sandbox,
    remote_runtime,  # noqa: F401
)

RAW = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'claude-sonnet': 'anthropic/claude-sonnet', 'deepseek': 'ds/chat'},
}


class _DirectDriver(OpenAICompatibleGatewayClient):
    kind = 'direct_test'
    delivery: Delivery = 'direct'


def _stored(org, kind):
    return OrgGateway(org, 'gw', RAW, datetime(2026, 11, 14, tzinfo=UTC), kind=kind)


@pytest.fixture
def on(monkeypatch):
    for k, v in ON_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setitem(registry.DRIVERS, _DirectDriver.kind, _DirectDriver)


def _store_returns(stored):
    return patch.object(
        service.CustomerGatewayStore,
        'get_enabled_org_gateway',
        AsyncMock(return_value=stored),
    )


@pytest.mark.usefixtures('on', 'remote_runtime')
async def test_relay_delivery_binds_to_the_relay():
    sb = _sandbox()
    with (
        _store_returns(_stored(sb.credential_org_id, 'openai_compatible')),
        patch.object(
            service.CustomerGatewayStore,
            'current_policy_version',
            AsyncMock(return_value=1),
        ),
        patch.object(service, '_jwt', return_value=JWT),
    ):
        bound = await customer_gateway_hooks.bind_profile_llm(
            LLM(model='litellm_proxy/deepseek', usage_id='switched'), sb
        )
    assert (bound.model, bound.base_url) == (
        'openai/deepseek',
        ON_ENV['CUSTOMER_GATEWAY_RELAY_URL'],
    )


@pytest.mark.usefixtures('on', 'remote_runtime')
@pytest.mark.parametrize(
    'kind, raw, refusal',
    [
        (_DirectDriver.kind, RAW, "'direct'"),
        ('not_a_known_kind', RAW, 'misconfigured'),
        (
            'openai_compatible',
            {**RAW, 'base_url': 'ftp://gw.example/v1'},
            'misconfigured',
        ),
    ],
    ids=['direct-delivery', 'unknown-kind', 'invalid-config'],
)
async def test_hooks_refuse_a_gateway_they_cannot_bind(kind, raw, refusal):
    sb = _sandbox()
    org = sb.credential_org_id
    stored = OrgGateway(org, 'gw', raw, datetime(2026, 11, 14, tzinfo=UTC), kind=kind)
    with _store_returns(stored):
        for call in (
            lambda: service.bind_start_request(_request(), sb, 'gui'),
            lambda: service.bind_profile_llm(LLM(model='deepseek', usage_id='x'), sb),
            lambda: service.sandbox_env_overrides(org, dict(MANAGED_ENV)),
        ):
            with pytest.raises(service.CustomerGatewayLaunchError, match=refusal):
                await call()
        with pytest.raises(HTTPException) as refused:
            await customer_gateway_hooks.select_launch_default_llm(
                LLM(model='deepseek', usage_id='x'), org, sb.created_by_user_id, 'gui'
            )
    assert refused.value.status_code == 409
    assert re.search(refusal, refused.value.detail)


@pytest.mark.usefixtures('on')
@pytest.mark.parametrize('kind', [_DirectDriver.kind, 'not_a_known_kind'])
async def test_gateway_on_checks_read_the_row_whatever_its_driver(kind):
    sb = _sandbox()
    org = sb.credential_org_id
    payload = {'org_id': str(org), 'llm_api_key': 'sk-managed-canary'}
    with _store_returns(_stored(org, kind)):
        assert await customer_gateway_hooks.gateway_enabled_for_org(org) is True
        exported = await service.sanitize_sandbox_user_export(payload, sb)
        await service.assert_resume_allowed(org, sb.created_at)
        with pytest.raises(service.CustomerGatewayLaunchError, match='predates'):
            await service.assert_resume_allowed(org, datetime(2026, 11, 1, tzinfo=UTC))
    assert exported['llm_api_key'] == service.UNSUPPORTED_EXPORT_PLACEHOLDER


@pytest.mark.usefixtures('on')
async def test_relay_refuses_a_gateway_it_does_not_deliver():
    sb = _sandbox()
    token = _mint(user_id=sb.created_by_user_id, org_id=str(sb.credential_org_id))
    request = Request(
        {
            'type': 'http',
            'headers': [(b'authorization', f'Bearer {token}'.encode())],
        }
    )
    with (
        _store_returns(_stored(sb.credential_org_id, _DirectDriver.kind)),
        patch.object(service, '_jwt', return_value=JWT),
        pytest.raises(CustomerGatewayDenied, match='gateway_not_relayed'),
    ):
        await service.authorize_inference(request)
