"""POST /api/v1/sandboxes with an explicit Agent Profile (PRD-197).

The profile resolves through the real ``SaasSettingsStore`` rules for the
caller's organization, specs through the real ``ScopedSandboxSpecService``, and
the start through the real ``resolve_sandbox_spec`` precedence.
"""

import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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
    SandboxSpecAccess,
    ScopedSandboxSpecService,
)
from openhands.app_server.settings.agent_profiles import AgentProfiles
from openhands.app_server.user.user_models import UserInfo
from openhands.app_server.utils.dependencies import check_session_api_key
from openhands.sdk.profiles import (
    OpenHandsAgentProfile,
    save_profile_preserving_identity,
)
from storage.org import Org
from storage.org_member import OrgMember

with patch('storage.database.a_session_maker'):
    from storage.saas_settings_store import SaasSettingsStore

DEPLOYMENT_DEFAULT = 'spec-4g'
SMALL = 'spec-2g'
ORG_DEFAULT = 'spec-org'
PERSONAL = 'spec-personal'
RESTRICTED = 'spec-other-org'
SPECS = [DEPLOYMENT_DEFAULT, SMALL, ORG_DEFAULT, PERSONAL, RESTRICTED]


def _org(profiles: dict[str, str | None]) -> tuple[MagicMock, dict[str, str]]:
    org = MagicMock(spec=Org)
    org.id = uuid.uuid4()
    store = AgentProfiles()
    ids = {}
    for name, spec_id in profiles.items():
        body: dict = {'name': name, 'llm_profile_ref': 'Default'}
        if spec_id is not None:
            body['sandbox'] = {'spec_id': spec_id}
        saved = save_profile_preserving_identity(
            store, OpenHandsAgentProfile.model_validate(body)
        )
        ids[name] = str(saved.id)
    org.agent_profiles = store.model_dump(mode='json', context={'expose_secrets': True})
    org.llm_profiles = {
        'profiles': {'Default': {'model': 'gpt-4o', 'api_key': 'k'}},
        'active': 'Default',
    }
    return org, ids


class _OrgAccess(SandboxSpecAccess):
    def __init__(self, granted: set[str], default: str | None):
        self.granted = granted
        self.default = default

    async def filter_accessible(self, spec_ids):
        return set(spec_ids) & self.granted

    async def get_default_spec_id(self):
        return self.default


class _LaunchUserContext:
    """A member of ``org`` whose launches resolve profiles as the SaaS store does."""

    def __init__(self, org, personal_default, profiles_enabled=True):
        self.org = org
        self.personal_default = personal_default
        self.profiles_enabled = profiles_enabled
        self.member = MagicMock(spec=OrgMember)
        self.member.agent_profiles = None
        self.member.active_agent_profile_id = None

    async def get_user_id(self):
        return 'user-1'

    async def get_default_sandbox_spec_id(self):
        return self.personal_default

    async def get_agent_profile_sandbox_spec_id(self):
        return None

    async def get_user_info(
        self, *, resolve_agent_profile=False, override_agent_profile_id=None
    ):
        resolved = None
        if self.profiles_enabled and override_agent_profile_id is not None:
            resolved = SaasSettingsStore('user-1')._resolve_active_agent_profile(
                self.org,
                self.member,
                {},
                None,
                override_agent_profile_id=override_agent_profile_id,
            )
        return UserInfo(
            id='user-1',
            default_sandbox_spec_id=self.personal_default,
            active_agent_profile_id=resolved.profile_id if resolved else None,
            active_agent_profile_sandbox_spec_id=(
                resolved.sandbox_spec_id if resolved else None
            ),
        )


class _SandboxService:
    """Records starts and resolves their spec with the real precedence."""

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
            created_by_user_id='user-1',
            sandbox_spec_id=spec.id,
            status=SandboxStatus.STARTING,
            session_api_key=None,
        )


@pytest.fixture
def org_a():
    return _org(
        {
            'small': SMALL,
            'plain': None,
            'restricted': RESTRICTED,
            'revoked': 'spec-deleted',
        }
    )


def _call(org, *, params=None, org_default=ORG_DEFAULT, profiles_enabled=True):
    user_context = _LaunchUserContext(org, PERSONAL, profiles_enabled)
    specs = ScopedSandboxSpecService(
        delegate=PresetSandboxSpecService(
            specs=[SandboxSpecInfo(id=s, command=None) for s in SPECS]
        ),
        access=_OrgAccess(set(SPECS) - {RESTRICTED}, org_default),
    )
    sandbox_service = _SandboxService(user_context, specs)
    app = FastAPI()
    app.dependency_overrides[check_session_api_key] = lambda: None
    app.dependency_overrides[user_context_dependency.dependency] = lambda: user_context
    app.dependency_overrides[sandbox_service_dependency.dependency] = lambda: (
        sandbox_service
    )
    app.dependency_overrides[sandbox_spec_service_dependency.dependency] = lambda: specs
    app.include_router(sandbox_router, prefix='/api/v1')
    with patch('server.licensing.limits.check_can_start_conversation', AsyncMock()):
        response = TestClient(app).post('/api/v1/sandboxes', params=params)
    return response, sandbox_service.start_sandbox


def test_profile_spec_wins_over_personal_and_org_defaults(org_a):
    org, ids = org_a
    response, start = _call(org, params={'agent_profile_id': ids['small']})

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == SMALL
    assert response.json()['agent_profile_id'] == ids['small']
    start.assert_awaited_once()


@pytest.mark.parametrize(
    ('org_default', 'expected'),
    [(ORG_DEFAULT, ORG_DEFAULT), (None, DEPLOYMENT_DEFAULT)],
    ids=['org-default', 'deployment-fallback'],
)
def test_profile_without_spec_uses_org_then_deployment_default(
    org_a, org_default, expected
):
    org, ids = org_a
    response, _ = _call(
        org, params={'agent_profile_id': ids['plain']}, org_default=org_default
    )

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == expected
    assert response.json()['agent_profile_id'] == ids['plain']


@pytest.mark.parametrize('profile', ['revoked', 'restricted'])
def test_unavailable_profile_spec_fails_before_allocation(org_a, profile):
    org, ids = org_a
    response, start = _call(org, params={'agent_profile_id': ids[profile]})

    assert response.status_code == 422
    detail = response.json()['detail']
    assert detail['code'] == 'agent_profile_sandbox_spec_unavailable'
    assert 'not available' in detail['message']
    start.assert_not_awaited()


def test_another_orgs_profile_is_not_found(org_a):
    org, _ = org_a
    _other_org, other_ids = _org({'other': SMALL})
    response, start = _call(org, params={'agent_profile_id': other_ids['other']})

    assert response.status_code == 404
    assert response.json()['detail'] == {'code': 'agent_profile_not_found'}
    start.assert_not_awaited()


def test_without_a_profile_the_start_is_unchanged(org_a):
    org, _ = org_a
    response, start = _call(org)

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == PERSONAL
    assert response.json()['agent_profile_id'] is None
    assert start.await_args.kwargs['profile_sandbox'] is None


def test_profiles_off_keeps_the_usual_resolution(org_a):
    org, ids = org_a
    response, start = _call(
        org, params={'agent_profile_id': ids['small']}, profiles_enabled=False
    )

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == PERSONAL
    assert response.json()['agent_profile_id'] is None
    assert start.await_args.kwargs['profile_sandbox'] is None


def test_spec_and_profile_together_are_rejected(org_a):
    org, ids = org_a
    response, start = _call(
        org, params={'agent_profile_id': ids['small'], 'sandbox_spec_id': SMALL}
    )

    assert response.status_code == 400
    start.assert_not_awaited()
