"""An install switching Jira Data Center linking from email match to OAuth.

Links made in email-match mode hold a placeholder Jira id and no token. After
the switch each user connects once through Jira, and that has to leave a link
the OAuth-mode resolver can match.

Runs against the real test database; only Jira, Redis, Keycloak and analytics
are mocked.
"""

import json
from contextlib import ExitStack, contextmanager
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest

from integrations.jira_dc.jira_dc_manager import JiraDcManager
from server.routes.integration.jira_dc import (
    JiraDcLinkCreate,
    create_workspace_link,
    get_current_workspace_link,
    jira_dc_callback,
    unlink_workspace,
)
from storage.jira_dc_integration_store import JiraDcIntegrationStore
from storage.jira_dc_user import JiraDcUser

JIRA_HOST = 'jira.example.com'
ROUTES = 'server.routes.integration.jira_dc'
MANAGER = 'integrations.jira_dc.jira_dc_manager'


@pytest.fixture(autouse=True)
def jira_dc_db(async_session_maker, oauth_v2_login_off):
    with patch(
        'storage.jira_dc_integration_store.a_session_maker', async_session_maker
    ):
        yield


class _Redis:
    """Keeps the OAuth state between the link request and Jira's callback."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def setex(self, key: str, ttl: int, value: str) -> bool:
        self.values[key] = value
        return True

    def get(self, key: str) -> str | None:
        return self.values.get(key)


def _jira(jira_user_key: str) -> MagicMock:
    """Jira's side of the OAuth exchange: a token, then whose token it is."""
    token = MagicMock(status_code=200)
    token.json.return_value = {
        'access_token': f'token-of-{jira_user_key}',
        'refresh_token': 'refresh',
        'expires_in': 3600,
    }
    myself = MagicMock(status_code=200)
    myself.json.return_value = {'key': jira_user_key}
    client = AsyncMock()
    client.post.return_value = token
    client.get.return_value = myself
    http = MagicMock()
    http.__aenter__ = AsyncMock(return_value=client)
    http.__aexit__ = AsyncMock(return_value=None)
    return http


@contextmanager
def _routes(user_id: str, oauth: bool, jira_user_key: str = 'unused'):
    """The Jira DC routes as an install in that link mode serves them to
    ``user_id``. Yields the Redis double holding the OAuth state."""
    user_auth = MagicMock()
    user_auth.get_user_id = AsyncMock(return_value=user_id)
    user_auth.get_user_email = AsyncMock(return_value='jdoe@example.com')
    token_manager = MagicMock()
    token_manager.encrypt_text.side_effect = lambda value: f'enc({value})'
    redis_client = _Redis()
    with ExitStack() as stack:
        for name, value in (
            ('JIRA_DC_ENABLE_OAUTH', oauth),
            ('JIRA_DC_BASE_URL', f'https://{JIRA_HOST}'),
            ('get_user_auth', AsyncMock(return_value=user_auth)),
            ('redis_client', redis_client),
            ('token_manager', token_manager),
        ):
            stack.enter_context(patch(f'{ROUTES}.{name}', value))
        stack.enter_context(patch(f'{ROUTES}.get_analytics_service', return_value=None))
        stack.enter_context(
            patch('httpx.AsyncClient', return_value=_jira(jira_user_key))
        )
        yield redis_client


async def _create_workspace(admin_user_id: str = 'admin') -> int:
    workspace = await JiraDcIntegrationStore().create_workspace(
        name=JIRA_HOST,
        admin_user_id=admin_user_id,
        org_id=None,
        encrypted_webhook_secret='webhook-secret',
        svc_acc_email='svc@example.com',
        encrypted_svc_acc_api_key='svc-key',
    )
    return workspace.id


async def _link_by_email_match(user_id: str, workspace_id: int) -> None:
    """The link a user gets while the install is in email-match mode."""
    await JiraDcIntegrationStore().get_or_create_active_email_link(
        user_id, workspace_id
    )


async def _connect(user_id: str, jira_user_key: str) -> None:
    """Click Connect on an OAuth-mode install and come back from Jira's consent
    page signed in as ``jira_user_key``."""
    with _routes(user_id, oauth=True, jira_user_key=jira_user_key):
        response = await create_workspace_link(
            MagicMock(), JiraDcLinkCreate(workspace_name=JIRA_HOST)
        )
        authorization_url = json.loads(response.body)['authorizationUrl']
        state = parse_qs(urlparse(authorization_url).query)['state'][0]
        await jira_dc_callback(MagicMock(), 'code', state)


async def _disconnect(user_id: str, oauth: bool) -> None:
    request = MagicMock()
    request.json = AsyncMock(return_value={})
    with _routes(user_id, oauth=oauth):
        await unlink_workspace(request)


async def _stored_link(user_id: str, workspace_id: int) -> JiraDcUser:
    link = await JiraDcIntegrationStore().get_user_by_keycloak_id_and_workspace(
        user_id, workspace_id
    )
    assert link is not None
    return link


async def _mention_author(jira_user_key: str, workspace_id: int) -> str | None:
    """The OpenHands user an OAuth-mode install takes a mention by Jira user
    ``jira_user_key`` to be from. The Jira email matches no OpenHands account,
    as with a corporate alias, so only the verified Jira user can identify them."""
    manager = JiraDcManager(MagicMock())
    manager.integration_store = JiraDcIntegrationStore()
    with (
        patch(f'{MANAGER}.JIRA_DC_ENABLE_OAUTH', True),
        patch(
            f'{MANAGER}.get_user_auth_from_keycloak_id',
            AsyncMock(return_value=MagicMock()),
        ),
    ):
        jira_dc_user, _ = await manager.authenticate_user(
            'alias@corp.example', jira_user_key, workspace_id
        )
    return jira_dc_user.keycloak_user_id if jira_dc_user else None


@pytest.mark.asyncio
@pytest.mark.parametrize('disconnect_first', [False, True])
async def test_connecting_after_the_switch_links_the_verified_jira_user(
    disconnect_first,
):
    user_id = str(uuid4())
    workspace_id = await _create_workspace()
    await _link_by_email_match(user_id, workspace_id)
    assert await _mention_author('JIRAUSER10001', workspace_id) is None
    if disconnect_first:
        await _disconnect(user_id, oauth=True)

    await _connect(user_id, 'JIRAUSER10001')

    link = await _stored_link(user_id, workspace_id)
    assert link.jira_dc_user_id == 'JIRAUSER10001'
    assert link.status == 'active'
    assert link.oauth_access_token_encrypted == 'enc(token-of-JIRAUSER10001)'
    assert await _mention_author('JIRAUSER10001', workspace_id) == user_id


@pytest.mark.asyncio
async def test_the_integration_owner_connects_after_the_switch():
    owner_id = str(uuid4())
    workspace_id = await _create_workspace(admin_user_id=owner_id)
    await _link_by_email_match(owner_id, workspace_id)

    await _connect(owner_id, 'JIRAUSER10001')

    assert await _mention_author('JIRAUSER10001', workspace_id) == owner_id


@pytest.mark.asyncio
async def test_the_owner_saving_the_setup_after_the_switch_links_their_jira_user():
    owner_id = str(uuid4())
    workspace_id = await _create_workspace(admin_user_id=owner_id)
    await _link_by_email_match(owner_id, workspace_id)

    with _routes(owner_id, oauth=True, jira_user_key='JIRAUSER10001') as redis_client:
        redis_client.setex(
            'state',
            600,
            json.dumps(
                {
                    'operation_type': 'workspace_integration',
                    'keycloak_user_id': owner_id,
                    'target_workspace': JIRA_HOST,
                    'webhook_secret': 'webhook-secret',
                    'svc_acc_email': 'svc@example.com',
                    'svc_acc_api_key': '',
                    'is_active': True,
                    'state': 'state',
                }
            ),
        )
        await jira_dc_callback(MagicMock(), 'code', 'state')

    link = await _stored_link(owner_id, workspace_id)
    assert link.jira_dc_user_id == 'JIRAUSER10001'
    assert link.oauth_access_token_encrypted == 'enc(token-of-JIRAUSER10001)'
    assert await _mention_author('JIRAUSER10001', workspace_id) == owner_id


@pytest.mark.asyncio
@pytest.mark.parametrize('disconnect_first', [False, True])
async def test_linking_by_email_match_keeps_the_verified_jira_user(disconnect_first):
    # Switching back to email match must not erase what a Jira sign-in proved:
    # the install may return to OAuth.
    user_id = str(uuid4())
    workspace_id = await _create_workspace()
    await _connect(user_id, 'JIRAUSER10001')
    if disconnect_first:
        await _disconnect(user_id, oauth=False)

    with _routes(user_id, oauth=False):
        await create_workspace_link(
            MagicMock(), JiraDcLinkCreate(workspace_name=JIRA_HOST)
        )

    link = await _stored_link(user_id, workspace_id)
    assert link.jira_dc_user_id == 'JIRAUSER10001'
    assert link.status == 'active'
    assert link.oauth_access_token_encrypted == 'enc(token-of-JIRAUSER10001)'


@pytest.mark.asyncio
async def test_connecting_as_another_jira_user_replaces_the_linked_one():
    user_id = str(uuid4())
    workspace_id = await _create_workspace()
    await _connect(user_id, 'JIRAUSER10001')

    await _connect(user_id, 'JIRAUSER20002')

    link = await _stored_link(user_id, workspace_id)
    assert link.jira_dc_user_id == 'JIRAUSER20002'
    assert link.oauth_access_token_encrypted == 'enc(token-of-JIRAUSER20002)'
    assert await _mention_author('JIRAUSER20002', workspace_id) == user_id
    assert await _mention_author('JIRAUSER10001', workspace_id) is None


async def _settings_link(user_id: str, oauth: bool):
    with _routes(user_id, oauth=oauth):
        return await get_current_workspace_link(MagicMock())


@pytest.mark.asyncio
async def test_settings_asks_an_email_match_link_to_connect_once_oauth_is_on():
    user_id = str(uuid4())
    workspace_id = await _create_workspace()
    await _link_by_email_match(user_id, workspace_id)

    assert (await _settings_link(user_id, oauth=True)).oauth_connect_required is True

    await _connect(user_id, 'JIRAUSER10001')

    assert (await _settings_link(user_id, oauth=True)).oauth_connect_required is False


@pytest.mark.asyncio
async def test_settings_never_asks_to_connect_in_email_match_mode():
    user_id = str(uuid4())
    workspace_id = await _create_workspace()
    await _link_by_email_match(user_id, workspace_id)

    assert (await _settings_link(user_id, oauth=False)).oauth_connect_required is False
