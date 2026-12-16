from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from storage.org_member import OrgMember
from storage.role import Role

GATEWAY_CONFIG = {
    'base_url': 'https://gw.customer.example/v1',
    'models': {'alias-a': 'upstream-a', 'alias-b': 'upstream-b'},
}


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
