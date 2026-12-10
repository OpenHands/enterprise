"""get_gateway on PostgreSQL: the driver named by the org's gateway_config row."""

from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.llm_gateway.contract import CallContext, GatewayClient, GatewayConfigError
from server.llm_gateway.openai_compatible import OpenAICompatibleGatewayClient
from server.llm_gateway.registry import get_gateway
from storage.customer_gateway_store import CustomerGatewayStore, MemberResolution
from storage.gateway_config import StoredGatewayConfig

ORG_ID = UUID('d7777777-7777-7777-7777-777777777777')
CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'deepseek': 'deepseek/chat'},
}


@pytest.fixture
def db(async_session_maker, create_org):
    create_org(id=ORG_ID)
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)]
    )
    with (
        patch('storage.customer_gateway_store.a_session_maker', async_session_maker),
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt),
    ):
        yield


def _add_row(session_maker, **kw):
    with session_maker() as s:
        s.add(
            StoredGatewayConfig(
                **{
                    'org_id': ORG_ID,
                    'kind': 'openai_compatible',
                    'gateway_id': 'gw-1',
                    'config': CONFIG,
                    'enabled': True,
                    'enabled_since': datetime(2026, 11, 20, tzinfo=UTC),
                    'updated_by': 'migration',
                    **kw,
                }
            )
        )
        s.commit()


async def test_enabled_row_builds_its_driver(db, session_maker):
    _add_row(session_maker)
    gateway = await get_gateway(ORG_ID)
    assert isinstance(gateway, OpenAICompatibleGatewayClient)
    assert isinstance(gateway, GatewayClient)
    assert (gateway.org_id, gateway.gateway_id, gateway.delivery) == (
        ORG_ID,
        'gw-1',
        'relay',
    )
    assert gateway.enabled_since == datetime(2026, 11, 20, tzinfo=UTC)
    target = await gateway.resolve_call_target(
        member_id=uuid4(),
        org_id=ORG_ID,
        model='deepseek',
        ctx=CallContext(
            request_id='r',
            credential=MemberResolution('sk-1', 'fp', 1, 1, frozenset({'deepseek'})),
        ),
    )
    assert target.url == 'https://gw.customer.example/v1/chat/completions'
    assert target.upstream_model == 'deepseek/chat'


async def test_no_row_or_disabled_row_is_none(db):
    assert await get_gateway(ORG_ID) is None
    await CustomerGatewayStore.set_org_gateway(ORG_ID, 'gw-1', CONFIG, False, 'op')
    assert await get_gateway(ORG_ID) is None
    await CustomerGatewayStore.set_org_gateway(ORG_ID, 'gw-1', CONFIG, True, 'op')
    assert await get_gateway(ORG_ID) is not None


async def test_deployment_default_row_is_not_read_yet(db, session_maker):
    _add_row(session_maker, org_id=None)
    assert await get_gateway(ORG_ID) is None


async def test_unknown_kind_fails_closed(db, session_maker):
    _add_row(session_maker, kind='bifrost_vk_broker')
    with pytest.raises(GatewayConfigError, match='bifrost_vk_broker'):
        await get_gateway(ORG_ID)


async def test_http_base_url_needs_the_test_only_flag(db, session_maker, monkeypatch):
    _add_row(session_maker, config={**CONFIG, 'base_url': 'http://gw:4000/v1'})
    monkeypatch.delenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY', raising=False)
    with pytest.raises(GatewayConfigError, match='https'):
        (await get_gateway(ORG_ID)).config
    monkeypatch.setenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY', 'true')
    assert (await get_gateway(ORG_ID)).config.base_url == 'http://gw:4000/v1'
