"""Contract, generic OpenAI-compatible driver and get_gateway (no database: the store
boundary is stubbed; gateway_config storage is covered in tests/unit/storage)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest

from server.llm_gateway import registry
from server.llm_gateway.contract import (
    CallContext,
    GatewayClient,
    GatewayConfigError,
    GatewayModel,
    MemberCredentialMissing,
    SupportsCatalogue,
)
from server.llm_gateway.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleGatewayClient,
    parse_config,
)
from storage.customer_gateway_store import (
    CustomerGatewayDenied,
    CustomerGatewayStore,
    MemberResolution,
    OrgGateway,
)

ORG, USER = uuid4(), uuid4()
KEY = 'sk-member-0123456789'
RAW = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'sonnet': 'anthropic/sonnet', 'deepseek': 'deepseek/chat'},
}
RES = MemberResolution(KEY, 'fp', 1, 1, frozenset({'deepseek'}))
ENABLED_SINCE = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _driver(raw=RAW, allow_http=False):
    return OpenAICompatibleGatewayClient(
        org_id=ORG,
        gateway_id='gw',
        enabled_since=ENABLED_SINCE,
        raw_config=raw,
        allow_http=allow_http,
    )


async def _resolve(driver, model, credential=RES):
    return await driver.resolve_call_target(
        member_id=USER, org_id=ORG, model=model, ctx=CallContext('rid', credential)
    )


def _switch(monkeypatch, on: bool):
    if not on:
        monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED', raising=False)
        return
    monkeypatch.setenv('CUSTOMER_GATEWAY_ENABLED', 'true')
    monkeypatch.setenv(
        'CUSTOMER_GATEWAY_RELAY_URL', 'https://app/api/customer-gateway/v1'
    )
    monkeypatch.setenv(
        'CUSTOMER_GATEWAY_TOKEN_URL', 'https://app/api/customer-gateway/token'
    )


def test_driver_satisfies_the_contract():
    driver = _driver()
    assert isinstance(driver, GatewayClient)
    assert isinstance(driver, SupportsCatalogue)
    assert driver.delivery == 'relay'
    assert driver.config_schema() is OpenAICompatibleConfig


async def test_call_target_built_from_config_and_member_key():
    target = await _resolve(_driver(), 'deepseek')
    assert target.url == 'https://gw.customer.example/v1/chat/completions'
    assert target.upstream_model == 'deepseek/chat'
    assert target.headers == {'Authorization': f'Bearer {KEY}'}
    assert target.credential == KEY
    assert target.capabilities == {'stream', 'tools'}
    assert KEY not in repr(target)


async def test_custom_credential_header_carries_the_raw_key():
    driver = _driver({**RAW, 'credential_header': 'X-Api-Key'})
    assert (await _resolve(driver, 'deepseek')).headers == {'x-api-key': KEY}


async def test_model_outside_catalog_denied_before_any_credential_is_needed():
    with pytest.raises(CustomerGatewayDenied, match='model_not_in_catalog'):
        await _resolve(_driver(), 'gpt-unknown', credential=None)


async def test_catalog_model_not_granted_to_member_denied():
    with pytest.raises(CustomerGatewayDenied, match='model_not_permitted'):
        await _resolve(_driver(), 'sonnet')


async def test_missing_member_credential_never_falls_back():
    with pytest.raises(MemberCredentialMissing) as exc:
        await _resolve(_driver(), 'deepseek', credential=None)
    assert exc.value.reason == 'no_credential'


async def test_catalogue_is_the_configured_catalog_narrowed_to_grants():
    driver = _driver()
    assert await driver.list_catalogue(CallContext('rid', RES)) == [
        GatewayModel(id='deepseek', upstream_name='deepseek/chat')
    ]
    both = MemberResolution(KEY, 'fp', 1, 1, frozenset({'sonnet', 'deepseek'}))
    listed = await driver.list_catalogue(CallContext('rid', both))
    assert [m.id for m in listed] == ['deepseek', 'sonnet']


async def test_bad_stored_config_fails_on_use_not_on_lookup():
    driver = _driver({**RAW, 'base_url': 'http://gw.customer.example/v1'})
    assert driver.gateway_id == 'gw'
    with pytest.raises(GatewayConfigError, match='https'):
        await _resolve(driver, 'deepseek')
    allowed = _driver({**RAW, 'base_url': 'http://gw:4000/v1'}, allow_http=True)
    assert (
        await _resolve(allowed, 'deepseek')
    ).url == 'http://gw:4000/v1/chat/completions'


def test_parse_config_keeps_known_fields_and_ignores_unknown_ones():
    config = parse_config({**RAW, 'note': 'pilot', 'capabilities': ['stream']})
    assert config.kind == 'openai_compatible'
    assert config.capabilities == {'stream'}
    with pytest.raises(GatewayConfigError):
        parse_config(['not', 'an', 'object'])
    with pytest.raises(GatewayConfigError):
        parse_config({**RAW, 'capabilities': ['vision']})


async def test_probe_reports_reachable_on_any_http_answer_and_sends_no_key():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401)

    result = await _driver().probe(transport=httpx.MockTransport(handler))
    assert result.ok and result.detail == 'HTTP 401'
    assert str(seen[0].url) == 'https://gw.customer.example/v1/models'
    assert 'authorization' not in seen[0].headers


async def test_probe_reports_unreachable_without_raising():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('refused', request=request)

    result = await _driver().probe(transport=httpx.MockTransport(handler))
    assert not result.ok and result.detail == 'unreachable: ConnectError'


def _listing(*models: str, status_code: int = 200, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status_code, json={'data': [{'id': m} for m in models]})

    return httpx.MockTransport(handler)


async def test_check_credential_sends_the_key_and_accepts_granted_models():
    seen: list[httpx.Request] = []
    result = await _driver().check_credential(
        KEY,
        ['sonnet', 'deepseek'],
        transport=_listing('anthropic/sonnet', 'deepseek/chat', seen=seen),
    )
    assert result.ok and result.unavailable_models == ()
    assert str(seen[0].url) == 'https://gw.customer.example/v1/models'
    assert seen[0].headers['authorization'] == f'Bearer {KEY}'


async def test_check_credential_names_granted_models_the_key_cannot_use():
    result = await _driver().check_credential(
        KEY, ['sonnet', 'deepseek'], transport=_listing('deepseek/chat')
    )
    assert not result.ok
    assert result.unavailable_models == ('sonnet',)
    assert result.detail == 'key cannot use: sonnet'


@pytest.mark.parametrize('code', [401, 403])
async def test_check_credential_reports_a_refused_key(code):
    result = await _driver().check_credential(
        KEY, ['deepseek'], transport=_listing(status_code=code)
    )
    assert not result.ok
    assert result.detail == f'key refused by the gateway: HTTP {code}'


async def test_check_credential_reports_other_errors_and_unreachable():
    result = await _driver().check_credential(
        KEY, ['deepseek'], transport=_listing(status_code=502)
    )
    assert not result.ok and result.detail == 'gateway answered HTTP 502'

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('refused', request=request)

    result = await _driver().check_credential(
        KEY, ['deepseek'], transport=httpx.MockTransport(refused)
    )
    assert not result.ok and result.detail == 'unreachable: ConnectError'


async def test_check_credential_does_not_hold_an_unreadable_list_against_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='ok')

    result = await _driver().check_credential(
        KEY, ['deepseek'], transport=httpx.MockTransport(handler)
    )
    assert result.ok


async def test_check_credential_uses_the_custom_credential_header():
    seen: list[httpx.Request] = []
    driver = _driver({**RAW, 'credential_header': 'x-api-key'})
    await driver.check_credential(
        KEY, ['deepseek'], transport=_listing('deepseek/chat', seen=seen)
    )
    assert seen[0].headers['x-api-key'] == KEY
    assert 'authorization' not in seen[0].headers


async def test_get_gateway_with_relay_off_returns_before_any_database_access(
    monkeypatch,
):
    _switch(monkeypatch, on=False)
    lookup = AsyncMock()
    with patch.object(CustomerGatewayStore, 'get_enabled_org_gateway', lookup):
        assert await registry.get_gateway(ORG) is None
    lookup.assert_not_awaited()


async def test_get_gateway_binds_the_driver_to_the_org_row(monkeypatch):
    _switch(monkeypatch, on=True)
    row = OrgGateway(ORG, 'gw-1', RAW, ENABLED_SINCE)
    with patch.object(
        CustomerGatewayStore, 'get_enabled_org_gateway', AsyncMock(return_value=row)
    ):
        gateway = await registry.get_gateway(ORG)
        assert await registry.get_gateway(None) is None
    assert isinstance(gateway, OpenAICompatibleGatewayClient)
    assert (gateway.org_id, gateway.gateway_id, gateway.enabled_since) == (
        ORG,
        'gw-1',
        ENABLED_SINCE,
    )
    assert gateway.config.models == RAW['models']


async def test_get_gateway_refuses_an_unknown_driver_kind(monkeypatch):
    _switch(monkeypatch, on=True)
    row = OrgGateway(ORG, 'gw-1', RAW, ENABLED_SINCE, kind='not_a_driver')
    with (
        patch.object(
            CustomerGatewayStore,
            'get_enabled_org_gateway',
            AsyncMock(return_value=row),
        ),
        pytest.raises(GatewayConfigError, match='not_a_driver'),
    ):
        await registry.get_gateway(ORG)
