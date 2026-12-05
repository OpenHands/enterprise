"""Named egress groups on Sandbox Specs (PRD-224), app server side.

runtime-api owns the catalog and labels the pod; the app server must
- read a spec's group from runtime-api and never send one itself,
- refuse a grouped spec on a backend that cannot honor it, before allocation,
- check runtime-api can honor the group before starting, and refuse any
  answer that is not a fresh pod in that group,
- never reuse a running sandbox for a grouped start, nor a grouped sandbox
  for any other start.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.dynamic_remote_sandbox_spec_service import (
    DynamicRemoteSandboxSpecService,
)
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import (
    SandboxInfo,
    SandboxStartedBy,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    RemoteSandboxSpecInfo,
    SandboxSpecInfo,
    SandboxSpecInfoPage,
    spec_egress_group,
)
from openhands.app_server.sandbox.sandbox_spec_service import (
    SandboxSpecService,
    resolve_sandbox_spec,
)
from openhands.app_server.user.user_context import UserContext

_LOG = logging.getLogger(__name__)
API_URL = 'https://runtime-api.example.com'


def _spec(name: str, group: str | None = None) -> RemoteSandboxSpecInfo:
    return RemoteSandboxSpecInfo(
        id=name,
        name=name,
        image='ghcr.io/openhands/agent-server:1',
        warm_runtime_config_name=name,
        command=None,
        initial_env={},
        working_dir='/workspace/project',
        egress_group=group,
    )


OPEN = _spec('open')
LOCKED = _spec('locked', 'restricted')
PARTNER = _spec('partner', 'partner-apis')


class _Specs(SandboxSpecService):
    """A real SandboxSpecService over a fixed list (first is the default)."""

    def __init__(self, specs: list[SandboxSpecInfo]):
        self.specs = specs

    async def search_sandbox_specs(self, page_id=None, limit=100):
        return SandboxSpecInfoPage(items=self.specs)

    async def get_sandbox_spec(self, sandbox_spec_id):
        return next((s for s in self.specs if s.id == sandbox_spec_id), None)

    async def has_egress_groups(self) -> bool:
        return any(spec_egress_group(s) for s in self.specs)


# ---------------------------------------------------------------------------
# Spec catalog read from runtime-api
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dynamic_specs_carry_two_named_groups_and_ungrouped():
    configs = {
        'configs': [
            {
                'name': 'open',
                'image': 'i',
                'command': None,
                'environment': {},
                'working_dir': '/w',
            },
            {
                'name': 'locked',
                'image': 'i',
                'command': None,
                'environment': {},
                'working_dir': '/w',
                'egress_group': 'restricted',
            },
            {
                'name': 'partner',
                'image': 'i',
                'command': None,
                'environment': {},
                'working_dir': '/w',
                'egress_group': 'partner-apis',
            },
        ]
    }
    response = MagicMock(spec=httpx.Response)
    response.json.return_value = configs
    response.raise_for_status.return_value = None
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    service = DynamicRemoteSandboxSpecService(
        api_url=API_URL, api_key='k', default_spec_name='open'
    )
    with patch('httpx.AsyncClient', return_value=ctx):
        groups = {
            s.id: spec_egress_group(s)
            for s in (await service.search_sandbox_specs()).items
        }
        assert await service.has_egress_groups() is True
    assert groups == {'open': None, 'locked': 'restricted', 'partner': 'partner-apis'}


@pytest.mark.asyncio
async def test_older_runtime_api_specs_are_ungrouped():
    assert await _Specs([OPEN]).has_egress_groups() is False
    assert spec_egress_group(SandboxSpecInfo(id='x', command=None)) is None


# ---------------------------------------------------------------------------
# Backends that cannot apply a group
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [None, 'locked'])
async def test_unsupported_backend_refuses_grouped_spec(explicit):
    specs = _Specs([LOCKED, OPEN])
    with pytest.raises(SandboxError) as exc:
        await resolve_sandbox_spec(explicit, specs, _LOG)
    assert exc.value.status_code == 409
    assert 'restricted' in str(exc.value.detail)


@pytest.mark.asyncio
async def test_unsupported_backend_refuses_grouped_profile_spec():
    async def profile() -> str:
        return 'partner'

    with pytest.raises(SandboxError):
        await resolve_sandbox_spec(None, _Specs([OPEN, PARTNER]), _LOG, profile)


@pytest.mark.asyncio
async def test_ungrouped_and_supported_resolution_is_unchanged():
    specs = _Specs([OPEN, LOCKED])
    assert await resolve_sandbox_spec(None, specs, _LOG) is OPEN
    assert (
        await resolve_sandbox_spec('locked', specs, _LOG, supports_egress_groups=True)
        is LOCKED
    )


# ---------------------------------------------------------------------------
# RemoteSandboxService.start_sandbox
# ---------------------------------------------------------------------------


def _response(status_code: int, body: Any = None) -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.return_value = body if body is not None else {}
    response.text = ''
    if status_code >= 400:
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            'error', request=MagicMock(), response=response
        )
    else:
        response.raise_for_status.return_value = None
    return response


class _RuntimeApi:
    """Routes the service's runtime-api calls and records them."""

    def __init__(self, catalog: MagicMock, start: MagicMock):
        self.catalog = catalog
        self.start = start
        self.calls: list[tuple[str, str, dict | None]] = []

    async def request(self, method, url, headers=None, json=None, **kwargs):
        path = url[len(API_URL) :]
        self.calls.append((method, path, json))
        if path == '/api/egress-groups':
            return self.catalog
        if path == '/start':
            return self.start
        if path == '/stop':
            return _response(200, {})
        raise AssertionError(f'unexpected runtime-api call {method} {path}')

    def paths(self) -> list[str]:
        return [path for _, path, _ in self.calls]


def _runtime(**fields) -> dict[str, Any]:
    return {
        'runtime_id': 'rt-1',
        'session_id': 'sb-1',
        'status': 'starting',
        'url': 'https://rt-1.example.com',
        'session_api_key': 'key',
        **fields,
    }


CATALOG = _response(200, {'groups': ['restricted', 'partner-apis']})


def _service(specs: SandboxSpecService, api: _RuntimeApi) -> RemoteSandboxService:
    user_context = AsyncMock(spec=UserContext)
    user_context.get_user_id.return_value = 'user-1'
    db_session = AsyncMock(spec=AsyncSession)
    db_session.add = MagicMock()
    db_session.expunge = MagicMock()
    client = AsyncMock(spec=httpx.AsyncClient)
    client.request.side_effect = api.request
    service = RemoteSandboxService(
        sandbox_spec_service=specs,
        api_url=API_URL,
        api_key='api-key',
        web_url='https://web.example.com',
        resource_factor=1,
        runtime_class=None,
        start_sandbox_timeout=120,
        max_num_sandboxes=10,
        user_context=user_context,
        httpx_client=client,
        db_session=db_session,
    )
    service.pause_old_sandboxes = AsyncMock(return_value=[])
    # Daily quota metering is covered elsewhere; keep it out of these starts.
    service._reserve_daily_sandbox_quota = AsyncMock(return_value=False)
    return service


@pytest.fixture(autouse=True)
def _no_org_lookup():
    with patch(
        'openhands.app_server.sandbox.remote_sandbox_service.get_credential_org_id',
        new=AsyncMock(return_value=None),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize('spec', [LOCKED, PARTNER])
async def test_grouped_start_gets_a_fresh_pod_in_its_group(spec):
    api = _RuntimeApi(
        CATALOG,
        _response(200, _runtime(egress_group=spec.egress_group, from_warm_pool=False)),
    )
    service = _service(_Specs([OPEN, LOCKED, PARTNER]), api)

    info = await service.start_sandbox(spec.id, sandbox_id='sb-1')

    assert info.egress_group == spec.egress_group
    assert info.from_warm_pool is False
    # The catalog is checked before anything is started.
    assert api.paths() == ['/api/egress-groups', '/start']
    body = api.calls[1][2]
    # runtime-api resolves the group from the named config; it is never sent.
    assert 'egress_group' not in body
    assert body['warm_runtime_config_name'] == spec.id


@pytest.mark.asyncio
async def test_ungrouped_start_is_unchanged():
    api = _RuntimeApi(CATALOG, _response(200, _runtime(from_warm_pool=True)))
    service = _service(_Specs([OPEN, LOCKED]), api)

    info = await service.start_sandbox()

    assert api.paths() == ['/start']
    assert info.egress_group is None
    assert info.from_warm_pool is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'catalog, status_code',
    [
        (_response(404, {'detail': 'Not Found'}), 409),  # runtime-api too old
        (_response(200, {'groups': ['partner-apis']}), 409),  # unknown group
        (_response(200, {'groups': []}), 409),  # no catalog configured
        (_response(503, {'detail': 'malformed'}), 502),  # malformed catalog
    ],
)
async def test_grouped_start_refused_before_allocation(catalog, status_code):
    api = _RuntimeApi(catalog, _response(200, _runtime()))
    service = _service(_Specs([LOCKED]), api)

    with pytest.raises(SandboxError) as exc:
        await service.start_sandbox('locked')

    assert exc.value.status_code == status_code
    assert '/start' not in api.paths()
    service.db_session.add.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_api_refusal_is_reported_clearly():
    api = _RuntimeApi(
        CATALOG,
        _response(400, {'error': "Egress group 'restricted' is not configured"}),
    )
    service = _service(_Specs([LOCKED]), api)

    with pytest.raises(SandboxError) as exc:
        await service.start_sandbox('locked')

    assert exc.value.status_code == 409
    assert 'not configured' in exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'runtime_fields',
    [
        {'egress_group': 'restricted', 'from_warm_pool': True},  # warm pod
        {'from_warm_pool': False},  # runtime-api ignored the group
        {'egress_group': 'partner-apis', 'from_warm_pool': False},  # other group
        {'egress_group': 'restricted'},  # existing runtime returned as is
    ],
)
async def test_grouped_start_never_accepts_another_sandbox(runtime_fields):
    api = _RuntimeApi(CATALOG, _response(200, _runtime(**runtime_fields)))
    service = _service(_Specs([LOCKED]), api)

    with pytest.raises(SandboxError) as exc:
        await service.start_sandbox('locked', sandbox_id='sb-1')

    assert exc.value.status_code == 502
    assert ('POST', '/stop', {'runtime_id': 'rt-1'}) in api.calls
    stored = service.db_session.add.call_args.args[0]
    service.db_session.expunge.assert_called_once_with(stored)


@pytest.mark.asyncio
async def test_grouped_spec_without_config_name_is_refused():
    nameless = RemoteSandboxSpecInfo(
        id='img:1', command=None, egress_group='restricted'
    )
    api = _RuntimeApi(CATALOG, _response(200, _runtime()))
    service = _service(_Specs([nameless]), api)

    with pytest.raises(SandboxError):
        await service.start_sandbox('img:1')
    assert api.paths() == []


# ---------------------------------------------------------------------------
# Conversation reuse (grouping strategies) and Agent Profiles
# ---------------------------------------------------------------------------


def _running(sandbox_id: str, group: str | None = None) -> SandboxInfo:
    return SandboxInfo(
        id=sandbox_id,
        created_by_user_id='user-1',
        started_by=SandboxStartedBy.APP_CONVERSATION,
        sandbox_spec_id='open' if group is None else 'locked',
        status=SandboxStatus.RUNNING,
        session_api_key='k',
        egress_group=group,
    )


def _conversation_service(specs: SandboxSpecService, sandboxes, profile_spec=None):
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (
        LiveStatusAppConversationService,
    )
    from openhands.app_server.settings.settings_models import SandboxGroupingStrategy

    service = LiveStatusAppConversationService.__new__(LiveStatusAppConversationService)
    service.sandbox_spec_service = specs
    service.app_mode = 'oss'
    service.max_num_conversations_per_sandbox = 20
    user_context = AsyncMock(spec=UserContext)
    user_context.get_user_id.return_value = 'user-1'
    user_context.get_agent_profile_sandbox_spec_id.return_value = profile_spec
    service.user_context = user_context
    page = MagicMock(items=sandboxes, next_page_id=None)
    service.sandbox_service = MagicMock()
    service.sandbox_service.search_sandboxes = AsyncMock(return_value=page)
    service._get_sandbox_grouping_strategy = AsyncMock(
        return_value=SandboxGroupingStrategy.ADD_TO_ANY
    )
    service._get_conversation_counts_by_sandbox = AsyncMock(return_value={})
    return service


@pytest.fixture
def _no_credential_org():
    with patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_credential_org_id',
        new=AsyncMock(return_value=None),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize(
    'specs, profile',
    [
        ([LOCKED, OPEN], None),  # grouped default
        ([OPEN, PARTNER], AgentProfileSandboxSpec(spec_id='partner')),  # profile
    ],
)
async def test_grouped_start_never_reuses_a_running_sandbox(specs, profile):
    service = _conversation_service(
        _Specs(specs), [_running('ungrouped'), _running('same-group', 'restricted')]
    )
    assert await service._find_running_sandbox_for_user(profile) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_ungrouped_start_reuses_only_ungrouped_sandboxes():
    service = _conversation_service(
        _Specs([OPEN, LOCKED]),
        [_running('grouped', 'restricted'), _running('ungrouped')],
    )
    found = await service._find_running_sandbox_for_user(
        AgentProfileSandboxSpec(spec_id=None)
    )
    assert found is not None and found.id == 'ungrouped'


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_reuse_is_unchanged_without_groups():
    service = _conversation_service(_Specs([OPEN]), [_running('ungrouped')])
    found = await service._find_running_sandbox_for_user()
    assert found is not None and found.id == 'ungrouped'
    # No group anywhere: the effective spec is not even resolved.
    service.user_context.get_agent_profile_sandbox_spec_id.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_unresolvable_spec_does_not_reuse():
    specs = _Specs([OPEN, LOCKED])
    specs.get_default_sandbox_spec = AsyncMock(side_effect=SandboxError('down'))
    service = _conversation_service(specs, [_running('ungrouped')])
    assert await service._find_running_sandbox_for_user() is None
