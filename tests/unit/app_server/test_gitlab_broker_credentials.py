"""Brokered GitLab (OHE-4328) in the app server: a brokered sandbox, or one in
a broker-only org, receives no GitLab credential by any path; legacy and new
GitLab grants are judged server-side; the relay is wired for the initial clone.
"""

import json
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationStartRequest,
    AppConversationStartTask,
)
from openhands.app_server.app_conversation.app_conversation_service_base import (
    AppConversationServiceBase,
)
from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
    LiveStatusAppConversationService,
    _gitlab_grant_claims,
    _mint_git_credential_access_tokens_for_user,
    _with_gitlab_relay_lease,
)
from openhands.app_server.errors import SandboxError
from openhands.app_server.event_callback import webhook_router
from openhands.app_server.integrations.provider import ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox import sandbox_router
from openhands.app_server.sandbox.remote_sandbox_service import RemoteSandboxService
from openhands.app_server.sandbox.sandbox_models import SandboxStatus
from openhands.app_server.sandbox.sandbox_store import SandboxGitLabAccess
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.user.user_models import NamedOAuthSecret, NamedOAuthSecrets

GITLAB_SECRET = 'glpat-must-not-reach-the-sandbox'
GITHUB_SECRET = 'ghp-still-delivered'
LEASE = 'opaque-relay-lease'


@pytest.fixture
def beta_on(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')


@pytest.fixture
def beta_off(monkeypatch):
    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)


def _user_auth():
    user_auth = Mock()
    user_auth.get_user_id = AsyncMock(return_value='user-1')
    user_auth.get_provider_tokens = AsyncMock(
        return_value=MappingProxyType(
            {
                ProviderType.GITHUB: ProviderToken(token=SecretStr(GITHUB_SECRET)),
                ProviderType.GITLAB: ProviderToken(
                    token=SecretStr(GITLAB_SECRET), host='gitlab.example.com'
                ),
            }
        )
    )
    user_auth.get_secrets = AsyncMock(return_value=None)
    user_auth.get_named_oauth_secrets = AsyncMock(
        return_value=NamedOAuthSecrets(
            secrets=[
                NamedOAuthSecret(
                    secret_name='GITLAB_OAUTH', oauth_provider_id=1, description='gl'
                ),
                NamedOAuthSecret(
                    secret_name='JIRA_OAUTH', oauth_provider_id=2, description='jira'
                ),
            ]
        )
    )
    user_auth.get_named_oauth_secret_value = AsyncMock(return_value='oauth-token')
    return user_auth


@pytest.fixture
def gitlab_oauth_is_provider_1():
    with patch(
        'server.gitlab_relay.policy.is_gitlab_oauth_provider',
        new=AsyncMock(side_effect=lambda provider_id: provider_id == 1),
    ):
        yield


# --- the user context withholds every GitLab credential once scoped --------


async def test_an_unscoped_context_is_unchanged(beta_off):
    context = AuthUserContext(user_auth=_user_auth())

    env = await context.get_provider_tokens(as_env_vars=True)

    assert env == {'GITHUB_TOKEN': GITHUB_SECRET, 'GITLAB_TOKEN': GITLAB_SECRET}
    assert context.gitlab_sandbox_id is None
    assert not context.gitlab_credentials_suppressed


async def test_a_direct_scope_keeps_gitlab(beta_on):
    context = AuthUserContext(user_auth=_user_auth())

    context.scope_gitlab_credentials('sb-1', suppressed=False)

    env = await context.get_provider_tokens(as_env_vars=True)
    assert 'GITLAB_TOKEN' in env
    assert context.gitlab_sandbox_id == 'sb-1'


async def test_a_suppressed_scope_yields_no_gitlab_credential(
    beta_on, gitlab_oauth_is_provider_1
):
    context = AuthUserContext(user_auth=_user_auth())
    cached = await context.get_provider_handler()
    assert ProviderType.GITLAB in cached.provider_tokens

    context.scope_gitlab_credentials('sb-1', suppressed=True)

    tokens = await context.get_provider_tokens()
    env = await context.get_provider_tokens(as_env_vars=True)
    handler = await context.get_provider_handler()
    assert ProviderType.GITLAB not in tokens
    assert env == {'GITHUB_TOKEN': GITHUB_SECRET}
    assert handler is not cached
    assert ProviderType.GITLAB not in handler.provider_tokens
    assert await context.get_latest_token(ProviderType.GITLAB) is None
    try:
        url = await context.get_authenticated_git_url(
            'group/project', specified_provider=ProviderType.GITLAB
        )
    except Exception:
        url = ''
    assert GITLAB_SECRET not in url
    named = await context.get_named_oauth_secrets()
    assert [s.secret_name for s in named.secrets] == ['JIRA_OAUTH']
    assert await context.get_named_oauth_secret_value(1) is None
    assert await context.get_named_oauth_secret_value(2) == 'oauth-token'


async def test_suppression_is_never_lifted(beta_on):
    context = AuthUserContext(user_auth=_user_auth())
    context.scope_gitlab_credentials('sb-1', suppressed=True)

    context.scope_gitlab_credentials('sb-1', suppressed=False)

    assert context.gitlab_credentials_suppressed


# --- GitLab grants name their sandbox ---------------------------------------


def _mint_context(sandbox_id):
    handler = Mock()
    handler.provider_tokens = {
        ProviderType.GITHUB: object(),
        ProviderType.GITLAB: object(),
    }
    handler.auth_provider_ids = {}
    return SimpleNamespace(
        gitlab_sandbox_id=sandbox_id,
        get_user_id=AsyncMock(return_value='user-1'),
        get_provider_handler=AsyncMock(return_value=handler),
    )


def _jwt_service():
    jwt_service = Mock()
    jwt_service.create_jws_token = Mock(
        side_effect=lambda payload, expires_in, audience: json.dumps(payload)
    )
    return jwt_service


async def test_new_gitlab_grants_name_their_sandbox(beta_on):
    tokens = await _mint_git_credential_access_tokens_for_user(
        _mint_context('sb-1'), _jwt_service(), 'https://app/secrets'
    )

    payloads = {key: json.loads(value) for key, value in tokens.items()}
    assert payloads['gitlab'] == {
        'user_id': 'user-1',
        'provider_type': 'gitlab',
        'sandbox_id': 'sb-1',
    }
    assert payloads['github'] == {'user_id': 'user-1', 'provider_type': 'github'}


async def test_grants_name_their_sandbox_with_the_beta_off_too(beta_off):
    """The exchange tells a direct sandbox from a brokered one by this claim,
    so it is minted whatever the deployment switch says."""
    tokens = await _mint_git_credential_access_tokens_for_user(
        _mint_context('sb-1'), _jwt_service(), 'https://app/secrets'
    )

    assert json.loads(tokens['gitlab']) == {
        'user_id': 'user-1',
        'provider_type': 'gitlab',
        'sandbox_id': 'sb-1',
    }


async def test_grants_of_an_unbound_context_are_unchanged(beta_off):
    tokens = await _mint_git_credential_access_tokens_for_user(
        _mint_context(None), _jwt_service(), 'https://app/secrets'
    )

    assert json.loads(tokens['gitlab']) == {
        'user_id': 'user-1',
        'provider_type': 'gitlab',
    }


def test_claims_need_a_known_sandbox(beta_on):
    assert _gitlab_grant_claims(SimpleNamespace(gitlab_sandbox_id=None)) == {}
    assert _gitlab_grant_claims(Mock()) == {}


def test_the_lease_is_masked_like_the_helper_jwts():
    assert _with_gitlab_relay_lease({'github': 'jwt'}, None) == {'github': 'jwt'}
    assert _with_gitlab_relay_lease({'github': 'jwt'}, LEASE) == {
        'github': 'jwt',
        'gitlab-relay': LEASE,
    }
    secrets: dict = {}
    LiveStatusAppConversationService._register_git_credential_access_token_secrets(
        secrets, {'gitlab-relay': LEASE}
    )
    [name] = secrets
    assert name == 'OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITLAB_RELAY'
    assert secrets[name].value.get_secret_value() == LEASE


# --- the exchange endpoint judges every GitLab grant ------------------------


@pytest.mark.parametrize(
    ('payload', 'sandbox_id'),
    [
        ({'provider_type': 'gitlab', 'sandbox_id': 'sb-brokered'}, 'sb-brokered'),
        ({'provider_type': 'gitlab'}, None),
        ({'oauth_provider_id': 1, 'sandbox_id': 'sb-brokered'}, 'sb-brokered'),
        ({'oauth_provider_id': 1}, None),
    ],
)
async def test_the_exchange_still_judges_gitlab_grants_with_the_beta_off(
    beta_off, gitlab_oauth_is_provider_1, payload, sandbox_id
):
    """Rollback: both credential paths (provider token and named OAuth) keep
    asking the persisted-mode policy after the kill switch is turned off."""
    with patch(
        'server.gitlab_relay.policy.gitlab_grant_allowed',
        new=AsyncMock(return_value=False),
    ) as policy:
        assert not await webhook_router._gitlab_grant_allowed(payload, 'u')

    from server.gitlab_relay.policy import GitLabGrantScope

    policy.assert_awaited_once_with(
        'u', sandbox_id=sandbox_id, org_id=None, scope=GitLabGrantScope.USER
    )


async def test_a_brokered_named_oauth_grant_reads_no_token_with_the_beta_off(
    beta_off, gitlab_oauth_is_provider_1
):
    jwt_service = Mock()
    jwt_service.verify_jws_token = Mock(
        return_value={
            'user_id': 'u',
            'oauth_provider_id': 1,
            'sandbox_id': 'sb-brokered',
        }
    )
    with (
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
            new=AsyncMock(
                return_value=SimpleNamespace(
                    gitlab_access=SandboxGitLabAccess.BROKERED.value,
                    created_by_user_id='u',
                    credential_org_id=None,
                )
            ),
        ),
        patch.object(webhook_router, '_resolve_user_context', new=AsyncMock()) as ctx,
    ):
        with pytest.raises(HTTPException) as refused:
            await webhook_router.get_secret(
                access_token='lookup-jwt', jwt_service=jwt_service
            )

    assert refused.value.status_code == 403
    ctx.assert_not_awaited()


async def test_an_org_bound_saved_gitlab_token_is_judged(beta_off):
    with patch(
        'server.gitlab_relay.policy.gitlab_grant_allowed',
        new=AsyncMock(return_value=False),
    ) as policy:
        assert not await webhook_router._gitlab_grant_allowed(
            {'secret_name': 'gitlab_token'}, 'u', org_id='org-1'
        )
        assert await webhook_router._gitlab_grant_allowed(
            {'secret_name': 'JIRA_TOKEN'}, 'u', org_id='org-1'
        )

    from server.gitlab_relay.policy import GitLabGrantScope

    policy.assert_awaited_once_with(
        'u', sandbox_id=None, org_id='org-1', scope=GitLabGrantScope.ORG
    )


async def test_other_providers_are_not_judged(beta_on):
    with patch(
        'server.gitlab_relay.policy.gitlab_grant_allowed', new=AsyncMock()
    ) as policy:
        assert await webhook_router._gitlab_grant_allowed(
            {'provider_type': 'github'}, 'u'
        )
    policy.assert_not_awaited()


@pytest.mark.parametrize(
    ('payload', 'sandbox_id'),
    [
        ({'provider_type': 'gitlab'}, None),  # a legacy helper or lookup grant
        ({'provider_type': 'gitlab', 'sandbox_id': 'sb-1'}, 'sb-1'),
        ({'oauth_provider_id': 1}, None),
    ],
)
async def test_gitlab_grants_follow_the_policy(
    beta_on, gitlab_oauth_is_provider_1, payload, sandbox_id
):
    with patch(
        'server.gitlab_relay.policy.gitlab_grant_allowed',
        new=AsyncMock(return_value=False),
    ) as policy:
        assert not await webhook_router._gitlab_grant_allowed(payload, 'u')

    from server.gitlab_relay.policy import GitLabGrantScope

    policy.assert_awaited_once_with(
        'u', sandbox_id=sandbox_id, org_id=None, scope=GitLabGrantScope.USER
    )


async def test_a_malformed_sandbox_claim_is_refused(beta_on):
    assert not await webhook_router._gitlab_grant_allowed(
        {'provider_type': 'gitlab', 'sandbox_id': 7}, 'u'
    )


async def test_a_refused_grant_reads_no_token(beta_on):
    jwt_service = Mock()
    jwt_service.verify_jws_token = Mock(
        return_value={'user_id': 'u', 'provider_type': 'gitlab'}
    )
    with (
        patch(
            'server.gitlab_relay.policy.gitlab_grant_allowed',
            new=AsyncMock(return_value=False),
        ),
        patch.object(webhook_router, '_resolve_user_context', new=AsyncMock()) as ctx,
    ):
        with pytest.raises(HTTPException) as refused:
            await webhook_router.get_secret(
                access_token='helper-jwt', jwt_service=jwt_service
            )

    assert refused.value.status_code == 403
    ctx.assert_not_awaited()


# --- the sandbox's own secret lookups ---------------------------------------


async def test_a_brokered_sandbox_cannot_look_up_gitlab_token(beta_on):
    sandbox_info = SimpleNamespace(id='sb-1', created_by_user_id='user-1')
    with (
        patch.object(
            sandbox_router,
            '_get_user_context',
            new=AsyncMock(return_value=AuthUserContext(user_auth=_user_auth())),
        ),
        patch(
            'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
            new=AsyncMock(return_value=True),
        ),
    ):
        names = await sandbox_router.list_secret_names(sandbox_info=sandbox_info)
        with pytest.raises(HTTPException) as missing:
            await sandbox_router.get_secret_value(
                'GITLAB_TOKEN', sandbox_info=sandbox_info
            )
        with pytest.raises(HTTPException):
            await sandbox_router.get_secret_value(
                'gitlab_token', sandbox_info=sandbox_info
            )
        github = await sandbox_router.get_secret_value(
            'GITHUB_TOKEN', sandbox_info=sandbox_info
        )

    assert [item.name for item in names.secrets] == ['GITHUB_TOKEN']
    assert missing.value.status_code == 404
    assert github.body == GITHUB_SECRET.encode()


async def test_a_direct_sandbox_keeps_its_gitlab_token(beta_on):
    sandbox_info = SimpleNamespace(id='sb-1', created_by_user_id='user-1')
    with (
        patch.object(
            sandbox_router,
            '_get_user_context',
            new=AsyncMock(return_value=AuthUserContext(user_auth=_user_auth())),
        ),
        patch(
            'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
            new=AsyncMock(return_value=False),
        ),
    ):
        response = await sandbox_router.get_secret_value(
            'GITLAB_TOKEN', sandbox_info=sandbox_info
        )

    assert response.body == GITLAB_SECRET.encode()


# --- the relay is wired before the initial clone ----------------------------


def _workspace(exit_code=0):
    workspace = Mock()
    workspace.working_dir = '/workspace/project'
    workspace.execute_command = AsyncMock(
        return_value=SimpleNamespace(exit_code=exit_code, stdout='', stderr='')
    )
    return workspace


RELAY_URL = 'https://relay.internal:8443/api/git-relay/gitlab/p/42/group/project.git'
CLONE_URL = 'https://gitlab.example.com/group/project.git'


def _shell_commands(workspace):
    """Each ``execute_command`` call as its ``&&``-joined simple commands, each
    tokenized as a POSIX shell would (quotes removed, operators as tokens), so
    assertions see argument values and not one quoting style."""
    import shlex

    parsed = []
    for call in workspace.execute_command.await_args_list:
        lexer = shlex.shlex(call.args[0], posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        commands: list[list[str]] = [[]]
        for token in lexer:
            if token == '&&':
                commands.append([])
            else:
                commands[-1].append(token)
        parsed.append(commands)
    return parsed


def _git_config_calls(commands):
    """The ``git config`` argument vectors, in order, braces and ``||`` dropped."""
    calls = []
    for argv in commands:
        if 'git' not in argv:
            continue
        argv = argv[argv.index('git') :]
        if '||' in argv:
            argv = argv[: argv.index('||')]
        calls.append(argv)
    return calls


async def test_the_relay_setup_keeps_the_lease_out_of_commands_and_config():
    service = SimpleNamespace(_upload_secret_file=AsyncMock(return_value=True))
    workspace = _workspace()

    await AppConversationServiceBase._configure_gitlab_relay(
        service, workspace, RELAY_URL, CLONE_URL, LEASE
    )

    # The lease travels only through the file upload, to tmpfs.
    service._upload_secret_file.assert_awaited_once_with(
        workspace, '/dev/shm/openhands-gitlab-relay/lease', LEASE
    )
    raw = [call.args[0] for call in workspace.execute_command.await_args_list]
    assert all(LEASE not in command for command in raw)
    setup, configure = _shell_commands(workspace)
    assert all(LEASE not in arg for argv in setup + configure for arg in argv)

    # Setup: a private lease directory and an executable helper; no git config.
    assert ['chmod', '700', '$lease_dir'] in setup
    assert not _git_config_calls(setup)

    # Then the lease file is tightened and git is pointed at the relay.
    assert configure[0] == ['chmod', '600', '/dev/shm/openhands-gitlab-relay/lease']
    origin = 'https://relay.internal:8443'
    helper_key = f'credential.{origin}.helper'
    assert _git_config_calls(configure) == [
        ['git', 'config', '--global', '--unset-all', helper_key],
        # An empty helper resets any inherited for the origin ...
        ['git', 'config', '--global', '--add', helper_key, ''],
        # ... then only the relay helper, read from the lease file at use time.
        ['git', 'config', '--global', '--add', helper_key, '!"$helper"'],
        [
            'git',
            'config',
            '--global',
            f'credential.{origin}.username',
            'openhands-relay',
        ],
        ['git', 'config', '--global', f'http.{origin}/.followRedirects', 'false'],
        [
            'git',
            'config',
            '--global',
            '--replace-all',
            f'url.{RELAY_URL}.insteadOf',
            CLONE_URL,
        ],
    ]
    # The unset may find nothing to remove; that must not fail the chain.
    unset = next(argv for argv in configure if '--unset-all' in argv)
    assert unset[-4:] == ['||', 'true', ';', '}']


@pytest.mark.parametrize(
    ('uploaded', 'exit_code'), [(False, 0), (True, 1)], ids=['upload', 'git-config']
)
async def test_a_failed_relay_setup_fails_the_start(uploaded, exit_code):
    service = SimpleNamespace(_upload_secret_file=AsyncMock(return_value=uploaded))

    with pytest.raises(ValueError):
        await AppConversationServiceBase._configure_gitlab_relay(
            service, _workspace(exit_code), RELAY_URL, CLONE_URL, LEASE
        )


async def test_an_incomplete_relay_setup_is_refused():
    service = SimpleNamespace(_upload_secret_file=AsyncMock(return_value=True))

    with pytest.raises(ValueError):
        await AppConversationServiceBase._configure_gitlab_relay(
            service, _workspace(), RELAY_URL, CLONE_URL, None
        )
    service._upload_secret_file.assert_not_awaited()


# --- OHE-4328 relay CA scoped to the relay URL --------------------------------

_SANDBOX_CA = '/etc/openhands/ca-bundle/ca-bundle.crt'


def _recording_workspace():
    ok = SimpleNamespace(exit_code=0, stdout='', stderr='')
    return SimpleNamespace(execute_command=AsyncMock(return_value=ok))


async def _configure_relay(workspace):
    service = SimpleNamespace(_upload_secret_file=AsyncMock(return_value=True))
    await AppConversationServiceBase._configure_gitlab_relay(
        service, workspace, RELAY_URL, CLONE_URL, LEASE
    )
    return service


async def test_the_relay_ca_applies_to_the_relay_url_only(monkeypatch):
    import shlex

    monkeypatch.setenv('GITLAB_RELAY_SANDBOX_CA_FILE', _SANDBOX_CA)
    workspace = _recording_workspace()

    await _configure_relay(workspace)

    configure = workspace.execute_command.await_args_list[-1].args[0]
    key = shlex.quote(f'http.{RELAY_URL}.sslCAInfo')
    assert f'test -r {shlex.quote(_SANDBOX_CA)}' in configure
    assert f'--replace-all {key} {shlex.quote(_SANDBOX_CA)}' in configure
    # Never the unscoped key or a sandbox-wide env var.
    assert 'http.sslCAInfo' not in configure
    assert 'GIT_SSL_CAINFO' not in configure
    # Same chain as the insteadOf rewrite, so it precedes clone/fetch/push.
    assert 'insteadOf' in configure


async def test_without_the_env_git_trust_is_unchanged(monkeypatch):
    monkeypatch.delenv('GITLAB_RELAY_SANDBOX_CA_FILE', raising=False)
    workspace = _recording_workspace()

    await _configure_relay(workspace)

    for call in workspace.execute_command.await_args_list:
        assert 'sslCAInfo' not in call.args[0]


@pytest.mark.parametrize(
    'value', ['ca-bundle.crt', '/etc/ca.crt\n--global', '/etc/my ca.crt']
)
async def test_an_unusable_relay_ca_path_fails_before_any_command(monkeypatch, value):
    monkeypatch.setenv('GITLAB_RELAY_SANDBOX_CA_FILE', value)
    workspace = _recording_workspace()
    service = SimpleNamespace(_upload_secret_file=AsyncMock(return_value=True))

    with pytest.raises(ValueError):
        await AppConversationServiceBase._configure_gitlab_relay(
            service, workspace, RELAY_URL, CLONE_URL, LEASE
        )
    service._upload_secret_file.assert_not_awaited()
    workspace.execute_command.assert_not_awaited()


async def test_the_initial_clone_takes_the_plain_url_through_the_relay():
    task = AppConversationStartTask(
        created_by_user_id='user-1',
        request=AppConversationStartRequest(
            selected_repository='group/project', git_provider=ProviderType.GITLAB
        ),
    )
    task._gitlab_relay_clone_url = CLONE_URL
    service = SimpleNamespace(
        _configure_git_user_settings=AsyncMock(),
        _configure_gpg_signing=AsyncMock(),
        _clone_repository=AsyncMock(return_value=True),
        user_context=SimpleNamespace(
            get_user_info=AsyncMock(return_value=SimpleNamespace(git_full_clone=False)),
            get_authenticated_git_url=AsyncMock(
                side_effect=AssertionError('no authenticated GitLab URL')
            ),
        ),
    )

    await AppConversationServiceBase.clone_or_init_git_repo(service, task, _workspace())

    assert service._clone_repository.await_args.args[1] == CLONE_URL


# --- sandboxes ---------------------------------------------------------------


def _start_task(**request):
    return AppConversationStartTask(
        created_by_user_id='user-1', request=AppConversationStartRequest(**request)
    )


async def test_a_brokered_start_always_creates_a_brokered_sandbox():
    sandbox_service = Mock(spec=RemoteSandboxService)
    sandbox_service.start_sandbox = AsyncMock(
        return_value=SimpleNamespace(
            id='sb-new', from_warm_pool=False, status=SandboxStatus.STARTING
        )
    )
    service = SimpleNamespace(
        sandbox_service=sandbox_service,
        _find_running_sandbox_for_user=AsyncMock(
            side_effect=AssertionError('never reuses')
        ),
    )
    task = _start_task()

    stream = LiveStatusAppConversationService._wait_for_sandbox_start(
        service, task, gitlab_brokered=True
    )
    await stream.__anext__()
    await stream.aclose()

    assert task.sandbox_id == 'sb-new'
    kwargs = sandbox_service.start_sandbox.await_args.kwargs
    assert kwargs['gitlab_access'] == SandboxGitLabAccess.BROKERED


async def test_a_brokered_start_needs_the_runtime_api_backend():
    service = SimpleNamespace(sandbox_service=Mock())

    stream = LiveStatusAppConversationService._wait_for_sandbox_start(
        service, _start_task(), gitlab_brokered=True
    )
    with pytest.raises(SandboxError):
        await stream.__anext__()


async def test_no_other_start_joins_a_brokered_sandbox(beta_on):
    sandbox_info = SimpleNamespace(id='sb-brokered', credential_org_id=None)
    service = SimpleNamespace(
        sandbox_service=SimpleNamespace(
            get_sandbox=AsyncMock(return_value=sandbox_info)
        ),
        user_context=Mock(),
        app_mode='oss',
    )
    with (
        patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.get_credential_org_id',
            new=AsyncMock(return_value=None),
        ),
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
            new=AsyncMock(return_value=SimpleNamespace(gitlab_access='brokered')),
        ),
    ):
        stream = LiveStatusAppConversationService._wait_for_sandbox_start(
            service, _start_task(sandbox_id='sb-brokered')
        )
        with pytest.raises(SandboxError, match='brokered'):
            await stream.__anext__()


async def test_an_unreadable_sandbox_mode_counts_as_brokered(beta_on):
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _is_brokered_sandbox,
    )

    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert await _is_brokered_sandbox('sb-1')


@pytest.mark.parametrize(
    ('record', 'brokered'),
    [
        (SimpleNamespace(gitlab_access='brokered'), True),
        (SimpleNamespace(gitlab_access='direct'), False),
        # No row: another backend's sandbox, never created brokered.
        (None, False),
    ],
)
async def test_the_persisted_mode_still_bars_reuse_with_the_beta_off(
    beta_off, record, brokered
):
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _is_brokered_sandbox,
    )

    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(return_value=record),
    ):
        assert await _is_brokered_sandbox('sb-1') is brokered


async def test_an_unreadable_sandbox_mode_counts_as_brokered_with_the_beta_off(
    beta_off,
):
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _is_brokered_sandbox,
    )

    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert await _is_brokered_sandbox('sb-1')


async def test_no_other_start_joins_a_brokered_sandbox_with_the_beta_off(beta_off):
    sandbox_info = SimpleNamespace(id='sb-brokered', credential_org_id=None)
    service = SimpleNamespace(
        sandbox_service=SimpleNamespace(
            get_sandbox=AsyncMock(return_value=sandbox_info)
        ),
        user_context=Mock(),
        app_mode='oss',
    )
    with (
        patch(
            'openhands.app_server.app_conversation.live_status_app_conversation_service.get_credential_org_id',
            new=AsyncMock(return_value=None),
        ),
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
            new=AsyncMock(return_value=SimpleNamespace(gitlab_access='brokered')),
        ),
    ):
        stream = LiveStatusAppConversationService._wait_for_sandbox_start(
            service, _start_task(sandbox_id='sb-brokered')
        )
        with pytest.raises(SandboxError, match='brokered'):
            await stream.__anext__()


# --- start-time policy --------------------------------------------------------


async def test_direct_gitlab_is_refused_in_a_broker_only_org(beta_on, monkeypatch):
    import uuid

    org_id = uuid.uuid4()
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(org_id))
    service = SimpleNamespace(user_context=Mock(), _resolve_git_provider=AsyncMock())
    request = AppConversationStartRequest(
        selected_repository='group/project', git_provider=ProviderType.GITLAB
    )
    with patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_credential_org_id',
        new=AsyncMock(return_value=org_id),
    ):
        with pytest.raises(HTTPException) as refused:
            await LiveStatusAppConversationService._plan_gitlab_access(service, request)

    assert refused.value.status_code == 409
    assert refused.value.detail['code'] == 'gitlab_relay_broker_only'


async def test_planning_reads_nothing_with_the_beta_off(beta_off):
    service = SimpleNamespace(user_context=Mock())
    request = AppConversationStartRequest(
        selected_repository='group/project', git_provider=ProviderType.GITLAB
    )
    with patch(
        'openhands.app_server.app_conversation.live_status_app_conversation_service.get_credential_org_id',
        new=AsyncMock(side_effect=AssertionError('read')),
    ):
        assert (
            await LiveStatusAppConversationService._plan_gitlab_access(service, request)
            is None
        )


# --- sandbox access to saved credentials and system-managed user keys ------

SAVED_GITLAB_SECRET = 'glpat-saved-as-a-custom-secret'


def _user_auth_with_saved_secrets():
    from openhands.app_server.integrations.provider import CustomSecret

    user_auth = _user_auth()
    user_auth.get_secrets = AsyncMock(
        return_value=SimpleNamespace(
            custom_secrets={
                'GITLAB_TOKEN': CustomSecret(secret=SecretStr(SAVED_GITLAB_SECRET)),
                'gitlab_token': CustomSecret(secret=SecretStr(SAVED_GITLAB_SECRET)),
                'GITLAB_TOKEN_DEPLOY': CustomSecret(secret=SecretStr('deploy')),
                'MY_API_KEY': CustomSecret(secret=SecretStr('mine')),
                'OPENHANDS_API_KEY': CustomSecret(secret=SecretStr('synthetic-user')),
                'mcp_api_key': CustomSecret(secret=SecretStr('synthetic-mcp')),
            }
        )
    )
    return user_auth


@pytest.mark.parametrize(
    ('name', 'ambiguous'),
    [
        ('GITLAB_TOKEN', True),
        ('gitlab_token', True),
        (' Gitlab_Token ', True),
        ('GITLAB_TOKEN_DEPLOY', False),
        ('MY_GITLAB_TOKEN', False),
        ('GITHUB_TOKEN', False),
    ],
)
def test_only_the_gitlab_token_name_is_ambiguous(name, ambiguous):
    from openhands.app_server.user.auth_user_context import (
        is_gitlab_token_secret_name,
    )

    assert is_gitlab_token_secret_name(name) is ambiguous


async def test_saved_secrets_are_unchanged_for_an_unsuppressed_context(beta_on):
    context = AuthUserContext(user_auth=_user_auth_with_saved_secrets())
    context.scope_gitlab_credentials('sb-1', suppressed=False)

    secrets = await context.get_secrets()

    assert set(secrets) == {
        'GITLAB_TOKEN',
        'gitlab_token',
        'GITLAB_TOKEN_DEPLOY',
        'MY_API_KEY',
        'OPENHANDS_API_KEY',
        'mcp_api_key',
    }


async def test_a_suppressed_context_withholds_saved_credentials(beta_on):
    context = AuthUserContext(user_auth=_user_auth_with_saved_secrets())
    context.scope_gitlab_credentials('sb-1', suppressed=True)

    secrets = await context.get_secrets()

    assert set(secrets) == {'GITLAB_TOKEN_DEPLOY', 'MY_API_KEY'}
    assert SAVED_GITLAB_SECRET not in repr(
        [s.value.get_secret_value() for s in secrets.values()]
    )


@pytest.mark.parametrize(
    'name', ['GITLAB_TOKEN', 'gitlab_token', 'OPENHANDS_API_KEY', 'mcp_api_key']
)
async def test_the_session_key_cannot_read_restricted_credentials_when_brokered(
    beta_on, name
):
    sandbox_info = SimpleNamespace(id='sb-1', created_by_user_id='user-1')
    with (
        patch.object(
            sandbox_router,
            '_get_user_context',
            new=AsyncMock(
                return_value=AuthUserContext(user_auth=_user_auth_with_saved_secrets())
            ),
        ),
        patch(
            'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
            new=AsyncMock(return_value=True),
        ),
    ):
        names = await sandbox_router.list_secret_names(sandbox_info=sandbox_info)
        with pytest.raises(HTTPException) as missing:
            await sandbox_router.get_secret_value(name, sandbox_info=sandbox_info)
        other = await sandbox_router.get_secret_value(
            'MY_API_KEY', sandbox_info=sandbox_info
        )

    listed = {item.name for item in names.secrets}
    assert not {'GITLAB_TOKEN', 'OPENHANDS_API_KEY', 'MCP_API_KEY'} & {
        name.upper() for name in listed
    }
    assert {'GITLAB_TOKEN_DEPLOY', 'MY_API_KEY', 'GITHUB_TOKEN'} <= listed
    assert missing.value.status_code == 404
    assert other.body == b'mine'


async def test_a_direct_sandbox_still_reads_its_saved_gitlab_token(beta_on):
    sandbox_info = SimpleNamespace(id='sb-1', created_by_user_id='user-1')
    with (
        patch.object(
            sandbox_router,
            '_get_user_context',
            new=AsyncMock(
                return_value=AuthUserContext(user_auth=_user_auth_with_saved_secrets())
            ),
        ),
        patch(
            'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
            new=AsyncMock(return_value=False),
        ),
    ):
        response = await sandbox_router.get_secret_value(
            'GITLAB_TOKEN', sandbox_info=sandbox_info
        )

    assert response.body == SAVED_GITLAB_SECRET.encode()


def test_the_launch_drops_restricted_credentials_when_suppressed():
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _without_broker_withheld_secrets,
    )

    launch = {
        'GITLAB_TOKEN': 'org-shared or api-supplied',
        'Gitlab_Token': 'any case',
        'GITLAB_TOKEN_DEPLOY': 'kept',
        'OPENHANDS_API_KEY': 'system-managed',
        'OpenHands_API_Key': 'alias',
        'MCP_API_KEY': 'system-managed',
        'mcp_api_key': 'alias',
        'MY_MCP_API_KEY': 'kept',
    }

    brokered = _without_broker_withheld_secrets(
        launch, SimpleNamespace(gitlab_credentials_suppressed=True)
    )
    direct = _without_broker_withheld_secrets(
        launch, SimpleNamespace(gitlab_credentials_suppressed=False)
    )
    unscoped = _without_broker_withheld_secrets(launch, Mock(spec=[]))

    assert set(brokered) == {'GITLAB_TOKEN_DEPLOY', 'MY_MCP_API_KEY'}
    assert direct is launch
    assert unscoped is launch


@pytest.mark.parametrize('suppressed', [False, True], ids=['direct', 'brokered'])
async def test_default_mcp_server_uses_user_key_only_for_direct_sandboxes(suppressed):
    user_auth = _user_auth()
    user_auth.get_mcp_api_key = AsyncMock(return_value='synthetic-mcp-key')
    context = AuthUserContext(user_auth=user_auth)
    context.scope_gitlab_credentials('sb-1', suppressed=suppressed)
    service = SimpleNamespace(web_url='https://app.example.test', user_context=context)
    servers = {}

    await LiveStatusAppConversationService._add_system_mcp_servers(
        service, servers, uuid4()
    )

    if suppressed:
        assert not servers
        assert await context.get_mcp_api_key() is None
        user_auth.get_mcp_api_key.assert_not_awaited()
    else:
        assert servers['default'].headers['X-Session-API-Key'].get_secret_value() == (
            'synthetic-mcp-key'
        )
        user_auth.get_mcp_api_key.assert_awaited_once_with()


# --- with the beta off, start and resume make exactly the calls they made before


def test_gitlab_access_is_planned_only_when_needed(monkeypatch):
    from openhands.app_server.app_conversation.app_conversation_models import (
        GitLabBrokerRequest,
    )
    from openhands.app_server.app_conversation.live_status_app_conversation_service import (  # noqa: E501
        _gitlab_access_planning_needed,
    )

    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    direct = AppConversationStartRequest(selected_repository='group/project')
    brokered = AppConversationStartRequest(
        selected_repository='group/project',
        gitlab_broker=GitLabBrokerRequest(project='group/project'),
    )

    assert not _gitlab_access_planning_needed(direct)
    # A test double's attribute is not a brokered choice.
    assert not _gitlab_access_planning_needed(Mock())
    # A brokered choice is still decided, and refused, with the beta off:
    # it is never started direct.
    assert _gitlab_access_planning_needed(brokered)

    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    assert _gitlab_access_planning_needed(direct)


def _restore_service(reissue):
    from openhands.app_server.user.user_context import UserContext

    service = Mock()
    service.web_url = None
    service.jwt_service = Mock()
    service.user_context = Mock(spec=UserContext)
    service._reissue_gitlab_relay_lease_after_resume = reissue
    service._agent_token_secret = AsyncMock(return_value={})
    service._sandbox_git_provider_ids = AsyncMock(return_value=[])
    service._configure_git_credential_helpers = AsyncMock(return_value=set())
    service._configure_azure_devops_git_credentials = AsyncMock()
    service._mask_secrets_in_sandbox_conversations = AsyncMock()
    service._register_git_credential_access_token_secrets = (
        LiveStatusAppConversationService._register_git_credential_access_token_secrets
    )
    service._register_azure_devops_access_token_secret = (
        LiveStatusAppConversationService._register_azure_devops_access_token_secret
    )
    return service


async def test_resume_does_not_touch_the_relay_with_the_beta_off(beta_off):
    service = _restore_service(reissue=Mock(side_effect=AssertionError('called')))
    sandbox = SimpleNamespace(id='sb-1')

    with patch(
        'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
        new=AsyncMock(return_value=False),
    ):
        await LiveStatusAppConversationService.restore_git_credentials_after_resume(
            service, sandbox, Mock()
        )

    service._configure_git_credential_helpers.assert_not_awaited()
    service._mask_secrets_in_sandbox_conversations.assert_not_awaited()


async def test_resume_masks_a_reissued_lease(beta_on):
    service = _restore_service(reissue=AsyncMock(return_value=LEASE))
    # A context that can withhold GitLab credentials (AuthUserContext's method).
    service.user_context.scope_gitlab_credentials = Mock()
    sandbox = SimpleNamespace(id='sb-1')
    workspace = Mock()
    with patch(
        'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
        new=AsyncMock(return_value=True),
    ):
        await LiveStatusAppConversationService.restore_git_credentials_after_resume(
            service, sandbox, workspace, resumer_user_id='user-1'
        )

    service._reissue_gitlab_relay_lease_after_resume.assert_awaited_once_with(
        sandbox, workspace, 'user-1'
    )
    service.user_context.scope_gitlab_credentials.assert_called_once_with('sb-1', True)
    [call] = service._mask_secrets_in_sandbox_conversations.await_args_list
    masked = call.args[1]
    assert (
        masked['OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITLAB_RELAY'].value.get_secret_value()
        == LEASE
    )


def _resume_user_context():
    from unittest.mock import MagicMock

    user_context = AsyncMock()
    user_context.get_user_info.return_value = MagicMock(
        git_user_name='Resume Test User', git_user_email='resume@example.com'
    )
    user_context.get_user_id.return_value = 'user-1'
    return user_context


async def _resume(user_context, sandbox_service=None):
    import asyncio

    if sandbox_service is None:
        # Not a SandboxService: its success counts as a pod change.
        sandbox_service = AsyncMock()
        sandbox_service.resume_sandbox.return_value = True

    def create_task(coroutine):
        # A finished restoration: a pod-changing resume waits for it.
        coroutine.close()
        future = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    with (
        patch.object(
            sandbox_router, '_restore_git_user_settings_after_resume', new=AsyncMock()
        ) as restore,
        patch.object(sandbox_router.asyncio, 'create_task', side_effect=create_task),
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.revoke_for_sandbox',
            new=AsyncMock(return_value=0),
        ) as revoke,
    ):
        await sandbox_router.resume_sandbox(
            'sandbox-1', user_context, sandbox_service, AsyncMock()
        )
    return restore, revoke


async def test_a_resume_with_the_beta_off_restores_as_before_and_revokes(beta_off):
    """With the beta off the restore is called exactly as before; a lease
    issued while it was on still dies with its pod."""
    user_context = _resume_user_context()

    restore, revoke = await _resume(user_context)

    restore.assert_called_once_with(
        'sandbox-1', 'Resume Test User', 'resume@example.com'
    )
    user_context.get_user_id.assert_not_awaited()
    revoke.assert_awaited_once_with('sandbox-1')


async def test_a_resume_names_who_resumed_with_the_beta_on(beta_on):
    user_context = _resume_user_context()

    restore, revoke = await _resume(user_context)

    restore.assert_called_once_with(
        'sandbox-1',
        'Resume Test User',
        'resume@example.com',
        resumer_user_id='user-1',
    )
    revoke.assert_awaited_once_with('sandbox-1')


def test_the_resumer_is_passed_on_only_when_known():
    assert sandbox_router._resumer_options(None) == {}
    assert sandbox_router._resumer_options('user-1') == {'resumer_user_id': 'user-1'}


# --- a no-op resume keeps the running pod's lease -------------------------------


def _outcome_service(*outcomes):
    from openhands.app_server.sandbox.sandbox_service import SandboxService

    sandbox_service = Mock(spec=SandboxService)
    sandbox_service.resume_sandbox_with_outcome = AsyncMock(side_effect=outcomes)
    sandbox_service.resume_sandbox = AsyncMock(
        side_effect=AssertionError('the bool API hides the outcome')
    )
    return sandbox_service


@pytest.mark.parametrize('beta', ['true', None])
async def test_a_same_pod_resume_keeps_the_lease(monkeypatch, beta):
    from openhands.app_server.sandbox.sandbox_service import SandboxResumeOutcome

    if beta:
        monkeypatch.setenv('GITLAB_RELAY_ENABLED', beta)
    else:
        monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    user_context = _resume_user_context()

    restore, revoke = await _resume(
        user_context, _outcome_service(SandboxResumeOutcome.ALREADY_ACTIVE)
    )

    revoke.assert_not_awaited()
    # No resumer: nothing is re-checked or minted for the running pod.
    user_context.get_user_id.assert_not_awaited()
    restore.assert_called_once_with(
        'sandbox-1', 'Resume Test User', 'resume@example.com', pod_changed=False
    )


async def test_a_restart_resume_revokes_and_reissues(beta_on):
    from openhands.app_server.sandbox.sandbox_service import SandboxResumeOutcome

    user_context = _resume_user_context()

    restore, revoke = await _resume(
        user_context, _outcome_service(SandboxResumeOutcome.RESUMED)
    )

    revoke.assert_awaited_once_with('sandbox-1')
    restore.assert_called_once_with(
        'sandbox-1',
        'Resume Test User',
        'resume@example.com',
        resumer_user_id='user-1',
    )


async def test_a_missing_sandbox_is_404_without_side_effects(beta_on):
    from openhands.app_server.sandbox.sandbox_service import SandboxResumeOutcome

    with pytest.raises(HTTPException) as missing:
        await _resume(
            _resume_user_context(),
            _outcome_service(SandboxResumeOutcome.NOT_FOUND),
        )

    assert missing.value.status_code == 404


async def test_concurrent_resumes_revoke_and_reissue_once(beta_on):
    """Two resumes race on a paused sandbox: the one that wins the transition
    revokes and reissues; the loser, told by the same decision point that the
    runtime is already starting, keeps whatever lease the winner delivers."""
    import asyncio

    from openhands.app_server.sandbox.sandbox_service import (
        SandboxResumeOutcome,
        SandboxService,
    )

    state = {'status': 'paused'}
    lock = asyncio.Lock()

    async def resume_with_outcome(sandbox_id):
        async with lock:  # the runtime API's conditional update
            if state['status'] == 'paused':
                state['status'] = 'starting'
                return SandboxResumeOutcome.RESUMED
            return SandboxResumeOutcome.ALREADY_ACTIVE

    sandbox_service = Mock(spec=SandboxService)
    sandbox_service.resume_sandbox_with_outcome = resume_with_outcome
    restored = []

    def create_task(coroutine):
        coroutine.close()
        future = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    with (
        patch.object(
            sandbox_router,
            '_restore_git_user_settings_after_resume',
            new=Mock(side_effect=lambda *a, **kw: restored.append(kw) or AsyncMock()()),
        ),
        patch.object(sandbox_router.asyncio, 'create_task', side_effect=create_task),
        patch(
            'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.revoke_for_sandbox',
            new=AsyncMock(return_value=1),
        ) as revoke,
    ):
        await asyncio.gather(
            *(
                sandbox_router.resume_sandbox(
                    'sandbox-1', _resume_user_context(), sandbox_service, AsyncMock()
                )
                for _ in range(2)
            )
        )

    revoke.assert_awaited_once_with('sandbox-1')
    assert len(restored) == 2
    assert {'pod_changed': False} in restored
    assert {'resumer_user_id': 'user-1'} in restored


async def test_a_same_pod_restore_neither_rechecks_nor_mints(beta_on):
    service = _restore_service(reissue=AsyncMock(side_effect=AssertionError('mint')))
    service.user_context.scope_gitlab_credentials = Mock()
    sandbox = SimpleNamespace(id='sb-1')
    with patch(
        'server.gitlab_relay.policy.gitlab_suppressed_for_sandbox',
        new=AsyncMock(return_value=True),
    ):
        await LiveStatusAppConversationService.restore_git_credentials_after_resume(
            service, sandbox, Mock(), resumer_user_id='user-1', pod_changed=False
        )

    service._reissue_gitlab_relay_lease_after_resume.assert_not_awaited()
    # Still a brokered sandbox: no GitLab helper either.
    service.user_context.scope_gitlab_credentials.assert_called_once_with('sb-1', True)


async def test_an_owner_resume_with_the_beta_off_issues_no_gitlab_helper(beta_off):
    """Rollback: a brokered sandbox resumed after the kill switch gets no
    GitLab credential-helper grant (and no new lease)."""
    service = _restore_service(reissue=AsyncMock(side_effect=AssertionError('mint')))
    context = AuthUserContext(user_auth=_user_auth())
    service.user_context = context
    service.jwt_service = _jwt_service()
    service.web_url = 'https://app'
    service._secret_lookup_url = Mock(return_value='https://app/secrets')
    sandbox = SimpleNamespace(id='sb-brokered')
    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(
            return_value=SimpleNamespace(
                gitlab_access=SandboxGitLabAccess.BROKERED.value,
                created_by_user_id='user-1',
                credential_org_id=None,
            )
        ),
    ):
        await LiveStatusAppConversationService.restore_git_credentials_after_resume(
            service, sandbox, Mock(), resumer_user_id='user-1'
        )

    assert context.gitlab_credentials_suppressed
    [call] = service._configure_git_credential_helpers.await_args_list
    tokens = call.args[1]
    assert 'gitlab' not in tokens
    assert 'github' in tokens
