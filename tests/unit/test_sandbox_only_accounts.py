"""Unpaid accounts are restricted to sandbox-only keys until a Stripe payment."""

import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import stripe

import openhands.app_server.config  # noqa: F401
from openhands.app_server.settings.settings_models import Settings
from server.routes.billing import success_callback
from server.services import sandbox_only_sweep
from storage.billing_session import BillingSession
from storage.lite_llm_manager import LiteLlmManager
from storage.org import Org
from storage.user import User


class FakeLiteLlm:
    """In-memory stand-in for the LiteLLM proxy's management API."""

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.teams: dict[str, dict] = {}
        self.fail_user_updates = False
        self.on_team_list = lambda: None

    def add(self, team_id, max_budget, spend=0.0, metadata=None):
        self.users[team_id] = {'version': '1', **(metadata or {})}
        self.teams[team_id] = {
            'team_id': team_id,
            'max_budget': max_budget,
            'spend': spend,
            'models': [],
        }

    def sandbox_only(self, user_id):
        return self.users[user_id].get('sandbox_only')

    def handle(self, request):
        path = request.url.path
        params = request.url.params
        body = json.loads(request.content) if request.content else {}

        if path == '/v2/user/info':
            user_id = params['user_id']
            if user_id not in self.users:
                return httpx.Response(404, json={})
            return httpx.Response(
                200, json={'user_id': user_id, 'metadata': self.users[user_id]}
            )
        if path in ('/user/new', '/user/update'):
            if path == '/user/update' and self.fail_user_updates:
                return httpx.Response(500, json={})
            if 'metadata' in body:
                self.users[body['user_id']] = body['metadata']
        if path in ('/team/new', '/team/update'):
            self.teams.setdefault(
                body['team_id'], {'max_budget': None, 'spend': 0}
            ).update(body)
        if path == '/team/info':
            team = self.teams.get(params['team_id'])
            if team is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={'team_info': team, 'team_memberships': []})
        if path == '/v2/team/list':
            page = int(params['page'])
            teams = [dict(team) for team in self.teams.values()]
            self.on_team_list()
            # Two per page, so that pagination is exercised.
            return httpx.Response(
                200,
                json={
                    'teams': teams[(page - 1) * 2 : page * 2],
                    'total_pages': (len(teams) + 1) // 2,
                },
            )
        return httpx.Response(200, json={'key': 'sk-test', 'keys': []})


@pytest.fixture
def litellm():
    fake = FakeLiteLlm()
    real_client = httpx.AsyncClient

    class Client(real_client):
        def __init__(self, *args, **kwargs):
            kwargs.pop('verify', None)
            super().__init__(
                *args, **kwargs, transport=httpx.MockTransport(fake.handle)
            )

    with (
        patch('storage.lite_llm_manager.ENABLE_LEGACY_LITELLM', True),
        patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test-key'),
        patch('storage.lite_llm_manager.LITE_LLM_API_URL', 'http://litellm'),
        patch('httpx.AsyncClient', Client),
    ):
        yield fake


@pytest.fixture
def billing_enabled():
    with (
        patch(
            'storage.lite_llm_manager._is_billing_enabled',
            AsyncMock(return_value=True),
        ),
        patch.object(
            sandbox_only_sweep, '_is_billing_enabled', AsyncMock(return_value=True)
        ),
    ):
        yield


@pytest.fixture
def sweep_db(async_session_maker):
    with patch.object(sandbox_only_sweep, 'a_session_maker', async_session_maker):
        yield


async def _add_account(async_session_maker):
    """A user with their personal org, whose ids are equal."""
    user_id = uuid.uuid4()
    async with async_session_maker() as session:
        session.add(Org(id=user_id, name=f'user_{user_id}'))
        session.add(User(id=user_id, current_org_id=user_id))
        await session.commit()
    return str(user_id)


async def _provision(org_id, user_id):
    token_manager = MagicMock()
    token_manager.get_user_info_from_user_id = AsyncMock(return_value={})
    # Keycloak is an external service.
    with (
        patch('storage.lite_llm_manager.TokenManager', return_value=token_manager),
        patch(
            'storage.org_budget_provisioning.provision_budget_member',
            AsyncMock(return_value=False),
        ),
    ):
        await LiteLlmManager.create_entries(
            org_id, user_id, Settings(), create_user=False
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'personal,max_budget,flagged',
    [(True, 0.0, True), (True, 25.0, None), (False, 0.0, None)],
)
async def test_signup_flags_only_personal_accounts_without_credits(
    litellm, billing_enabled, personal, max_budget, flagged
):
    user_id = str(uuid.uuid4())
    org_id = user_id if personal else str(uuid.uuid4())
    litellm.add(org_id, max_budget)
    litellm.users[user_id] = {'version': '1'}

    with patch.object(
        LiteLlmManager, '_team_alias_for_org', AsyncMock(return_value='alias')
    ):
        await _provision(org_id, user_id)

    assert litellm.sandbox_only(user_id) is flagged
    assert litellm.users[user_id]['version'] == '1'


@pytest.mark.asyncio
async def test_sweep_flags_personal_accounts_that_spent_their_budget(
    litellm, billing_enabled, sweep_db, async_session_maker
):
    funded = await _add_account(async_session_maker)
    free_tier = await _add_account(async_session_maker)
    exhausted = await _add_account(async_session_maker)
    zero = await _add_account(async_session_maker)
    team_org = str(uuid.uuid4())
    litellm.add(funded, 10.0, spend=9.0)
    litellm.add(free_tier, None, spend=3.0)
    litellm.add(exhausted, 10.0, spend=10.5, metadata={'model': 'm'})
    litellm.add(zero, 0.0)
    litellm.add(team_org, 10.0, spend=10.0)

    await sandbox_only_sweep.flag_exhausted_personal_workspaces()

    assert litellm.users[exhausted] == {
        'version': '1',
        'model': 'm',
        'sandbox_only': True,
    }
    assert litellm.sandbox_only(zero) is True
    for untouched in (funded, free_tier, team_org):
        assert litellm.sandbox_only(untouched) is None


@pytest.mark.asyncio
async def test_sweep_does_not_restrict_an_account_paid_during_the_run(
    litellm, billing_enabled, sweep_db, async_session_maker
):
    user_id = await _add_account(async_session_maker)
    litellm.add(user_id, 10.0, spend=10.0)
    litellm.on_team_list = lambda: litellm.teams[user_id].update(max_budget=35.0)

    await sandbox_only_sweep.flag_exhausted_personal_workspaces()

    assert litellm.sandbox_only(user_id) is False


@pytest.mark.asyncio
async def test_sweep_does_nothing_with_billing_off(
    litellm, sweep_db, async_session_maker
):
    user_id = await _add_account(async_session_maker)
    litellm.add(user_id, 10.0, spend=10.0)

    with patch.object(
        sandbox_only_sweep, '_is_billing_enabled', AsyncMock(return_value=False)
    ):
        await sandbox_only_sweep.flag_exhausted_personal_workspaces()

    assert litellm.sandbox_only(user_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('update_fails', [False, True])
async def test_stripe_payment_lifts_the_restriction(
    litellm, async_session_maker, update_fails
):
    user_id = await _add_account(async_session_maker)
    litellm.add(user_id, None, metadata={'sandbox_only': True})
    litellm.fail_user_updates = update_fails
    async with async_session_maker() as session:
        session.add(
            BillingSession(id='cs_test', user_id=user_id, price=25, price_code='NA')
        )
        await session.commit()
    paid = MagicMock(status='complete', payment_status='paid', amount_subtotal=2500)
    request = MagicMock(hostname='test.com', headers={})

    with (
        patch('server.routes.billing.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch.object(stripe.checkout.Session, 'retrieve', return_value=paid),
        patch.object(
            LiteLlmManager,
            'get_user_team_info',
            AsyncMock(
                return_value={'spend': 0, 'litellm_budget_table': {'max_budget': None}}
            ),
        ),
    ):
        response = await success_callback('cs_test', request)

    assert response.status_code == 302
    assert litellm.teams[user_id]['max_budget'] == 25.0
    assert litellm.sandbox_only(user_id) is update_fails
    async with async_session_maker() as session:
        assert (await session.get(BillingSession, 'cs_test')).status == 'completed'
