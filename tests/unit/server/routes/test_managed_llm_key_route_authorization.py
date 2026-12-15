"""``GET /api/keys/llm/managed/current`` authorizes the sandbox's owner and org.

Runs against the real database. Only LiteLLM, which is a remote service, is
replaced.
"""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from openhands.app_server.sandbox.sandbox_models import SandboxInfo, SandboxStatus
from openhands.app_server.shared import server_config
from server.routes.api_keys import get_managed_llm_key_for_sandbox
from storage.org import Org
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import User

MANAGED_LLM = {'llm': {'model': 'openhands/claude-sonnet-4-5'}}
OLD_KEY = 'sk-old-managed'
NEW_KEY = 'sk-new-managed'

SUSPENSIONS = ['disabled', 'inactive_member', 'suspended_org']


@pytest.fixture(autouse=True)
def litellm(monkeypatch, async_session_maker):
    """Point every store at this test's database and fake the LiteLLM service."""
    for module in (
        'server.auth.saas_user_auth',
        'storage.user_store',
        'storage.org_member_store',
        'storage.org_store',
        'storage.saas_settings_store',
    ):
        monkeypatch.setattr(f'{module}.a_session_maker', async_session_maker)
    monkeypatch.setattr(
        server_config, 'user_auth_class', 'server.auth.saas_user_auth.SaasUserAuth'
    )
    fakes = {
        'verify_key': AsyncMock(return_value=False),
        'delete_key_by_alias': AsyncMock(),
        'generate_key': AsyncMock(return_value=NEW_KEY),
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(f'storage.lite_llm_manager.LiteLlmManager.{name}', fake)
    return type('LiteLlm', (), fakes)


@pytest.fixture
def seed(session_maker, create_org, create_user):
    """A user who is an active member of org A, whose current org is B."""
    with session_maker() as session:
        role = Role(name='test-member', rank=10)
        session.add(role)
        session.commit()
        role_id = role.id
    org_a, org_b = create_org(), create_org()
    user = create_user(current_org_id=org_b.id)
    with session_maker() as session:
        for org in (org_a, org_b):
            session.add(
                OrgMember(
                    org_id=org.id,
                    user_id=user.id,
                    role_id=role_id,
                    llm_api_key=f'{OLD_KEY}-{org.id}',
                    agent_settings_diff=MANAGED_LLM,
                    status='active',
                )
            )
        session.commit()
    return type('Seed', (), {'org_a': org_a, 'org_b': org_b, 'user': user})


@pytest.fixture
def sandbox(seed):
    return SandboxInfo(
        id='sandbox-1',
        created_by_user_id=str(seed.user.id),
        sandbox_spec_id='test',
        status=SandboxStatus.RUNNING,
        session_api_key='session-key',
        credential_org_id=seed.org_a.id,
    )


@pytest.fixture
def suspend(session_maker, seed):
    def _suspend(how: str) -> None:
        with session_maker() as session:
            if how == 'disabled':
                session.get(User, seed.user.id).is_disabled = True
            elif how == 'inactive_member':
                session.get(
                    OrgMember, (seed.org_a.id, seed.user.id)
                ).status = 'inactive'
            elif how == 'suspended_org':
                session.get(Org, seed.org_a.id).status = 'suspended'
            session.commit()

    return _suspend


@pytest.fixture
def stored_key(async_session_maker, seed):
    async def _read(org: Org) -> str:
        async with async_session_maker() as session:
            member = (
                await session.execute(
                    select(OrgMember).where(
                        OrgMember.org_id == org.id, OrgMember.user_id == seed.user.id
                    )
                )
            ).scalar_one()
            return member.llm_api_key.get_secret_value()

    return _read


async def _call_sandbox_route(sandbox: SandboxInfo):
    with patch(
        'server.routes.api_keys.validate_sandbox_refresh_credentials',
        new=AsyncMock(return_value=sandbox),
    ):
        return await get_managed_llm_key_for_sandbox(_Request())


class _Request:
    headers = {'X-Session-API-Key': 'session-key'}


# ---------------------------------------------------------------------------
# The sandbox endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_owner_with_stale_key_gets_a_replacement_for_the_bound_org(
    seed, sandbox, litellm, stored_key
):
    response = await _call_sandbox_route(sandbox)

    assert response.body == NEW_KEY.encode()
    litellm.generate_key.assert_awaited_once()
    assert litellm.generate_key.await_args.args[:2] == (
        str(seed.user.id),
        str(seed.org_a.id),
    )
    assert await stored_key(seed.org_a) == NEW_KEY
    assert (await stored_key(seed.org_b)).startswith(OLD_KEY)


@pytest.mark.asyncio
async def test_active_owner_with_usable_key_keeps_it(seed, sandbox, litellm):
    litellm.verify_key.return_value = True

    response = await _call_sandbox_route(sandbox)

    assert response.body == f'{OLD_KEY}-{seed.org_a.id}'.encode()
    litellm.generate_key.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('key_is_usable', [False, True], ids=['stale', 'cached'])
@pytest.mark.parametrize('how', SUSPENSIONS)
async def test_suspended_owner_gets_no_key(
    seed, sandbox, suspend, litellm, stored_key, how, key_is_usable
):
    litellm.verify_key.return_value = key_is_usable
    suspend(how)

    with pytest.raises(HTTPException) as denied:
        await _call_sandbox_route(sandbox)

    assert denied.value.status_code == 403
    litellm.generate_key.assert_not_awaited()
    litellm.delete_key_by_alias.assert_not_awaited()
    assert (await stored_key(seed.org_a)).startswith(OLD_KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize('binding', ['no_owner', 'no_org'])
async def test_sandbox_without_owner_or_org_binding_gets_no_key(
    sandbox, litellm, binding
):
    sandbox = sandbox.model_copy(
        update={'created_by_user_id': None}
        if binding == 'no_owner'
        else {'credential_org_id': None}
    )

    with pytest.raises(HTTPException) as denied:
        await _call_sandbox_route(sandbox)

    assert denied.value.status_code == 403
    litellm.generate_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_suspended_current_org_does_not_block_a_sandbox_bound_elsewhere(
    seed, sandbox, session_maker
):
    with session_maker() as session:
        session.get(Org, seed.org_b.id).status = 'suspended'
        session.commit()

    response = await _call_sandbox_route(sandbox)

    assert response.body == NEW_KEY.encode()
