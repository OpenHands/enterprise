"""POST /api/v1/sandboxes/start-with-agent-profile (PRD-197), route level.

The profile resolves through the real ``SaasSettingsStore._resolve_active_agent_profile``,
specs through the real ``ScopedSandboxSpecService`` and the start through the
real ``resolve_sandbox_spec`` precedence. The caller's org, the Agent Profiles
flag and spec access are fakes here; ``test_sandbox_router_agent_profile_db.py``
runs the same route through the real settings store, flag and database.
"""

import logging
import uuid
from collections.abc import Collection
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    LiveStatusAppConversationService,
)
from openhands.app_server.middleware import InMemoryRateLimiter, RateLimitMiddleware
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import (
    ExposedUrl,
    SandboxInfo,
    SandboxStartedBy,
    SandboxStatus,
)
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
from openhands.app_server.user_auth import allows_sandbox_credentials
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


def _org(
    profiles: dict[str, str | None],
    dangling_llm: Collection[str] = (),
    sharing: Collection[str] = (),
    limited: Collection[str] = (),
) -> tuple[MagicMock, dict[str, str]]:
    org = MagicMock(spec=Org)
    org.id = uuid.uuid4()
    store = AgentProfiles()
    ids = {}
    for name, spec_id in profiles.items():
        llm = 'missing-llm' if name in dangling_llm else 'Default'
        body: dict = {'name': name, 'llm_profile_ref': llm}
        if spec_id is not None:
            body['sandbox'] = {'spec_id': spec_id}
        if name in sharing:
            body['sandbox_grouping_strategy'] = 'GROUP_BY_NEWEST'
        if name in limited:
            body['sandbox_permission_level'] = 'read_only'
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
        self.override_calls: list[str | None] = []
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
        self.override_calls.append(override_agent_profile_id)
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
            active_agent_profile_sandbox_grouping_strategy=(
                resolved.sandbox_grouping_strategy if resolved else None
            ),
            active_agent_profile_sandbox_permission_level=(
                resolved.sandbox_permission_level if resolved else None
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
            'dangling': SMALL,
            'shared': SMALL,
            'limited': None,
        },
        dangling_llm={'dangling'},
        sharing={'shared'},
        limited={'limited'},
    )


PROFILE_START = '/api/v1/sandboxes/start-with-agent-profile'


def _call(
    org,
    *,
    path=PROFILE_START,
    json=None,
    params=None,
    org_default=ORG_DEFAULT,
    profiles_enabled=True,
    sandbox_to_share=None,
    sandbox_credentials_allowed=None,
):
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
    if sandbox_credentials_allowed is not None:
        app.dependency_overrides[allows_sandbox_credentials] = lambda: (
            sandbox_credentials_allowed
        )
    app.include_router(sandbox_router, prefix='/api/v1')
    license_check = AsyncMock()
    conversations = MagicMock(spec=LiveStatusAppConversationService)
    conversations.find_sandbox_to_share = AsyncMock(return_value=sandbox_to_share)
    conversation_service = AsyncMock()
    conversation_service.__aenter__.return_value = conversations
    with (
        patch('server.licensing.limits.check_can_start_conversation', license_check),
        patch(
            'openhands.app_server.sandbox.sandbox_router.get_app_conversation_service',
            return_value=conversation_service,
        ),
    ):
        response = TestClient(app).post(path, json=json, params=params)
    seen = SimpleNamespace(
        license_check=license_check,
        override_calls=user_context.override_calls,
        find_sandbox_to_share=conversations.find_sandbox_to_share,
    )
    return response, sandbox_service.start_sandbox, seen


def _start(org, profile_id, **kwargs):
    return _call(org, json={'agent_profile_id': profile_id}, **kwargs)


def test_profile_spec_wins_over_personal_and_org_defaults(org_a):
    org, ids = org_a
    response, start, seen = _start(org, ids['small'])

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == SMALL
    assert response.json()['agent_profile_id'] == ids['small']
    seen.license_check.assert_awaited_once()


@pytest.mark.parametrize(
    ('org_default', 'expected'),
    [(ORG_DEFAULT, ORG_DEFAULT), (None, DEPLOYMENT_DEFAULT)],
    ids=['org-default', 'deployment-fallback'],
)
def test_profile_without_spec_uses_org_then_deployment_default(
    org_a, org_default, expected
):
    org, ids = org_a
    response, _, _seen = _start(org, ids['plain'], org_default=org_default)

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == expected
    assert response.json()['agent_profile_id'] == ids['plain']


@pytest.mark.parametrize('profile', ['revoked', 'restricted'])
def test_unavailable_profile_spec_fails_before_allocation(org_a, profile):
    org, ids = org_a
    response, start, _seen = _start(org, ids[profile])

    assert response.status_code == 422
    detail = response.json()['detail']
    assert detail['code'] == 'agent_profile_sandbox_spec_unavailable'
    assert 'not available' in detail['message']
    start.assert_not_awaited()


def test_another_orgs_profile_is_a_structured_not_found(org_a):
    org, _ = org_a
    _other_org, other_ids = _org({'other': SMALL})
    response, start, _seen = _start(org, other_ids['other'])

    assert response.status_code == 404
    assert response.json()['detail'] == {'code': 'agent_profile_not_found'}
    start.assert_not_awaited()


def test_a_profile_that_cannot_launch_is_refused_with_its_own_code(org_a):
    """A refusal that is not about the profile or its spec keeps its code."""
    org, ids = org_a
    response, start, _seen = _start(org, ids['dangling'])

    assert response.status_code == 422
    detail = response.json()['detail']
    assert detail['code'] == 'unresolved_profile_references'
    assert 'missing-llm' in detail['message']
    start.assert_not_awaited()


def test_profiles_off_starts_as_the_plain_route_with_a_null_echo(org_a):
    org, ids = org_a
    response, start, _seen = _start(org, ids['small'], profiles_enabled=False)

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == ORG_DEFAULT
    assert response.json()['agent_profile_id'] is None
    assert start.await_args.args == ()
    assert start.await_args.kwargs == {}


def _share(org, profile_id, **kwargs):
    return _call(
        org,
        json={'agent_profile_id': profile_id, 'allow_shared_sandbox': True},
        **kwargs,
    )


def test_a_sharing_profile_gets_the_running_sandbox_a_launch_would_join(org_a):
    # Arrange
    org, ids = org_a
    running = SandboxInfo(
        id='sb-running',
        created_by_user_id='user-1',
        agent_profile_id=ids['shared'],
        sandbox_spec_id=SMALL,
        status=SandboxStatus.RUNNING,
        session_api_key='session-key',
    )

    # Act
    response, start, _seen = _share(org, ids['shared'], sandbox_to_share=running)

    # Assert
    assert response.status_code == 200
    assert response.json()['id'] == 'sb-running'
    assert response.json()['shared'] is True
    assert response.json()['reused'] is True
    start.assert_not_awaited()


def test_a_joined_sandbox_withholds_its_session_key_from_a_caller_without_sandbox_access(
    org_a,
):
    # Arrange: the sandbox a launch would join is running, so it has a key.
    org, ids = org_a
    running = SandboxInfo(
        id='sb-running',
        created_by_user_id='user-1',
        agent_profile_id=ids['shared'],
        sandbox_spec_id=SMALL,
        status=SandboxStatus.RUNNING,
        session_api_key='session-key',
        exposed_urls=[
            ExposedUrl(
                name='VSCODE', url='https://vscode.example/?tkn=session-key', port=8001
            )
        ],
    )

    # Act
    response, _start_sandbox, _seen = _share(
        org, ids['shared'], sandbox_to_share=running, sandbox_credentials_allowed=False
    )

    # Assert
    assert response.status_code == 200
    assert response.json()['id'] == 'sb-running'
    assert response.json()['reused'] is True
    assert response.json()['session_api_key'] is None
    assert response.json()['exposed_urls'] is None


def test_a_sharing_profile_starts_a_sandbox_later_launches_can_join(org_a):
    # Arrange: no running sandbox was started with the profile.
    org, ids = org_a

    # Act
    response, start, _seen = _share(org, ids['shared'])

    # Assert: only a sandbox recorded as conversation-started is joined.
    assert response.status_code == 200
    assert response.json()['shared'] is True
    assert response.json()['reused'] is False
    assert start.await_args.kwargs['started_by'] is SandboxStartedBy.APP_CONVERSATION
    assert start.await_args.kwargs['profile_sandbox'].profile_id == ids['shared']


def test_a_profile_permission_level_is_the_level_of_the_sandbox_it_starts(org_a):
    # Arrange
    org, ids = org_a

    # Act
    response, start, _seen = _start(org, ids['limited'])

    # Assert
    assert response.status_code == 200
    assert start.await_args.kwargs['profile_sandbox'].permission_level == 'read_only'


def test_a_profile_with_no_permission_level_starts_a_full_access_sandbox(org_a):
    # Arrange
    org, ids = org_a

    # Act
    response, start, _seen = _start(org, ids['plain'])

    # Assert
    assert response.status_code == 200
    assert start.await_args.kwargs['profile_sandbox'].permission_level is None


@pytest.mark.parametrize(
    ('profile', 'allow_shared_sandbox'),
    [('shared', False), ('small', True)],
    ids=['caller-did-not-allow-it', 'profile-starts-a-new-sandbox'],
)
def test_a_sandbox_is_private_unless_both_the_caller_and_the_profile_share(
    org_a, profile, allow_shared_sandbox
):
    # Arrange
    org, ids = org_a

    # Act
    response, start, seen = _call(
        org,
        json={
            'agent_profile_id': ids[profile],
            'allow_shared_sandbox': allow_shared_sandbox,
        },
    )

    # Assert: the caller owns it, so no launch may be placed in it.
    assert response.status_code == 200
    assert response.json()['shared'] is False
    assert response.json()['reused'] is False
    assert start.await_args.kwargs['started_by'] is SandboxStartedBy.SANDBOX_API
    seen.find_sandbox_to_share.assert_not_awaited()


def test_a_request_without_a_profile_is_a_validation_error(org_a):
    org, _ = org_a
    response, start, _seen = _call(org, json={})

    assert response.status_code == 422
    assert isinstance(response.json()['detail'], list)
    start.assert_not_awaited()


def test_the_plain_route_is_unchanged(org_a):
    """``POST ''`` resolves no profile, so the sandbox records none."""
    org, ids = org_a
    response, start, seen = _call(
        org, path='/api/v1/sandboxes', params={'agent_profile_id': ids['small']}
    )

    assert response.status_code == 200
    assert response.json()['sandbox_spec_id'] == ORG_DEFAULT
    assert response.json()['agent_profile_id'] is None
    assert seen.override_calls == []
    assert start.await_args.args == (None,)


def test_an_unknown_route_at_this_depth_is_an_unstructured_405(org_a):
    """What an app server without the route answers: a 405 (only ``DELETE
    /{sandbox_id}`` matches the path) with a plain detail, distinct from the
    structured ``agent_profile_not_found`` above, and nothing is started."""
    org, ids = org_a
    response, start, _seen = _call(
        org,
        path='/api/v1/sandboxes/some-future-route',
        json={'agent_profile_id': ids['small']},
    )

    assert response.status_code == 405
    assert response.json() == {'detail': 'Method Not Allowed'}
    start.assert_not_awaited()


@pytest.mark.parametrize('path', ['/api/v1/sandboxes', PROFILE_START])
def test_both_sandbox_starts_are_rate_limited(path):
    limiter = RateLimitMiddleware(
        FastAPI(), InMemoryRateLimiter(requests=10, seconds=1)
    )
    request = MagicMock(method='POST')
    request.url.path = path

    assert limiter.is_rate_limited_request(request)
