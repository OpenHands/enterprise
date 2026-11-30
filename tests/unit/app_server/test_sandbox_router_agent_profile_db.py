"""POST /api/v1/sandboxes/start-with-agent-profile through the real launch path.

The caller is a real ``AuthUserContext`` over ``SaasUserAuth`` with an
org-bound API key, so the effective org, the Agent Profiles flag
(``is_agent_profiles_enabled``) and profile resolution all run as in
production against the test database (``SaasSettingsStore.load``). Spec access
is the database-backed ``SaasSandboxSpecAccess``. Only the sandbox service is a
recorder: it resolves the spec with the real ``resolve_sandbox_spec`` instead of
starting a runtime.
"""

import logging
import uuid
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import SandboxInfo, SandboxStatus
from openhands.app_server.sandbox.sandbox_router import (
    router as sandbox_router,
)
from openhands.app_server.sandbox.sandbox_router import (
    sandbox_service_dependency,
    sandbox_spec_service_dependency,
    user_context_dependency,
)
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.sandbox.sandbox_spec_service import (
    agent_profile_spec_lookup,
    resolve_sandbox_spec,
)
from openhands.app_server.sandbox.scoped_sandbox_spec_service import (
    ScopedSandboxSpecService,
)
from openhands.app_server.settings.agent_profiles import AgentProfiles
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.dependencies import check_session_api_key
from openhands.sdk.profiles import (
    OpenHandsAgentProfile,
    save_profile_preserving_identity,
)
from server.auth.saas_user_auth import SaasUserAuth
from server.utils.saas_sandbox_spec_access import SaasSandboxSpecAccess
from storage import sandbox_spec_access_store
from storage.org import Org
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import User

DEPLOYMENT_DEFAULT = 'spec-4g'
ORG_DEFAULT = 'spec-org'
PRIVATE = 'spec-private-2g'
OTHER_ORGS = 'spec-other-org'
SPECS = [DEPLOYMENT_DEFAULT, ORG_DEFAULT, PRIVATE, OTHER_ORGS]
PROFILE_START = '/api/v1/sandboxes/start-with-agent-profile'
LLM_PROFILES = {
    'profiles': {'Default': {'model': 'gpt-4o', 'api_key': 'k'}},
    'active': 'Default',
}


def _envelope(*profiles: dict) -> tuple[dict, list[str]]:
    store = AgentProfiles()
    ids = [
        str(
            save_profile_preserving_identity(
                store, OpenHandsAgentProfile.model_validate(body)
            ).id
        )
        for body in profiles
    ]
    return store.model_dump(mode='json', context={'expose_secrets': True}), ids


def _profile(name: str, spec_id: str | None = None, llm: str = 'Default') -> dict:
    body: dict = {'name': name, 'llm_profile_ref': llm}
    if spec_id is not None:
        body['sandbox'] = {'spec_id': spec_id}
    return body


def _role_id(session, name: str, rank: int) -> int:
    role = session.query(Role).filter(Role.name == name).one_or_none()
    if role is None:
        role = Role(name=name, rank=rank)
        session.add(role)
        session.flush()
    return role.id


@pytest.fixture
def world(session_maker):
    """Org A (a private spec granted, an org default) and org B.

    ``human`` is a member of both and owns a personal profile in A; ``peer``
    is another member of A with a personal profile of their own; ``robot`` is
    a service account of A.
    """
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    human, peer, robot = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    org_profiles, (small, plain, other_orgs, dangling) = _envelope(
        _profile('small', PRIVATE),
        _profile('plain'),
        _profile('other-orgs', OTHER_ORGS),
        _profile('dangling', PRIVATE, llm='missing-llm'),
    )
    human_profiles, (personal,) = _envelope(_profile('mine', PRIVATE))
    peer_profiles, (peers,) = _envelope(_profile('theirs', PRIVATE))
    b_profiles, (org_b_profile,) = _envelope(_profile('b-small', PRIVATE))
    with session_maker() as session:
        member = _role_id(session, 'member', 3)
        service = _role_id(session, 'service_account', 2000)
        session.add_all(
            [
                Org(
                    id=org_a,
                    name=f'a-{org_a.hex[:8]}',
                    org_version=1,
                    llm_profiles=LLM_PROFILES,
                    agent_profiles=org_profiles,
                    default_sandbox_spec_name=ORG_DEFAULT,
                ),
                Org(
                    id=org_b,
                    name=f'b-{org_b.hex[:8]}',
                    org_version=1,
                    llm_profiles=LLM_PROFILES,
                    agent_profiles=b_profiles,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                User(id=human, current_org_id=org_a, user_consents_to_analytics=True),
                User(id=peer, current_org_id=org_a, user_consents_to_analytics=True),
                User(id=robot, current_org_id=org_a, account_type='service'),
            ]
        )
        session.flush()
        for org_id, user_id, role_id, personal_profiles in (
            (org_a, human, member, human_profiles),
            (org_b, human, member, None),
            (org_a, peer, member, peer_profiles),
            (org_a, robot, service, None),
        ):
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=user_id,
                    role_id=role_id,
                    llm_api_key='member-key',
                    agent_settings_diff={},
                    conversation_settings_diff={},
                    agent_profiles=personal_profiles,
                    status='active',
                )
            )
        session.commit()
    return {
        'org_a': org_a,
        'org_b': org_b,
        'human': human,
        'robot': robot,
        'small': small,
        'plain': plain,
        'other_orgs': other_orgs,
        'dangling': dangling,
        'personal': personal,
        'peers': peers,
        'org_b_profile': org_b_profile,
    }


@pytest.fixture
async def grants(async_session_maker, world):
    async with async_session_maker() as session:
        await sandbox_spec_access_store.set_rule(
            session, PRIVATE, True, (world['org_a'], world['org_b'])
        )
        await sandbox_spec_access_store.set_rule(session, OTHER_ORGS, True, ())
        await session.commit()


@pytest.fixture
def profiles_on(monkeypatch):
    from server import constants

    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'cloud')


@pytest.fixture
def profiles_off(monkeypatch):
    """A self-hosted install whose Agent Profiles toggle is off."""
    from server import constants
    from server.services.feature_flag_service import FeatureFlagService

    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
    monkeypatch.delenv(
        'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_PROFILES_PAGE', raising=False
    )
    monkeypatch.delenv('ENABLE_AGENT_PROFILES_PAGE', raising=False)
    FeatureFlagService._cache.clear()
    yield
    FeatureFlagService._cache.clear()


class _RecordingSandboxService:
    def __init__(self, user_context, spec_service):
        self.user_context = user_context
        self.spec_service = spec_service
        self.start_sandbox = AsyncMock(side_effect=self._start)

    async def _start(self, sandbox_spec_id=None, profile_sandbox=None, **_):
        spec = await resolve_sandbox_spec(
            sandbox_spec_id,
            await self.user_context.get_default_sandbox_spec_id(),
            self.spec_service,
            logging.getLogger(__name__),
            agent_profile_spec_lookup(self.user_context, profile_sandbox),
        )
        return SandboxInfo(
            id='sb-1',
            created_by_user_id=await self.user_context.get_user_id(),
            sandbox_spec_id=spec.id,
            status=SandboxStatus.STARTING,
            session_api_key=None,
        )


async def _start(
    async_session_maker, *, user_id, key_org_id, profile_id, service=False
):
    user_context = AuthUserContext(
        user_auth=SaasUserAuth(
            refresh_token=SecretStr(''),
            user_id=str(user_id),
            auth_type=AuthType.BEARER,
            api_key_org_id=key_org_id,
            account_type='service' if service else 'human',
        )
    )
    async with AsyncExitStack() as stack:
        for target in (
            'storage.saas_settings_store.a_session_maker',
            'storage.user_store.a_session_maker',
            'storage.org_store.a_session_maker',
            'storage.feature_flag_store.a_session_maker',
        ):
            stack.enter_context(patch(target, async_session_maker))
        stack.enter_context(
            patch('server.licensing.limits.check_can_start_conversation', AsyncMock())
        )
        db_session = await stack.enter_async_context(async_session_maker())
        specs = ScopedSandboxSpecService(
            delegate=PresetSandboxSpecService(
                specs=[SandboxSpecInfo(id=s, command=None) for s in SPECS]
            ),
            access=SaasSandboxSpecAccess(
                db_session=db_session, user_context=user_context
            ),
        )
        sandbox_service = _RecordingSandboxService(user_context, specs)
        app = FastAPI()
        app.dependency_overrides[check_session_api_key] = lambda: None
        app.dependency_overrides[user_context_dependency.dependency] = lambda: (
            user_context
        )
        app.dependency_overrides[sandbox_service_dependency.dependency] = lambda: (
            sandbox_service
        )
        app.dependency_overrides[sandbox_spec_service_dependency.dependency] = (
            lambda: specs
        )
        app.include_router(sandbox_router, prefix='/api/v1')
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url='http://test'
        ) as client:
            response = await client.post(
                PROFILE_START, json={'agent_profile_id': profile_id}
            )
    return response, sandbox_service.start_sandbox


async def test_org_profile_starts_on_its_granted_private_spec(
    async_session_maker, world, grants, profiles_on
):
    response, start = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world['org_a'],
        profile_id=world['small'],
    )

    assert response.status_code == 200, response.text
    assert response.json()['sandbox_spec_id'] == PRIVATE
    assert response.json()['agent_profile_id'] == world['small']
    assert start.await_args.kwargs['profile_sandbox'].spec_id == PRIVATE


async def test_blank_profile_gets_the_orgs_stored_default(
    async_session_maker, world, grants, profiles_on
):
    response, _ = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world['org_a'],
        profile_id=world['plain'],
    )

    assert response.status_code == 200, response.text
    assert response.json()['sandbox_spec_id'] == ORG_DEFAULT
    assert response.json()['agent_profile_id'] == world['plain']


async def test_personal_profile_starts_on_its_spec(
    async_session_maker, world, grants, profiles_on
):
    response, _ = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world['org_a'],
        profile_id=world['personal'],
    )

    assert response.status_code == 200, response.text
    assert response.json()['sandbox_spec_id'] == PRIVATE
    assert response.json()['agent_profile_id'] == world['personal']


async def test_service_account_starts_an_org_profile(
    async_session_maker, world, grants, profiles_on
):
    response, _ = await _start(
        async_session_maker,
        user_id=world['robot'],
        key_org_id=world['org_a'],
        profile_id=world['small'],
        service=True,
    )

    assert response.status_code == 200, response.text
    assert response.json()['sandbox_spec_id'] == PRIVATE
    assert response.json()['created_by_user_id'] == str(world['robot'])


@pytest.mark.parametrize(
    ('key_org', 'profile'),
    [('org_a', 'peers'), ('org_b', 'small'), ('org_a', 'org_b_profile')],
    ids=['another-members-personal', 'key-bound-to-other-org', 'other-orgs-profile'],
)
async def test_profiles_outside_the_callers_scope_are_not_found(
    async_session_maker, world, grants, profiles_on, key_org, profile
):
    response, start = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world[key_org],
        profile_id=world[profile],
    )

    assert response.status_code == 404
    assert response.json()['detail'] == {'code': 'agent_profile_not_found'}
    start.assert_not_awaited()


async def test_spec_granted_only_to_other_orgs_is_refused(
    async_session_maker, world, grants, profiles_on
):
    response, start = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world['org_a'],
        profile_id=world['other_orgs'],
    )

    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'agent_profile_sandbox_spec_unavailable'
    start.assert_not_awaited()


async def test_a_dangling_llm_reference_is_refused_with_its_own_code(
    async_session_maker, world, grants, profiles_on
):
    response, start = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world['org_a'],
        profile_id=world['dangling'],
    )

    assert response.status_code == 422
    detail = response.json()['detail']
    assert detail['code'] == 'unresolved_profile_references'
    assert 'missing-llm' in detail['message']
    start.assert_not_awaited()


async def test_profiles_off_starts_on_the_usual_spec_with_a_null_echo(
    async_session_maker, world, grants, profiles_off
):
    response, start = await _start(
        async_session_maker,
        user_id=world['human'],
        key_org_id=world['org_a'],
        profile_id=world['small'],
    )

    assert response.status_code == 200, response.text
    assert response.json()['agent_profile_id'] is None
    assert response.json()['sandbox_spec_id'] == ORG_DEFAULT
    assert start.await_args.kwargs == {}
