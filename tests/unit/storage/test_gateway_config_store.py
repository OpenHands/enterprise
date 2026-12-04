"""gateway_config through CustomerGatewayStore on PostgreSQL: deployment default row,
encryption at rest, and the one-row-per-org / one-default-row constraints."""

from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from storage.customer_gateway_store import CustomerGatewayStore
from storage.gateway_config import StoredGatewayConfig

ORG_A = UUID('e1111111-1111-1111-1111-111111111111')
ORG_B = UUID('e2222222-2222-2222-2222-222222222222')
CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'deepseek': 'deepseek/chat'},
}
DEFAULT_CONFIG = {
    'base_url': 'https://deployment-gw.example/v1',
    'models': {'sonnet': 'anthropic/sonnet'},
}


@pytest.fixture
def store(async_session_maker, create_org):
    create_org(id=ORG_A)
    create_org(id=ORG_B)
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)]
    )
    with (
        patch('storage.customer_gateway_store.a_session_maker', async_session_maker),
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt),
    ):
        yield CustomerGatewayStore


def _add_default_row(session_maker, *, enabled=True):
    with session_maker() as session:
        session.add(
            StoredGatewayConfig(
                org_id=None,
                kind='openai_compatible',
                gateway_id='deployment-gw',
                config=DEFAULT_CONFIG,
                enabled=enabled,
                enabled_since=datetime(2026, 11, 1, tzinfo=UTC),
                updated_by='op',
            )
        )
        session.commit()


async def test_config_is_encrypted_at_rest_and_kind_recorded(store, session_maker):
    await store.set_org_gateway(ORG_A, 'gw', CONFIG, True, 'op')
    with session_maker() as s:
        kind, stored = s.execute(
            text('select kind, config from gateway_config where org_id = :o'),
            {'o': ORG_A},
        ).one()
    assert kind == 'openai_compatible'
    assert 'gw.customer.example' not in stored and 'deepseek' not in stored
    assert (await store.get_enabled_org_gateway(ORG_A)).config == CONFIG


async def test_one_row_per_org(store, session_maker):
    await store.set_org_gateway(ORG_A, 'gw', CONFIG, True, 'op')
    await store.set_org_gateway(ORG_A, 'gw-2', CONFIG, True, 'op')
    with session_maker() as s:
        assert (
            s.execute(
                text('select count(*) from gateway_config where org_id = :o'),
                {'o': ORG_A},
            ).scalar_one()
            == 1
        )
    assert (await store.get_enabled_org_gateway(ORG_A)).gateway_id == 'gw-2'


async def test_deployment_default_row_applies_to_orgs_without_their_own(
    store, session_maker
):
    _add_default_row(session_maker)
    resolved = await store.get_enabled_org_gateway(ORG_B)
    assert resolved.gateway_id == 'deployment-gw'
    # Tokens and member credentials are keyed by the member's org, not the default row.
    assert resolved.org_id == ORG_B
    assert resolved.config == DEFAULT_CONFIG
    # Operator tooling sees only the org's own row.
    assert await store.get_org_gateway(ORG_B) is None

    await store.set_org_gateway(ORG_A, 'org-gw', CONFIG, True, 'op')
    assert (await store.get_enabled_org_gateway(ORG_A)).gateway_id == 'org-gw'
    await store.set_org_gateway(ORG_A, 'org-gw', CONFIG, False, 'op')
    assert (await store.get_enabled_org_gateway(ORG_A)).gateway_id == 'deployment-gw'


async def test_disabled_deployment_default_row_is_ignored(store, session_maker):
    _add_default_row(session_maker, enabled=False)
    assert await store.get_enabled_org_gateway(ORG_B) is None


def test_at_most_one_deployment_default_row(store, session_maker):
    _add_default_row(session_maker)
    with pytest.raises(IntegrityError):
        _add_default_row(session_maker)
