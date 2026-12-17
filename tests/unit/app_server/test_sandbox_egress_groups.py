"""Named egress groups on Sandbox Specs (PRD-224), app server side.

runtime-api owns the catalog and labels the pod; the app server must
- read a spec's group from runtime-api and never send one itself,
- refuse a grouped spec on a backend that cannot honor it, before allocation,
- check runtime-api can honor the group before starting, and refuse any
  answer that is not a fresh pod in that group,
- never reuse a running sandbox for a grouped start, nor a grouped sandbox
  for any other start,
- attach an explicit sandbox_id only when runtime-api's record of its group
  matches the group of the request's effective spec.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
    AppConversationStartTaskStatus,
)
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
from tests.jwt_support import make_jwt_service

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

    def __init__(
        self, catalog: MagicMock, start: MagicMock, session: MagicMock | None = None
    ):
        self.catalog = catalog
        self.start = start
        self.session = session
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
        if path.startswith('/sessions/') and self.session is not None:
            return self.session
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
    # An ordinary launch: no Agent Profile assigns a sandbox spec.
    user_context.get_agent_profile_sandbox_spec_id.return_value = None
    db_session = AsyncMock(spec=AsyncSession)
    db_session.scalar.return_value = None
    db_session.add = MagicMock()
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
        jwt_service=make_jwt_service(),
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
    service.db_session.delete.assert_awaited_once_with(stored)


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


# ---------------------------------------------------------------------------
# Trusted egress group of an existing sandbox (runtime-api backend)
# ---------------------------------------------------------------------------


def _verifying_service(session: MagicMock) -> RemoteSandboxService:
    service = _service(_Specs([OPEN, LOCKED]), _RuntimeApi(CATALOG, None, session))
    service._get_stored_sandbox = AsyncMock(return_value=MagicMock(id='sb-1'))
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'reported, expected',
    [('restricted', 'restricted'), ('partner-apis', 'partner-apis'), (None, None)],
)
async def test_verified_group_comes_from_the_runtime_record(reported, expected):
    service = _verifying_service(_response(200, _runtime(egress_group=reported)))
    assert await service.get_verified_egress_group('sb-1') == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'session',
    [
        _response(200, _runtime()),  # runtime-api that does not report groups
        _response(200, _runtime(egress_group=['restricted'])),  # malformed
        _response(500, {'error': 'boom'}),  # lookup failed
    ],
)
async def test_unverifiable_group_is_refused(session):
    with pytest.raises(SandboxError) as exc:
        await _verifying_service(session).get_verified_egress_group('sb-1')
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_unknown_sandbox_cannot_be_verified():
    service = _verifying_service(_response(200, _runtime(egress_group=None)))
    service._get_stored_sandbox = AsyncMock(return_value=None)
    with pytest.raises(SandboxError):
        await service.get_verified_egress_group('sb-1')


# ---------------------------------------------------------------------------
# Explicit sandbox_id on a conversation start (app, automation, child callers)
# ---------------------------------------------------------------------------

AUTOMATION = SandboxStartedBy.SANDBOX_API


def _existing(
    group: str | None,
    *,
    spec_id: str | None = None,
    started_by: SandboxStartedBy = SandboxStartedBy.APP_CONVERSATION,
    claimed: str | None = ...,  # type: ignore[assignment]
) -> SandboxInfo:
    """A sandbox the caller names; ``claimed`` is what its SandboxInfo shows."""
    return SandboxInfo(
        id='sb-1',
        created_by_user_id='user-1',
        started_by=started_by,
        sandbox_spec_id=spec_id or ('open' if group is None else 'locked'),
        status=SandboxStatus.RUNNING,
        session_api_key='k',
        egress_group=group if claimed is ... else claimed,
    )


def _attaching_service(
    specs: SandboxSpecService,
    sandbox: SandboxInfo,
    verified: str | None | Exception,
    parent_sandbox_id: str | None = None,
):
    service = _conversation_service(specs, [])
    service.sandbox_service.get_sandbox = AsyncMock(return_value=sandbox)
    service.sandbox_service.resume_sandbox = AsyncMock()
    if isinstance(verified, Exception):
        service.sandbox_service.get_verified_egress_group = AsyncMock(
            side_effect=verified
        )
    else:
        service.sandbox_service.get_verified_egress_group = AsyncMock(
            return_value=verified
        )
    parent = (
        MagicMock(sandbox_id=parent_sandbox_id)
        if parent_sandbox_id is not None
        else None
    )
    service.app_conversation_info_service = MagicMock()
    service.app_conversation_info_service.get_app_conversation_info = AsyncMock(
        return_value=parent
    )
    return service


async def _attach(service, profile=None, sandbox_id='sb-1', parent=False):
    request = AppConversationStartRequest(
        sandbox_id=sandbox_id,
        parent_conversation_id=uuid4() if parent else None,
    )
    task = AppConversationStartTask(created_by_user_id='user-1', request=request)
    return await service._wait_for_sandbox_start(
        task, profile_sandbox=profile
    ).__anext__()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('started_by', [SandboxStartedBy.APP_CONVERSATION, AUTOMATION])
async def test_ungrouped_sandbox_attaches_to_ungrouped_selection(started_by):
    service = _attaching_service(
        _Specs([OPEN, LOCKED]), _existing(None, started_by=started_by), None
    )

    task = await _attach(service, AgentProfileSandboxSpec(spec_id=None))

    assert task.status == AppConversationStartTaskStatus.WAITING_FOR_SANDBOX
    assert task.sandbox_id == 'sb-1'
    service.sandbox_service.get_verified_egress_group.assert_awaited_once_with('sb-1')


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_attach_is_unchanged_on_deployments_without_groups():
    service = _attaching_service(_Specs([OPEN]), _existing(None), None)

    task = await _attach(service)

    assert task.sandbox_id == 'sb-1'
    # No spec names a group and the sandbox claims none: runtime-api is not
    # asked for the sandbox's group. The profile is looked up once, to check
    # that a spec it assigns still resolves.
    service.sandbox_service.get_verified_egress_group.assert_not_called()
    service.user_context.get_agent_profile_sandbox_spec_id.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize(
    'specs, profile',
    [
        ([LOCKED, OPEN], AgentProfileSandboxSpec(spec_id=None)),  # grouped default
        ([OPEN, LOCKED], AgentProfileSandboxSpec(spec_id='locked')),  # profile
        ([OPEN, LOCKED], None),  # the user's own profile, looked up
    ],
)
@pytest.mark.parametrize('sandbox_group', [None, 'partner-apis'])
@pytest.mark.parametrize('started_by', [SandboxStartedBy.APP_CONVERSATION, AUTOMATION])
async def test_grouped_selection_refuses_ungrouped_or_other_group_sandbox(
    specs, profile, sandbox_group, started_by
):
    service = _attaching_service(
        _Specs([*specs, PARTNER]),
        _existing(sandbox_group, started_by=started_by),
        sandbox_group,
    )
    service.user_context.get_agent_profile_sandbox_spec_id.return_value = 'locked'

    with pytest.raises(SandboxError) as exc:
        await _attach(service, profile)

    assert exc.value.status_code == 409
    assert "requires egress group 'restricted'" in exc.value.detail
    service.sandbox_service.resume_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('specs', [[OPEN, LOCKED], [OPEN]])
@pytest.mark.parametrize('started_by', [SandboxStartedBy.APP_CONVERSATION, AUTOMATION])
async def test_grouped_sandbox_refused_for_ungrouped_selection(specs, started_by):
    # [OPEN] alone: the spec list no longer shows a group, but the sandbox's
    # runtime still has one.
    service = _attaching_service(
        _Specs(specs), _existing('restricted', started_by=started_by), 'restricted'
    )

    with pytest.raises(SandboxError) as exc:
        await _attach(service, AgentProfileSandboxSpec(spec_id=None))

    assert exc.value.status_code == 409
    assert "in egress group 'restricted'" in exc.value.detail
    service.sandbox_service.resume_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_trusted_group_wins_over_what_the_sandbox_info_shows():
    service = _attaching_service(
        _Specs([OPEN, LOCKED]), _existing(None, claimed=None), 'restricted'
    )

    with pytest.raises(SandboxError) as exc:
        await _attach(service, AgentProfileSandboxSpec(spec_id=None))

    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('profile_spec', ['locked', None])
async def test_unverifiable_sandbox_group_is_refused(profile_spec):
    service = _attaching_service(
        _Specs([OPEN, LOCKED]),
        _existing('restricted' if profile_spec else None),
        SandboxError('runtime-api does not report it', status_code=409),
    )

    with pytest.raises(SandboxError) as exc:
        await _attach(service, AgentProfileSandboxSpec(spec_id=profile_spec))

    assert exc.value.status_code == 409
    service.sandbox_service.resume_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_automation_attaches_to_its_profile_grouped_sandbox():
    # An automation run starts its sandbox with the Agent Profile's spec
    # (/sandboxes/start-with-agent-profile), then its conversation in it.
    service = _attaching_service(
        _Specs([OPEN, LOCKED]),
        _existing('restricted', started_by=AUTOMATION),
        'restricted',
    )

    task = await _attach(service, AgentProfileSandboxSpec(spec_id='locked'))

    assert task.sandbox_id == 'sb-1'


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_child_conversation_uses_its_parent_sandbox_spec():
    # The parent selected 'locked' explicitly; the default is ungrouped.
    service = _attaching_service(
        _Specs([OPEN, LOCKED]),
        _existing('restricted'),
        'restricted',
        parent_sandbox_id='sb-1',
    )

    task = await _attach(service, AgentProfileSandboxSpec(spec_id=None), parent=True)

    assert task.sandbox_id == 'sb-1'


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_child_naming_another_sandbox_uses_the_effective_spec():
    # A caller cannot borrow the parent route to attach a different sandbox.
    service = _attaching_service(
        _Specs([LOCKED, OPEN]),
        _existing(None),
        None,
        parent_sandbox_id='parent-sandbox',
    )

    with pytest.raises(SandboxError) as exc:
        await _attach(service, AgentProfileSandboxSpec(spec_id=None), parent=True)

    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_org_check_still_runs_before_the_group_check():
    service = _attaching_service(_Specs([OPEN, LOCKED]), _existing(None), None)
    service.sandbox_service.get_sandbox.return_value = _existing(None).model_copy(
        update={'credential_org_id': uuid4()}
    )

    with pytest.raises(SandboxError) as exc:
        await _attach(service)

    assert 'organization' in exc.value.detail
    service.sandbox_service.get_verified_egress_group.assert_not_called()


# ---------------------------------------------------------------------------
# An Agent Profile's assigned spec that no longer resolves
# ---------------------------------------------------------------------------

RETIRED = AgentProfileSandboxSpec(spec_id='retired')


async def _start(service, profile=None):
    task = AppConversationStartTask(
        created_by_user_id='user-1', request=AppConversationStartRequest()
    )
    return await service._wait_for_sandbox_start(
        task, profile_sandbox=profile
    ).__anext__()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('specs', [[OPEN, LOCKED], [OPEN]])
@pytest.mark.parametrize('profile', [RETIRED, None], ids=['snapshot', 'looked-up'])
async def test_missing_profile_spec_neither_reuses_nor_starts(specs, profile):
    # The assigned spec may have named a group: an ungrouped running sandbox,
    # or a fresh one on the default, would launch outside it.
    service = _conversation_service(
        _Specs(specs), [_running('ungrouped')], profile_spec='retired'
    )
    service.sandbox_service.start_sandbox = AsyncMock()

    with pytest.raises(SandboxError) as exc:
        await _start(service, profile)

    assert exc.value.status_code == 422
    assert exc.value.detail['code'] == 'agent_profile_sandbox_spec_unavailable'
    assert "'retired'" in exc.value.detail['message']
    service.sandbox_service.search_sandboxes.assert_not_called()
    service.sandbox_service.start_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_profile_without_a_spec_still_reuses_on_the_default():
    service = _conversation_service(_Specs([OPEN, LOCKED]), [_running('ungrouped')])
    service.sandbox_service.start_sandbox = AsyncMock()

    task = await _start(service, AgentProfileSandboxSpec(spec_id=None))

    assert task.sandbox_id == 'ungrouped'
    service.sandbox_service.start_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_explicit_spec_wins_over_a_missing_profile_spec(monkeypatch):
    monkeypatch.setenv('ENABLE_SANDBOX_SELECTOR', 'true')
    service = _conversation_service(_Specs([OPEN, LOCKED]), [_running('ungrouped')])
    service.sandbox_service.start_sandbox = AsyncMock(
        return_value=_running('fresh', 'restricted')
    )
    task = AppConversationStartTask(
        created_by_user_id='user-1',
        request=AppConversationStartRequest(sandbox_spec_id='locked'),
    )

    started = await service._wait_for_sandbox_start(
        task, profile_sandbox=RETIRED
    ).__anext__()

    assert started.sandbox_id == 'fresh'
    service.sandbox_service.search_sandboxes.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('profile', [RETIRED, None], ids=['snapshot', 'looked-up'])
async def test_missing_profile_spec_refuses_an_explicit_attach(profile):
    service = _attaching_service(_Specs([OPEN, LOCKED]), _existing(None), None)
    service.user_context.get_agent_profile_sandbox_spec_id.return_value = 'retired'

    with pytest.raises(SandboxError) as exc:
        await _attach(service, profile)

    assert exc.value.status_code == 422
    assert exc.value.detail['code'] == 'agent_profile_sandbox_spec_unavailable'
    service.sandbox_service.get_verified_egress_group.assert_not_called()
    service.sandbox_service.resume_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_child_on_its_parent_sandbox_ignores_a_missing_profile_spec():
    # The parent's start chose that sandbox's spec; the attach group check
    # still runs against it.
    service = _attaching_service(
        _Specs([OPEN, LOCKED]),
        _existing('restricted'),
        'restricted',
        parent_sandbox_id='sb-1',
    )

    task = await _attach(service, RETIRED, parent=True)

    assert task.sandbox_id == 'sb-1'
    service.sandbox_service.get_verified_egress_group.assert_awaited_once_with('sb-1')


# ---------------------------------------------------------------------------
# Backends known unable to apply groups keep the old profile spec fallback
# ---------------------------------------------------------------------------


def test_only_backends_known_unable_to_apply_groups_declare_it():
    from openhands.app_server.sandbox.docker_sandbox_service import (
        DockerSandboxService,
    )
    from openhands.app_server.sandbox.e2b_sandbox_service import E2BSandboxService
    from openhands.app_server.sandbox.k8s_agent_sandbox_service import (
        K8sAgentSandboxService,
    )
    from openhands.app_server.sandbox.process_sandbox_service import (
        ProcessSandboxService,
    )
    from openhands.app_server.sandbox.sandbox_service import SandboxService

    # Undeclared is unknown, and unknown is treated as able: it refuses.
    assert SandboxService.egress_group_support is None
    assert RemoteSandboxService.egress_group_support is True
    for backend in (
        DockerSandboxService,
        E2BSandboxService,
        K8sAgentSandboxService,
        ProcessSandboxService,
    ):
        assert backend.egress_group_support is False, backend.__name__


@pytest.mark.asyncio
async def test_profile_spec_fallback_uses_the_default_for_a_missing_profile_spec(
    caplog,
):
    spec = await resolve_sandbox_spec(
        None,
        _Specs([OPEN, LOCKED]),
        _LOG,
        AsyncMock(return_value='retired'),
        profile_spec_fallback=True,
    )

    assert spec.id == 'open'
    assert "'retired' not found; falling back" in caplog.text


@pytest.mark.asyncio
async def test_profile_spec_fallback_never_relaxes_an_explicit_spec():
    with pytest.raises(SandboxError, match='retired'):
        await resolve_sandbox_spec(
            'retired',
            _Specs([OPEN]),
            _LOG,
            AsyncMock(return_value=None),
            profile_spec_fallback=True,
        )


@pytest.mark.asyncio
async def test_profile_spec_fallback_still_refuses_a_grouped_default():
    with pytest.raises(SandboxError) as exc:
        await resolve_sandbox_spec(
            None,
            _Specs([LOCKED, OPEN]),
            _LOG,
            AsyncMock(return_value='retired'),
            profile_spec_fallback=True,
        )

    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize('specs', [[OPEN, LOCKED], [OPEN]], ids=['groups', 'none'])
@pytest.mark.parametrize(
    'catalog',
    [CATALOG, _response(200, {'groups': []}), _response(404, {})],
    ids=['catalog', 'empty-catalog', 'no-catalog'],
)
async def test_runtime_api_refuses_a_missing_profile_spec_whatever_the_catalog(
    specs, catalog
):
    api = _RuntimeApi(catalog, _response(200, _runtime()))
    service = _service(_Specs(specs), api)
    service.user_context.get_agent_profile_sandbox_spec_id.return_value = 'retired'
    service._reserve_daily_sandbox_quota = AsyncMock(return_value=True)
    service._release_daily_sandbox_quota = AsyncMock()

    with pytest.raises(SandboxError) as exc:
        await service.start_sandbox()

    assert exc.value.status_code == 422
    assert exc.value.detail['code'] == 'agent_profile_sandbox_spec_unavailable'
    assert api.paths() == []
    service.db_session.add.assert_not_called()
    service._reserve_daily_sandbox_quota.assert_not_awaited()
    service._release_daily_sandbox_quota.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('specs', [[OPEN, LOCKED], [OPEN]], ids=['groups', 'none'])
async def test_unsupported_backend_reuses_on_the_default_for_a_missing_profile_spec(
    specs,
):
    service = _conversation_service(
        _Specs(specs), [_running('ungrouped')], profile_spec='retired'
    )
    service.sandbox_service.egress_group_support = False
    service.sandbox_service.start_sandbox = AsyncMock()

    task = await _start(service, RETIRED)

    assert task.sandbox_id == 'ungrouped'
    service.sandbox_service.start_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_unsupported_backend_starts_for_a_missing_profile_spec():
    service = _conversation_service(_Specs([OPEN, LOCKED]), [], profile_spec='retired')
    service.sandbox_service.egress_group_support = False
    service.sandbox_service.start_sandbox = AsyncMock(return_value=_running('fresh'))

    task = await _start(service, RETIRED)

    assert task.sandbox_id == 'fresh'
    # The backend resolves the spec, with the same fallback.
    start = service.sandbox_service.start_sandbox.await_args
    assert start.kwargs['profile_sandbox'] == RETIRED


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
@pytest.mark.parametrize('support', [True, None, 'undeclared'])
async def test_runtime_api_or_undeclared_backend_refuses_a_missing_profile_spec(
    support,
):
    # [OPEN] alone: no spec names a group, and that is no reason to relax.
    service = _conversation_service(
        _Specs([OPEN]), [_running('ungrouped')], profile_spec='retired'
    )
    if support == 'undeclared':
        del service.sandbox_service.egress_group_support
    else:
        service.sandbox_service.egress_group_support = support
    service.sandbox_service.start_sandbox = AsyncMock()

    with pytest.raises(SandboxError) as exc:
        await _start(service, RETIRED)

    assert exc.value.status_code == 422
    service.sandbox_service.search_sandboxes.assert_not_called()
    service.sandbox_service.start_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_unsupported_backend_attach_falls_back_and_keeps_the_group_check():
    # The missing profile spec resolves to the ungrouped default, so a
    # grouped sandbox is still refused.
    service = _attaching_service(
        _Specs([OPEN, LOCKED]), _existing('restricted'), 'restricted'
    )
    service.sandbox_service.egress_group_support = False
    service.user_context.get_agent_profile_sandbox_spec_id.return_value = 'retired'

    with pytest.raises(SandboxError) as exc:
        await _attach(service, RETIRED)

    assert exc.value.status_code == 409
    service.sandbox_service.get_verified_egress_group.assert_awaited_once_with('sb-1')
    service.sandbox_service.resume_sandbox.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures('_no_credential_org')
async def test_unsupported_backend_attaches_an_ungrouped_sandbox_on_the_fallback():
    service = _attaching_service(_Specs([OPEN, LOCKED]), _existing(None), None)
    service.sandbox_service.egress_group_support = False

    task = await _attach(service, RETIRED)

    assert task.sandbox_id == 'sb-1'
    service.sandbox_service.get_verified_egress_group.assert_awaited_once_with('sb-1')


# ---------------------------------------------------------------------------
# A refused grouped start leaves no sandbox row behind
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_api_refusal_drops_the_pending_sandbox_row():
    api = _RuntimeApi(
        CATALOG,
        _response(400, {'error': "Egress group 'restricted' is not configured"}),
    )
    service = _service(_Specs([LOCKED]), api)
    service._reserve_daily_sandbox_quota = AsyncMock(return_value=True)
    service._release_daily_sandbox_quota = AsyncMock()

    with pytest.raises(SandboxError) as exc:
        await service.start_sandbox('locked')

    assert exc.value.status_code == 409
    stored = service.db_session.add.call_args.args[0]
    # Committed with its webhook key hash, so it is deleted, not just detached.
    service.db_session.delete.assert_awaited_once_with(stored)
    service._release_daily_sandbox_quota.assert_awaited_once_with('user-1')
