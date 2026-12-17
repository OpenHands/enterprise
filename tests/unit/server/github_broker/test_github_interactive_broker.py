"""Brokered GitHub.com access for a fresh interactive start (beta): its
switches, the server-side checks of the member's linked GitHub App user
credential, launch planning and the relay's token resolution.

GitHub is the synthetic ``tests.unit.fake_github_app`` behind an httpx mock
transport. The link and token rows are real rows in the test database.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import SecretStr

from openhands.app_server.app_conversation.app_conversation_models import (
    ConversationTrigger,
)
from openhands.app_server.integrations.service_types import ProviderType
from server.github_broker import interactive
from server.github_broker.interactive import (
    GITHUB_USER_PROVIDER,
    GitHubUserAccessRefusal,
    GitHubUserScope,
    LinkedGitHubUser,
    current_user_token,
    github_interactive_app_id,
    github_interactive_broker_allowed_for_org,
    github_interactive_provider_id,
    is_github_interactive_broker_enabled,
    load_linked_github_user,
    plan_interactive_github_launch,
    resolve_relay_user_token,
    valid_github_repository,
    verify_user_repository_access,
)
from server.gitlab_relay.launch import GitLabBrokerError
from tests.unit.fake_github_app import (
    APP_ID,
    CLIENT_ID,
    CLIENT_SECRET,
    GITHUB_USER_ID,
    INSTALLATION_ID,
    REPOSITORY,
    REPOSITORY_ID,
    USER_TOKEN,
    FakeGitHub,
)

ORG = uuid.uuid4()
USER = uuid.uuid4()
PROVIDER_ID = 31
LINK_VERSION = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def beta_on(monkeypatch):
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS', f'{uuid.uuid4()}, {ORG}')
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_APP_ID', str(APP_ID))
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_PROVIDER_ID', str(PROVIDER_ID))
    monkeypatch.setenv('GITLAB_RELAY_BASE_URL', 'https://relay.internal/git')
    monkeypatch.setenv('GITLAB_RELAY_DIRECT_LISTENER', 'true')
    monkeypatch.setattr(
        interactive, 'runtime_declares_pod_identity', AsyncMock(return_value=True)
    )


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(
        interactive,
        '_launch_client',
        lambda: httpx.AsyncClient(transport=fake.transport()),
    )
    return fake


def _linked(**overrides) -> LinkedGitHubUser:
    values = dict(
        provider=SimpleNamespace(id=PROVIDER_ID),
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        github_user_id=GITHUB_USER_ID,
        link_version=LINK_VERSION,
    )
    values.update(overrides)
    return LinkedGitHubUser(**values)


@pytest.fixture
def linked(monkeypatch):
    """The member's link and current token, as the stores would return them."""
    load = AsyncMock(return_value=_linked())
    token = AsyncMock(return_value=USER_TOKEN)
    monkeypatch.setattr(interactive, 'load_linked_github_user', load)
    monkeypatch.setattr(interactive, 'current_user_token', token)
    return SimpleNamespace(load=load, token=token)


async def _verify(fake: FakeGitHub, access='read', **kwargs):
    async with httpx.AsyncClient(transport=fake.transport()) as client:
        return await verify_user_repository_access(
            client, _linked(), USER_TOKEN, app_id=APP_ID, access=access, **kwargs
        )


# --- switches -----------------------------------------------------------------


@pytest.mark.parametrize('value', ['true', 'TRUE', '1', ' 1 '])
def test_the_switch_accepts_true_and_1(monkeypatch, value):
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ENABLED', value)
    assert is_github_interactive_broker_enabled()


@pytest.mark.parametrize('value', [None, '', '0', 'false', 'yes'])
def test_the_switch_is_off_by_default(monkeypatch, value):
    if value is None:
        monkeypatch.delenv('GITHUB_INTERACTIVE_BROKER_ENABLED', raising=False)
    else:
        monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ENABLED', value)
    assert not is_github_interactive_broker_enabled()


def test_only_listed_orgs_are_allowed(monkeypatch):
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS', f' {ORG} ,')
    assert github_interactive_broker_allowed_for_org(ORG)
    assert not github_interactive_broker_allowed_for_org(uuid.uuid4())
    assert not github_interactive_broker_allowed_for_org(None)
    monkeypatch.delenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS')
    assert not github_interactive_broker_allowed_for_org(ORG)


def test_the_automation_switch_does_not_enable_interactive_starts(monkeypatch):
    monkeypatch.setenv('GITHUB_BROKER_ENABLED', 'true')
    monkeypatch.setenv('GITHUB_BROKER_ORG_IDS', str(ORG))
    monkeypatch.delenv('GITHUB_INTERACTIVE_BROKER_ENABLED', raising=False)
    monkeypatch.delenv('GITHUB_INTERACTIVE_BROKER_ORG_IDS', raising=False)
    assert not is_github_interactive_broker_enabled()
    assert not github_interactive_broker_allowed_for_org(ORG)


@pytest.mark.parametrize('value', ['', '0', '-3', 'x', '١٢'])
def test_app_and_provider_ids_must_be_positive_integers(monkeypatch, value):
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_APP_ID', value)
    monkeypatch.setenv('GITHUB_INTERACTIVE_BROKER_PROVIDER_ID', value)
    assert github_interactive_app_id() is None
    assert github_interactive_provider_id() is None


@pytest.mark.parametrize(
    ('repository', 'valid'),
    [
        (REPOSITORY, True),
        ('a/b', True),
        ('owner/repo.name_1', True),
        ('owner', False),
        ('owner/repo/extra', False),
        ('owner/repo.git', False),
        ('-owner/repo', False),
        ('owner/..', False),
        ('owner/re po', False),
    ],
)
def test_repository_names(repository, valid):
    assert valid_github_repository(repository) is valid


def test_the_interactive_grant_is_its_own_provider():
    assert GITHUB_USER_PROVIDER == 'github_user'
    assert GitHubUserScope.__dataclass_fields__['provider'].default == 'github_user'


# --- the linked App user credential, checked server-side -----------------------


async def test_read_access_is_confirmed_through_the_app():
    fake = FakeGitHub(push=False, installation_contents='read')

    confirmed = await _verify(fake, repository=REPOSITORY)

    assert (confirmed.repository_id, confirmed.full_name) == (
        REPOSITORY_ID,
        REPOSITORY,
    )
    assert confirmed.installation_id == INSTALLATION_ID
    # Only the GitHub API host, never with the token in a URL.
    assert {r.url.host for r in fake.requests} == {'api.github.com'}
    assert all(USER_TOKEN not in str(r.url) for r in fake.requests)


async def test_write_access_needs_push_for_the_user_and_contents_write_for_the_app():
    confirmed = await _verify(
        FakeGitHub(), access='read_write', repository_id=REPOSITORY_ID
    )
    assert confirmed.installation_id == INSTALLATION_ID


async def test_a_bound_repository_is_looked_up_by_its_immutable_id():
    fake = FakeGitHub()
    await _verify(fake, repository_id=REPOSITORY_ID)

    paths = [r.url.path for r in fake.api_requests()]
    assert f'/repositories/{REPOSITORY_ID}' in paths
    assert not any(path.startswith('/repos/') for path in paths)


@pytest.mark.parametrize(
    ('github', 'access', 'reason'),
    [
        (FakeGitHub(push=False), 'read_write', 'read_only'),
        (
            FakeGitHub(installation_contents='read'),
            'read_write',
            'installation_read_only',
        ),
        (FakeGitHub(pull=False), 'read', 'repository_permission'),
        (FakeGitHub(installation_contents=None), 'read', 'installation_permission'),
        (FakeGitHub(installation_suspended=True), 'read', 'installation_suspended'),
        (FakeGitHub(installation_app_id=APP_ID + 7), 'read', 'installation'),
        (FakeGitHub(installation_owner_id=1), 'read', 'installation'),
        (FakeGitHub(private=False), 'read', 'repository_not_private'),
        (FakeGitHub(repository_status=404), 'read', 'repository_access'),
        (FakeGitHub(repository_id=REPOSITORY_ID + 1), 'read', 'repository_changed'),
        (FakeGitHub(repository_redirect=True), 'read', 'github_redirect'),
        (FakeGitHub(token='ghu_revoked_elsewhere'), 'read', 'token_revoked'),
        (FakeGitHub(token_user_id=GITHUB_USER_ID + 1), 'read', 'token_user'),
        (FakeGitHub(token_app_client_id='Iv23other'), 'read', 'token_app'),
    ],
)
async def test_access_the_app_or_user_lacks_is_refused(github, access, reason):
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await _verify(github, access=access, repository_id=REPOSITORY_ID)

    assert refused.value.reason == reason
    assert not refused.value.transient


async def test_a_revoked_token_reads_nothing_else():
    fake = FakeGitHub(token='ghu_revoked_elsewhere')
    with pytest.raises(GitHubUserAccessRefusal):
        await _verify(fake, repository_id=REPOSITORY_ID)

    [only] = fake.requests
    assert only.url.path == f'/applications/{CLIENT_ID}/token'


@pytest.mark.parametrize('status', [500, 502, 429])
async def test_an_unavailable_github_is_transient(status):
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await _verify(FakeGitHub(api_status=status), repository_id=REPOSITORY_ID)

    assert refused.value.transient


async def test_an_unknown_access_mode_is_refused_before_any_call():
    fake = FakeGitHub()
    with pytest.raises(GitHubUserAccessRefusal):
        await _verify(fake, access='admin', repository_id=REPOSITORY_ID)
    assert fake.requests == []


# --- launch planning ------------------------------------------------------------


def _request(**overrides):
    values = dict(
        github_broker=SimpleNamespace(repository=REPOSITORY, access='read_write'),
        brokered_automation=None,
        gitlab_broker=None,
        trigger=ConversationTrigger.GUI,
        source_conversation_id=None,
        sandbox_id=None,
        parent_conversation_id=None,
        additional_repositories=None,
        git_provider_id=None,
        git_provider=None,
        selected_repository=REPOSITORY,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _user_context(user_id=USER):
    context = Mock(spec=['get_user_id', 'suppress_github_broker_credentials'])
    context.get_user_id = AsyncMock(return_value=str(user_id))
    return context


async def test_a_fresh_interactive_start_is_planned(beta_on, github, linked):
    request = _request()
    context = _user_context()

    scope = await plan_interactive_github_launch(request, context, ORG)

    assert scope == GitHubUserScope(
        user_id=USER,
        org_id=ORG,
        git_provider_id=PROVIDER_ID,
        gitlab_host='github.com',
        project_id=REPOSITORY_ID,
        project_path=REPOSITORY,
        access='read_write',
        github_app_id=APP_ID,
        github_installation_id=INSTALLATION_ID,
        github_connection_version=LINK_VERSION,
    )
    assert scope.provider == 'github_user'
    assert request.git_provider == ProviderType.GITHUB
    context.suppress_github_broker_credentials.assert_called_once_with()
    linked.load.assert_awaited_once_with(USER, PROVIDER_ID)


async def test_a_member_api_key_start_counts_as_interactive(beta_on, github, linked):
    request = _request(trigger=ConversationTrigger.REMOTE_API_KEY)
    assert await plan_interactive_github_launch(request, _user_context(), ORG)


@pytest.mark.parametrize(
    'env',
    [
        {'GITHUB_INTERACTIVE_BROKER_ENABLED': 'false'},
        {'GITHUB_INTERACTIVE_BROKER_ORG_IDS': str(uuid.uuid4())},
        {'GITHUB_INTERACTIVE_BROKER_APP_ID': ''},
        {'GITHUB_INTERACTIVE_BROKER_PROVIDER_ID': ''},
        {'GITLAB_RELAY_BASE_URL': ''},
        {'GITLAB_RELAY_DIRECT_LISTENER': 'false'},
    ],
)
async def test_the_beta_off_refuses_before_anything_is_read(
    beta_on, github, linked, monkeypatch, env
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    context = _user_context()

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(_request(), context, ORG)

    assert (refused.value.status_code, refused.value.code) == (
        503,
        'github_broker_unavailable',
    )
    linked.load.assert_not_awaited()
    assert github.requests == []
    context.suppress_github_broker_credentials.assert_not_called()


async def test_a_runtime_without_pod_identity_is_refused(
    beta_on, github, linked, monkeypatch
):
    monkeypatch.setattr(
        interactive, 'runtime_declares_pod_identity', AsyncMock(return_value=False)
    )
    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(_request(), _user_context(), ORG)

    assert refused.value.code == 'github_broker_runtime_unsupported'


@pytest.mark.parametrize(
    'overrides',
    [
        {'trigger': ConversationTrigger.AUTOMATION},
        {'trigger': ConversationTrigger.RESOLVER},
        {'trigger': ConversationTrigger.SLACK},
        {'brokered_automation': object()},
        {'gitlab_broker': object()},
        {'source_conversation_id': uuid.uuid4()},
        {'sandbox_id': 'sb-existing'},
        {'parent_conversation_id': uuid.uuid4()},
        {'additional_repositories': [object()]},
        {'git_provider_id': 3},
        {'git_provider': ProviderType.GITLAB},
        {'selected_repository': None},
        {'selected_repository': 'synthetic-org/other-repo'},
        {'github_broker': SimpleNamespace(repository='bad', access='read')},
        {'github_broker': SimpleNamespace(repository=REPOSITORY, access='admin')},
    ],
)
async def test_anything_but_a_fresh_single_repository_start_is_refused(
    beta_on, github, linked, overrides
):
    context = _user_context()
    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(_request(**overrides), context, ORG)

    assert (refused.value.status_code, refused.value.code) == (
        400,
        'github_broker_scope',
    )
    linked.load.assert_not_awaited()
    context.suppress_github_broker_credentials.assert_not_called()


@pytest.mark.parametrize(
    ('refusal', 'status', 'code'),
    [
        (GitHubUserAccessRefusal('not_linked'), 403, 'github_broker_not_linked'),
        (GitHubUserAccessRefusal('reconnect'), 403, 'github_broker_reconnect'),
        (GitHubUserAccessRefusal('no_token'), 403, 'github_broker_no_token'),
        (
            GitHubUserAccessRefusal('provider_config'),
            503,
            'github_broker_provider_config',
        ),
        (
            GitHubUserAccessRefusal('token_refresh', transient=True),
            503,
            'github_broker_token_refresh',
        ),
    ],
)
async def test_missing_or_revoked_links_are_refused(
    beta_on, github, linked, refusal, status, code
):
    linked.token.side_effect = refusal
    context = _user_context()

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(_request(), context, ORG)

    assert (refused.value.status_code, refused.value.code) == (status, code)
    assert github.requests == []
    context.suppress_github_broker_credentials.assert_not_called()


@pytest.mark.parametrize(
    ('fake_overrides', 'access', 'status', 'code'),
    [
        ({'push': False}, 'read_write', 403, 'github_broker_read_only'),
        (
            {'installation_contents': 'read'},
            'read_write',
            403,
            'github_broker_installation_read_only',
        ),
        ({'private': False}, 'read', 409, 'github_broker_repository_not_private'),
        (
            {'token': 'ghu_revoked_elsewhere'},
            'read',
            403,
            'github_broker_token_revoked',
        ),
        (
            {'full_name': 'Synthetic-Org/Private-Repo'},
            'read',
            409,
            'github_broker_repository_name',
        ),
        ({'api_status': 503}, 'read', 503, 'github_broker_github_unavailable'),
    ],
)
async def test_github_refusals_reach_the_launch(
    beta_on, github, linked, fake_overrides, access, status, code
):
    for name, value in fake_overrides.items():
        setattr(github, name, value)
    request = _request(
        github_broker=SimpleNamespace(repository=REPOSITORY, access=access)
    )
    context = _user_context()

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(request, context, ORG)

    assert (refused.value.status_code, refused.value.code) == (status, code)
    assert USER_TOKEN not in refused.value.message
    context.suppress_github_broker_credentials.assert_not_called()


async def test_a_context_that_cannot_withhold_github_credentials_is_refused(
    beta_on, github, linked
):
    context = Mock(spec=['get_user_id'])
    context.get_user_id = AsyncMock(return_value=str(USER))

    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(_request(), context, ORG)

    assert refused.value.code == 'github_broker_unavailable'
    linked.load.assert_not_awaited()


async def test_no_user_or_org_is_refused(beta_on, github, linked):
    context = _user_context()
    context.get_user_id = AsyncMock(return_value=None)
    with pytest.raises(GitLabBrokerError) as refused:
        await plan_interactive_github_launch(_request(), context, ORG)
    assert refused.value.code == 'github_broker_identity'


# --- relay token resolution -----------------------------------------------------


def _lease(**overrides):
    values = dict(
        provider='github_user',
        user_id=USER,
        org_id=ORG,
        git_provider_id=PROVIDER_ID,
        gitlab_host='github.com',
        project_id=REPOSITORY_ID,
        project_path=REPOSITORY,
        access='read_write',
        github_app_id=APP_ID,
        github_installation_id=INSTALLATION_ID,
        github_connection_version=LINK_VERSION,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def member(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(
        'server.services.secret_lookup_service.is_active_org_member', check
    )
    return check


async def _resolve(lease, fake, writes=False):
    async with httpx.AsyncClient(transport=fake.transport()) as client:
        return await resolve_relay_user_token(lease, writes=writes, client=client)


async def test_the_relay_gets_the_members_current_token(beta_on, linked, member):
    fake = FakeGitHub()

    assert await _resolve(_lease(), fake, writes=True) == USER_TOKEN
    member.assert_awaited_once_with(str(USER), ORG)
    linked.load.assert_awaited_once_with(USER, PROVIDER_ID)
    linked.token.assert_awaited_once_with(USER, linked.load.return_value)


@pytest.mark.parametrize(
    ('lease', 'reason'),
    [
        (_lease(provider='github'), 'lease_binding'),
        (_lease(gitlab_host='github.example.com'), 'lease_binding'),
        (_lease(git_provider_id=PROVIDER_ID + 1), 'lease_binding'),
        (_lease(github_app_id=APP_ID + 1), 'lease_binding'),
        (_lease(github_installation_id=None), 'lease_binding'),
        (_lease(github_connection_version=None), 'lease_binding'),
        (
            _lease(github_connection_version=LINK_VERSION - timedelta(days=1)),
            'link_changed',
        ),
        (_lease(project_path='synthetic-org/renamed'), 'repository_changed'),
        (_lease(github_installation_id=INSTALLATION_ID + 1), 'installation_changed'),
    ],
)
async def test_a_lease_whose_binding_no_longer_holds_is_refused(
    beta_on, linked, member, lease, reason
):
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await _resolve(lease, FakeGitHub())
    assert refused.value.reason == reason


async def test_the_relay_rechecks_push_for_each_write(beta_on, linked, member):
    fake = FakeGitHub(push=False)

    assert await _resolve(_lease(), fake, writes=False) == USER_TOKEN
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await _resolve(_lease(), fake, writes=True)
    assert refused.value.reason == 'read_only'


async def test_a_member_who_left_the_org_is_refused(beta_on, linked, member):
    member.return_value = False
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await _resolve(_lease(), FakeGitHub())
    assert refused.value.reason == 'membership'
    linked.token.assert_not_awaited()


@pytest.mark.parametrize(
    'env',
    [
        {'GITHUB_INTERACTIVE_BROKER_ENABLED': '0'},
        {'GITHUB_INTERACTIVE_BROKER_ORG_IDS': ''},
    ],
)
async def test_the_relay_refuses_once_the_beta_is_off(
    beta_on, linked, member, monkeypatch, env
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    fake = FakeGitHub()
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await _resolve(_lease(), fake)
    assert refused.value.reason == 'org_not_enabled'
    assert fake.requests == []


# --- the link and token rows ------------------------------------------------------


@pytest.fixture
async def github_app_provider(oauth_v2_stores, async_session_maker):
    from storage.auth_provider import AuthProvider
    from storage.auth_provider_details import OAuthProviderDetails

    async def _create(host='https://github.com', client_secret=CLIENT_SECRET):
        provider = AuthProvider(
            title='Synthetic GitHub App',
            is_idp=False,
            details=OAuthProviderDetails(
                provider_type=ProviderType.GITHUB,
                client_id=CLIENT_ID,
                client_secret=SecretStr(client_secret) if client_secret else None,
                authorization_url=f'{host}/login/oauth/authorize',
                token_url=f'{host}/login/oauth/access_token',
                userinfo_url='https://api.github.com/user',
            ),
        )
        async with async_session_maker() as session:
            session.add(provider)
            await session.commit()
            await session.refresh(provider)
        return provider

    return _create


async def test_the_explicit_link_and_its_token_are_read_server_side(
    create_user, github_app_provider, store_oauth_token
):
    from storage.auth_provider_user_store import AuthProviderUserStore

    user = create_user()
    provider = await github_app_provider()
    link = await AuthProviderUserStore().link(provider.id, user.id, str(GITHUB_USER_ID))
    await store_oauth_token(
        user.id, provider, USER_TOKEN, datetime.now(UTC) + timedelta(hours=8)
    )

    linked_user = await load_linked_github_user(user.id, provider.id)
    assert linked_user.github_user_id == GITHUB_USER_ID
    assert linked_user.client_id == CLIENT_ID
    assert linked_user.link_version == link.created_at
    assert await current_user_token(user.id, linked_user) == USER_TOKEN


async def test_a_relink_to_another_github_account_changes_the_link_version(
    create_user, github_app_provider
):
    from storage.auth_provider_user_store import AuthProviderUserStore

    user = create_user()
    provider = await github_app_provider()
    store = AuthProviderUserStore()
    await store.link(provider.id, user.id, str(GITHUB_USER_ID))
    before = await load_linked_github_user(user.id, provider.id)
    await store.unlink(provider.id, str(GITHUB_USER_ID))
    await store.link(provider.id, user.id, str(GITHUB_USER_ID + 1))

    after = await load_linked_github_user(user.id, provider.id)
    assert after.github_user_id == GITHUB_USER_ID + 1
    assert after.link_version != before.link_version


async def test_no_link_and_a_deleted_token_are_refused(
    create_user, github_app_provider, store_oauth_token
):
    from storage.auth_provider_user_store import AuthProviderUserStore
    from storage.oauth_token_store import OAuthTokenStore

    user = create_user()
    provider = await github_app_provider()
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await load_linked_github_user(user.id, provider.id)
    assert refused.value.reason == 'not_linked'

    await AuthProviderUserStore().link(provider.id, user.id, str(GITHUB_USER_ID))
    await store_oauth_token(user.id, provider, USER_TOKEN)
    linked_user = await load_linked_github_user(user.id, provider.id)
    await OAuthTokenStore(
        user_id=user.id, oauth_provider_id=provider.id
    ).delete_tokens()
    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await current_user_token(user.id, linked_user)
    assert refused.value.reason == 'no_token'


@pytest.mark.parametrize(
    'provider_kwargs',
    [{'host': 'https://github.example.com'}, {'client_secret': None}],
)
async def test_only_a_github_com_app_provider_with_its_secret_is_used(
    create_user, github_app_provider, provider_kwargs
):
    from storage.auth_provider_user_store import AuthProviderUserStore

    user = create_user()
    provider = await github_app_provider(**provider_kwargs)
    await AuthProviderUserStore().link(provider.id, user.id, str(GITHUB_USER_ID))

    with pytest.raises(GitHubUserAccessRefusal) as refused:
        await load_linked_github_user(user.id, provider.id)
    assert refused.value.reason == 'provider_config'
