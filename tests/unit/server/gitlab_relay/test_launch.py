"""Brokered GitLab launch and owner-resume checks (OHE-4328)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from openhands.app_server.app_conversation.app_conversation_models import (
    AdditionalRepositoryRequest,
    AppConversationStartRequest,
    BrokeredAutomationStart,
    ConversationTrigger,
    GitLabBrokerRequest,
)
from openhands.app_server.integrations.service_types import ProviderType
from server.gitlab_relay import launch
from server.gitlab_relay.launch import (
    BrokeredScope,
    GitLabBrokerError,
    gitlab_project_url,
    mint_lease_for_current_pod,
    plan_brokered_launch,
    reconfirm_after_owner_resume,
    refuse_direct_gitlab_in_enforced_org,
    relay_project_url,
    valid_project_path,
)
from server.gitlab_relay.runtime_identity import PodIdentity, PodIdentityUnavailable

USER = uuid.uuid4()
ORG = uuid.uuid4()
PROJECT = 'group/sub/project'


def _project(**overrides):
    project = {
        'id': 42,
        'path_with_namespace': PROJECT,
        'visibility': 'private',
        'permissions': {
            'project_access': {'access_level': 30},
            'group_access': None,
        },
    }
    project.update(overrides)
    return project


def _context(project=None, host=('https', 'GitLab.Example.com'), connected=True):
    service = SimpleNamespace(
        BASE_URL='https://gitlab.example.com/api/v4',
        _make_request=AsyncMock(return_value=(project or _project(), {})),
    )
    handler = Mock()
    handler.provider_tokens = {ProviderType.GITLAB: object()} if connected else {}
    handler.auth_provider_ids = {ProviderType.GITLAB: 9}
    handler.get_git_host = Mock(return_value=host)
    handler.get_service = Mock(return_value=service)
    context = SimpleNamespace(
        get_provider_handler=AsyncMock(return_value=handler),
        get_user_id=AsyncMock(return_value=str(USER)),
    )
    return context, service


def _request(**overrides):
    values = dict(
        selected_repository=PROJECT,
        git_provider=ProviderType.GITLAB,
        trigger=ConversationTrigger.GUI,
        gitlab_broker=GitLabBrokerRequest(project=PROJECT),
    )
    values.update(overrides)
    return AppConversationStartRequest(**values)


@pytest.fixture
def available(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')
    monkeypatch.setenv(
        'GITLAB_RELAY_BASE_URL', 'https://relay.internal/api/git-relay/gitlab'
    )
    with patch.object(
        launch, 'runtime_declares_pod_identity', new=AsyncMock(return_value=True)
    ) as declared:
        yield declared


def test_the_request_defaults_to_read_only():
    assert GitLabBrokerRequest(project=PROJECT).access == 'read'


def test_urls_carry_no_credential():
    assert relay_project_url('https://relay/x', 42, PROJECT) == (
        f'https://relay/x/p/42/{PROJECT}.git'
    )
    assert gitlab_project_url('gitlab.example.com', PROJECT) == (
        f'https://gitlab.example.com/{PROJECT}.git'
    )


@pytest.mark.parametrize(
    'path', ['project', 'group/../x', 'group/p.git', '/group/p', 'group/p/', 'a b/c']
)
def test_unsupported_project_paths(path):
    assert not valid_project_path(path)


async def test_brokered_automation_reuses_the_project_authorization(available):
    context, service = _context()
    saved = BrokeredAutomationStart(
        run_id=uuid.uuid4(), project_id=42, host='gitlab.example.com'
    )
    request = _request(
        trigger=ConversationTrigger.AUTOMATION,
        brokered_automation=saved,
        git_provider_id=9,
    )

    scope = await plan_brokered_launch(request, context, ORG, brokered_automation=saved)

    assert scope.project_id == 42
    assert scope.gitlab_host == 'gitlab.example.com'
    assert service._make_request.await_args.args[0].endswith('/projects/42')


async def test_a_confirmed_private_project_is_the_scope(available):
    context, service = _context()

    scope = await plan_brokered_launch(_request(), context, ORG)

    assert scope == BrokeredScope(
        user_id=USER,
        org_id=ORG,
        git_provider_id=9,
        gitlab_host='gitlab.example.com',
        project_id=42,
        project_path=PROJECT,
        access='read',
    )
    url = service._make_request.await_args.args[0]
    assert url == 'https://gitlab.example.com/api/v4/projects/group%2Fsub%2Fproject'


@pytest.mark.parametrize(
    ('env', 'declared', 'code'),
    [
        ({'GITLAB_RELAY_ENABLED': 'false'}, True, 'gitlab_relay_unavailable'),
        ({'GITLAB_RELAY_DIRECT_LISTENER': 'false'}, True, 'gitlab_relay_unavailable'),
        ({'GITLAB_RELAY_BASE_URL': 'http://relay'}, True, 'gitlab_relay_unavailable'),
        ({}, False, 'gitlab_relay_runtime_unsupported'),
    ],
)
async def test_nothing_is_brokered_without_the_deployment_pieces(
    available, monkeypatch, env, declared, code
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    available.return_value = declared
    context, service = _context()

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_brokered_launch(_request(), context, ORG)

    assert refused.value.status_code == 503
    assert refused.value.code == code
    service._make_request.assert_not_awaited()


@pytest.mark.parametrize(
    'overrides',
    [
        {'trigger': ConversationTrigger.REMOTE_API_KEY},
        {'trigger': ConversationTrigger.AUTOMATION},
        {'sandbox_id': 'existing'},
        {'parent_conversation_id': uuid.uuid4()},
        {
            'additional_repositories': [
                AdditionalRepositoryRequest(
                    repository='group/other', git_provider=ProviderType.GITLAB
                )
            ]
        },
        {'selected_repository': 'group/other'},
        {'git_provider': ProviderType.GITHUB},
    ],
    ids=[
        'api-key',
        'automation',
        'existing-sandbox',
        'child',
        'extra-repo',
        'other-repo',
        'other-provider',
    ],
)
async def test_only_a_new_interactive_one_project_start_is_brokered(
    available, overrides
):
    context, _ = _context()

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_brokered_launch(_request(**overrides), context, ORG)

    assert refused.value.status_code == 400


async def test_a_start_without_an_org_is_refused(available):
    context, _ = _context()

    with pytest.raises(GitLabBrokerError):
        await plan_brokered_launch(_request(), context, None)


@pytest.mark.parametrize(
    ('project', 'access', 'code'),
    [
        (_project(visibility='internal'), 'read', 'gitlab_relay_project_not_private'),
        (_project(visibility='public'), 'read', 'gitlab_relay_project_not_private'),
        (
            _project(path_with_namespace='Group/Sub/Project'),
            'read',
            'gitlab_relay_project_mismatch',
        ),
        (
            _project(permissions={'project_access': {'access_level': 10}}),
            'read',
            'gitlab_relay_role_insufficient',
        ),
        (
            _project(permissions={'project_access': {'access_level': 20}}),
            'read_write',
            'gitlab_relay_role_insufficient',
        ),
        (_project(permissions=None), 'read', 'gitlab_relay_role_insufficient'),
    ],
)
async def test_project_and_role_are_checked_with_the_users_authorization(
    available, project, access, code
):
    context, _ = _context(project=project)
    request = _request(
        gitlab_broker=GitLabBrokerRequest(project=PROJECT, access=access)
    )

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_brokered_launch(request, context, ORG)

    assert refused.value.code == code


async def test_a_group_developer_may_push(available):
    project = _project(
        permissions={'project_access': None, 'group_access': {'access_level': 40}}
    )
    context, _ = _context(project=project)
    request = _request(
        gitlab_broker=GitLabBrokerRequest(project=PROJECT, access='read_write')
    )

    scope = await plan_brokered_launch(request, context, ORG)

    assert scope.access == 'read_write'


async def test_plain_http_gitlab_is_refused(available):
    context, _ = _context(host=('http', 'gitlab.example.com'))

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_brokered_launch(_request(), context, ORG)

    assert refused.value.code == 'gitlab_relay_insecure_host'


async def test_an_unconnected_user_is_refused(available):
    context, _ = _context(connected=False)

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_brokered_launch(_request(), context, ORG)

    assert refused.value.code == 'gitlab_relay_not_connected'


def _scope():
    return BrokeredScope(
        user_id=USER,
        org_id=ORG,
        git_provider_id=None,
        gitlab_host='gitlab.example.com',
        project_id=42,
        project_path=PROJECT,
        access='read',
    )


async def test_no_lease_without_a_verified_pod():
    with (
        patch.object(
            launch,
            'lookup_pod_identity',
            new=AsyncMock(side_effect=PodIdentityUnavailable('none')),
        ),
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.mint',
            new=AsyncMock(),
        ) as mint,
    ):
        with pytest.raises(GitLabBrokerError) as refused:
            await mint_lease_for_current_pod(_scope(), 'sb-1', uuid.uuid4())

    assert refused.value.code == 'gitlab_relay_identity_unavailable'
    mint.assert_not_awaited()


async def test_the_lease_is_pinned_to_the_current_pod():
    conversation_id = uuid.uuid4()
    row = SimpleNamespace(id=uuid.uuid4())
    with (
        patch.object(
            launch,
            'lookup_pod_identity',
            new=AsyncMock(
                return_value=PodIdentity(
                    sandbox_id='sb-1', pod_uid='pod-7', pod_ip='10.0.0.7'
                )
            ),
        ),
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.mint',
            new=AsyncMock(return_value=('lease', row)),
        ) as mint,
    ):
        lease, _ = await mint_lease_for_current_pod(_scope(), 'sb-1', conversation_id)

    assert lease == 'lease'
    scope = mint.await_args.args[0]
    assert (scope.sandbox_id, scope.conversation_id, scope.project_id) == (
        'sb-1',
        conversation_id,
        42,
    )
    assert mint.await_args.kwargs['pod_uid'] == 'pod-7'


def test_direct_gitlab_is_refused_only_in_a_broker_only_org(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(ORG))

    with pytest.raises(GitLabBrokerError) as refused:
        refuse_direct_gitlab_in_enforced_org(ORG, [None, ProviderType.GITLAB])
    assert refused.value.status_code == 409
    refuse_direct_gitlab_in_enforced_org(ORG, [ProviderType.GITHUB, None])
    refuse_direct_gitlab_in_enforced_org(uuid.uuid4(), [ProviderType.GITLAB])


# --- owner resume -------------------------------------------------------------


def _latest(**overrides):
    values = dict(
        user_id=USER,
        org_id=ORG,
        conversation_id=uuid.uuid4(),
        git_provider_id=9,
        gitlab_host='gitlab.example.com',
        project_id=42,
        project_path=PROJECT,
        access='read_write',
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def resume_store(available):
    store = SimpleNamespace(
        get_sandbox_record=AsyncMock(
            return_value=SimpleNamespace(
                gitlab_access='brokered',
                created_by_user_id=str(USER),
                credential_org_id=ORG,
            )
        ),
        revoke_for_sandbox=AsyncMock(return_value=1),
        get_latest_for_sandbox=AsyncMock(return_value=_latest()),
    )
    with (
        patch('storage.gitlab_relay_lease_store.GitLabRelayLeaseStore', store),
        patch(
            'server.gitlab_relay.automation_attempt.is_automation_attempt',
            new=AsyncMock(return_value=False),
        ),
        patch(
            'server.services.secret_lookup_service.is_active_org_member',
            new=AsyncMock(return_value=True),
        ) as member,
    ):
        store.member = member
        yield store


async def test_owner_resume_reconfirms_the_project_by_id(resume_store):
    context, service = _context()

    scope, conversation_id = await reconfirm_after_owner_resume(
        context, 'sb-1', str(USER)
    )

    resume_store.revoke_for_sandbox.assert_awaited_once_with('sb-1')
    assert scope.access == 'read_write'
    assert scope.project_id == 42
    assert (
        conversation_id
        == resume_store.get_latest_for_sandbox.return_value.conversation_id
    )
    assert service._make_request.await_args.args[0].endswith('/projects/42')


async def test_a_resume_by_someone_else_only_revokes(resume_store):
    context, service = _context()

    assert await reconfirm_after_owner_resume(context, 'sb-1', 'someone-else') is None
    assert await reconfirm_after_owner_resume(context, 'sb-1', None) is None

    assert resume_store.revoke_for_sandbox.await_count == 2
    service._make_request.assert_not_awaited()


async def test_a_former_member_gets_no_new_lease(resume_store):
    resume_store.member.return_value = False
    context, service = _context()

    assert await reconfirm_after_owner_resume(context, 'sb-1', str(USER)) is None
    service._make_request.assert_not_awaited()


async def test_a_direct_sandbox_is_left_alone(resume_store):
    resume_store.get_sandbox_record.return_value.gitlab_access = 'direct'
    context, _ = _context()

    assert await reconfirm_after_owner_resume(context, 'sb-1', str(USER)) is None
    resume_store.revoke_for_sandbox.assert_not_awaited()


@pytest.mark.parametrize(
    ('project', 'host', 'code'),
    [
        (
            _project(path_with_namespace='group/moved'),
            None,
            'gitlab_relay_project_changed',
        ),
        (_project(visibility='internal'), None, 'gitlab_relay_project_not_private'),
        (
            _project(permissions={'project_access': {'access_level': 20}}),
            None,
            'gitlab_relay_role_insufficient',
        ),
        (_project(), ('https', 'other.example.com'), 'gitlab_relay_host_changed'),
    ],
)
async def test_owner_resume_stops_when_project_role_or_host_changed(
    resume_store, project, host, code
):
    context, _ = _context(project=project, host=host or ('https', 'gitlab.example.com'))

    with pytest.raises(GitLabBrokerError) as refused:
        await reconfirm_after_owner_resume(context, 'sb-1', str(USER))

    assert refused.value.code == code
    resume_store.revoke_for_sandbox.assert_awaited_once()


# --- OHE-4328 organization gate (ENABLE_GITLAB_RELAY) -------------------------


@pytest.fixture(autouse=True)
def org_gate():
    """Enabled for the tests above; the ones below set it."""
    with patch.object(
        launch, 'gitlab_relay_allowed_for_org', new=AsyncMock(return_value=True)
    ) as gate:
        yield gate


def _resume_store():
    return SimpleNamespace(
        get_sandbox_record=AsyncMock(
            return_value=SimpleNamespace(
                gitlab_access='brokered',
                created_by_user_id=str(USER),
                credential_org_id=ORG,
            )
        ),
        revoke_for_sandbox=AsyncMock(),
        get_latest_for_sandbox=AsyncMock(
            return_value=SimpleNamespace(
                user_id=USER,
                org_id=ORG,
                git_provider_id=9,
                gitlab_host='gitlab.example.com',
                project_id=42,
                project_path=PROJECT,
                access='read',
                conversation_id=uuid.uuid4(),
            )
        ),
    )


async def _resume(context, store):
    with (
        patch('storage.gitlab_relay_lease_store.GitLabRelayLeaseStore', store),
        patch(
            'server.gitlab_relay.automation_attempt.is_automation_attempt',
            new=AsyncMock(return_value=False),
        ),
        patch(
            'server.services.secret_lookup_service.is_active_org_member',
            new=AsyncMock(return_value=True),
        ),
    ):
        return await reconfirm_after_owner_resume(context, 'sb-1', str(USER))


async def test_a_fresh_start_is_refused_before_oauth_for_an_org_not_enabled(
    available, org_gate
):
    org_gate.return_value = False
    context, service = _context()

    with pytest.raises(GitLabBrokerError) as err:
        await plan_brokered_launch(_request(), context, ORG)

    assert err.value.status_code == 403
    assert err.value.code == 'gitlab_relay_org_not_enabled'
    org_gate.assert_awaited_once_with(ORG)
    context.get_provider_handler.assert_not_awaited()
    service._make_request.assert_not_awaited()


async def test_a_fresh_start_of_a_targeted_org_checks_the_gate(available, org_gate):
    context, _ = _context()

    scope = await plan_brokered_launch(_request(), context, ORG)

    assert scope.org_id == ORG
    org_gate.assert_awaited_once_with(ORG)


async def test_an_owner_resume_mints_nothing_once_the_org_is_disabled(
    available, org_gate
):
    org_gate.return_value = False
    context, service = _context()
    store = _resume_store()

    assert await _resume(context, store) is None

    store.revoke_for_sandbox.assert_awaited_once_with('sb-1')
    org_gate.assert_awaited_once_with(ORG)
    service._make_request.assert_not_awaited()


async def test_an_owner_resume_of_a_targeted_org_is_reconfirmed(available, org_gate):
    context, _ = _context()
    store = _resume_store()

    result = await _resume(context, store)

    assert result is not None
    scope, _conversation_id = result
    assert scope.project_id == 42
    store.revoke_for_sandbox.assert_awaited_once_with('sb-1')
    org_gate.assert_awaited_once_with(ORG)
