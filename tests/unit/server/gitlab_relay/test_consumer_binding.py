"""GitLab provider references bound to their redeemer (OHE-4328).

Fake identifiers, keys and secret values only. No network or database: the
sandbox store, the session-key resolver and the user context are patched.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError

from openhands.app_server.event_callback import webhook_router
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_store import SandboxGitLabAccess
from openhands.app_server.services.jwt_service import JwtAudience
from server.gitlab_relay import policy
from server.routes import service as service_routes
from server.routes.service import SecretLookupsRequest, create_secret_lookups
from server.services.secret_lookup_service import (
    CONSUMER_CLAIM,
    CONSUMER_SANDBOX_CLAIM,
    SecretLookupTarget,
    automations_service_key_matches,
)
from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore, SandboxGitLabRecord

USER_ID = str(uuid.UUID(int=1))
OTHER_USER_ID = str(uuid.UUID(int=9))
ORG_A = uuid.UUID(int=2)  # where the principal has a brokered sandbox
ORG_B = uuid.UUID(int=3)  # where the automation runs, in a direct sandbox
SANDBOX_B = 'sb-fake-direct-b'
OTHER_SANDBOX = 'sb-fake-other'
SERVICE_KEY = 'fake-service-key'
SESSION_KEY = 'fake-session-key'
CALLBACK_KEY = 'fake-callback-key'
FAKE_TOKEN = 'fake-gitlab-token-for-tests'

GITLAB_PROVIDER = {'provider_type': ProviderType.GITLAB.value}
SERVICE_BINDING = {CONSUMER_CLAIM: 'service'}
SANDBOX_BINDING = {CONSUMER_CLAIM: 'sandbox', CONSUMER_SANDBOX_CLAIM: SANDBOX_B}


def _record(**overrides) -> SandboxGitLabRecord:
    fields = {
        'sandbox_id': SANDBOX_B,
        'created_by_user_id': USER_ID,
        'credential_org_id': ORG_B,
        'gitlab_access': SandboxGitLabAccess.DIRECT.value,
    }
    fields.update(overrides)
    return SandboxGitLabRecord(**fields)


@pytest.fixture(autouse=True)
def service_key_env(monkeypatch):
    monkeypatch.setenv('AUTOMATIONS_SERVICE_KEY', SERVICE_KEY)


@pytest.fixture(params=[True, False], ids=['relay_on', 'relay_off'])
def relay_switch(request):
    with patch.object(policy, 'is_gitlab_relay_enabled', return_value=request.param):
        yield request.param


@pytest.fixture
def broker_only_orgs():
    """Orgs where only brokered GitLab access is allowed; none by default."""
    orgs: set[uuid.UUID] = set()
    with patch.object(
        policy, 'is_broker_enforced_for_org', side_effect=lambda org: org in orgs
    ):
        yield orgs


@pytest.fixture
def sandbox_rows(broker_only_orgs):
    """The persisted sandbox row; the user also has a brokered sandbox in org A."""
    with (
        patch.object(
            GitLabRelayLeaseStore,
            'get_sandbox_record',
            new=AsyncMock(return_value=_record()),
        ) as get_record,
        patch.object(
            GitLabRelayLeaseStore,
            'user_has_brokered_sandbox',
            new=AsyncMock(return_value=True),
        ) as has_brokered,
    ):
        yield get_record, has_brokered


@pytest.fixture
def session_sandbox():
    with patch.object(
        webhook_router,
        '_sandbox_id_for_credentials',
        new=AsyncMock(return_value=SANDBOX_B),
    ) as mock:
        yield mock


@pytest.fixture
def legacy_policy():
    with patch.object(
        policy, 'gitlab_grant_allowed', new=AsyncMock(return_value=True)
    ) as mock:
        yield mock


@pytest.fixture
def org_user_context():
    context = MagicMock()
    context.get_provider_tokens = AsyncMock(
        return_value={ProviderType.GITLAB: MagicMock()}
    )
    context.get_latest_token = AsyncMock(return_value=SecretStr(FAKE_TOKEN))
    context.get_named_oauth_secret_value = AsyncMock(return_value=SecretStr(FAKE_TOKEN))
    store = MagicMock()
    store.load = AsyncMock(return_value=MagicMock(custom_secrets={}))
    context.user_auth.get_secrets_store = AsyncMock(return_value=store)
    with patch.object(
        webhook_router,
        '_resolve_org_user_context',
        new=AsyncMock(return_value=context),
    ):
        yield context


def _assert_no_secret_read(context):
    context.get_provider_tokens.assert_not_awaited()
    context.get_latest_token.assert_not_awaited()
    context.get_named_oauth_secret_value.assert_not_awaited()
    context.user_auth.get_secrets_store.assert_not_awaited()


def _org_ref(**claims):
    return {'user_id': USER_ID, 'org_id': str(ORG_B), **claims}


# ---------------------------------------------------------------------------
# Minting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'fields',
    [
        {'automation_consumer': 'sandbox'},
        {'automation_consumer': 'service', 'sandbox_id': SANDBOX_B},
        {'sandbox_id': SANDBOX_B},
        {'automation_consumer': 'sandbox', 'sandbox_id': ''},
        {'automation_consumer': 'agent'},
    ],
)
def test_inconsistent_consumer_fields_are_rejected(fields):
    with pytest.raises(ValidationError):
        SecretLookupsRequest(names=['GITLAB_TOKEN'], **fields)


@pytest.fixture
def mint(monkeypatch):
    """create_secret_lookups with resolution patched; returns the JWS payloads."""
    targets = {
        'GITLAB_TOKEN': SecretLookupTarget(
            kind='provider', claims=dict(GITLAB_PROVIDER), provider='gitlab'
        ),
        'GITHUB_TOKEN': SecretLookupTarget(
            kind='provider',
            claims={'provider_type': ProviderType.GITHUB.value},
            provider='github',
        ),
        'PLUGINS_OAUTH': SecretLookupTarget(
            kind='oauth', claims={'oauth_provider_id': 7}
        ),
        'GITLAB_PAT': SecretLookupTarget(
            kind='custom', claims={'secret_name': 'GITLAB_PAT'}
        ),
    }
    monkeypatch.setattr(service_routes, 'AUTOMATIONS_SERVICE_KEY', SERVICE_KEY)
    monkeypatch.setattr(
        service_routes, 'is_active_org_member', AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        service_routes,
        'sandbox_secret_lookup_url',
        lambda: 'http://lookup.example.test/api/v1/webhooks/secrets',
    )
    monkeypatch.setattr(
        service_routes, 'user_auth_for_org', AsyncMock(return_value=MagicMock())
    )
    monkeypatch.setattr(
        service_routes,
        'resolve_secret_names',
        AsyncMock(return_value=(targets, [])),
    )
    monkeypatch.setattr(
        policy, 'is_gitlab_oauth_provider', AsyncMock(return_value=True)
    )
    jwt = MagicMock()
    jwt.create_jws_token.return_value = 'fake-signed-reference'

    async def run(key=SERVICE_KEY, **fields):
        response = await create_secret_lookups(
            user_id=USER_ID,
            org_id=ORG_B,
            request=SecretLookupsRequest(names=list(targets), **fields),
            x_service_api_key=key,
            jwt_service=jwt,
        )
        payloads = [
            call.kwargs['payload'] for call in jwt.create_jws_token.call_args_list
        ]
        for call in jwt.create_jws_token.call_args_list:
            assert call.kwargs['audience'] == JwtAudience.SECRET_LOOKUP
        return response, payloads, jwt

    return run


def _payload_for(payloads, **target):
    (match,) = [p for p in payloads if all(p.get(k) == v for k, v in target.items())]
    return match


@pytest.mark.parametrize(
    ('fields', 'binding'),
    [
        ({'automation_consumer': 'service'}, SERVICE_BINDING),
        ({'automation_consumer': 'sandbox', 'sandbox_id': SANDBOX_B}, SANDBOX_BINDING),
    ],
)
async def test_mint_binds_only_provider_backed_gitlab_references(mint, fields, binding):
    response, payloads, _jwt = await mint(**fields)

    assert response.consumer_binding == fields['automation_consumer']
    for name, target in [
        ('GITLAB_TOKEN', GITLAB_PROVIDER),
        ('PLUGINS_OAUTH', {'oauth_provider_id': 7}),
    ]:
        payload = _payload_for(payloads, **target)
        assert {k: payload[k] for k in binding} == binding
        assert response.secrets[name].consumer == fields['automation_consumer']
    for name, target in [
        ('GITHUB_TOKEN', {'provider_type': ProviderType.GITHUB.value}),
        ('GITLAB_PAT', {'secret_name': 'GITLAB_PAT'}),
    ]:
        payload = _payload_for(payloads, **target)
        assert CONSUMER_CLAIM not in payload
        assert CONSUMER_SANDBOX_CLAIM not in payload
        assert response.secrets[name].consumer is None
    # The legacy credential-helper claim is never reused for the binding.
    assert all('sandbox_id' not in payload for payload in payloads)


async def test_mint_without_a_consumer_is_unchanged(mint):
    response, payloads, _jwt = await mint()

    assert response.consumer_binding is None
    assert all(CONSUMER_CLAIM not in payload for payload in payloads)
    assert all(ref.consumer is None for ref in response.secrets.values())


async def test_mint_requires_the_service_key(mint):
    with pytest.raises(HTTPException) as exc:
        await mint(key='fake-wrong-key', automation_consumer='service')

    assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# Redemption: the automations service's preflight
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'target', [GITLAB_PROVIDER, {'oauth_provider_id': 7}], ids=['provider', 'oauth']
)
async def test_service_reference_resolves_with_the_service_key(
    target, org_user_context, legacy_policy, broker_only_orgs, sandbox_rows
):
    response = await webhook_router._get_org_secret(
        _org_ref(**target, **SERVICE_BINDING), USER_ID, service_api_key=SERVICE_KEY
    )

    assert response.body == FAKE_TOKEN.encode()
    # The user's brokered sandbox in another org does not matter.
    legacy_policy.assert_not_awaited()
    sandbox_rows[1].assert_not_awaited()


@pytest.mark.parametrize(
    ('service_key', 'session_key', 'extra'),
    [
        pytest.param(None, None, {}, id='no_key'),
        pytest.param('fake-wrong-key', None, {}, id='wrong_key'),
        pytest.param(None, SESSION_KEY, {}, id='session_key_instead'),
        pytest.param(
            SERVICE_KEY, None, {CONSUMER_SANDBOX_CLAIM: SANDBOX_B}, id='sandbox_claim'
        ),
    ],
)
async def test_service_reference_without_its_proof_reads_no_secret(
    service_key, session_key, extra, org_user_context, legacy_policy, broker_only_orgs
):
    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(
            _org_ref(**GITLAB_PROVIDER, **SERVICE_BINDING, **extra),
            USER_ID,
            service_api_key=service_key,
            session_api_key=session_key,
        )

    assert exc.value.status_code == 403
    _assert_no_secret_read(org_user_context)
    legacy_policy.assert_not_awaited()


async def test_service_reference_of_a_broker_only_org_is_refused(
    org_user_context, broker_only_orgs
):
    broker_only_orgs.add(ORG_B)

    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(
            _org_ref(**GITLAB_PROVIDER, **SERVICE_BINDING),
            USER_ID,
            service_api_key=SERVICE_KEY,
        )

    assert exc.value.status_code == 403
    _assert_no_secret_read(org_user_context)


async def test_service_key_unset_never_matches(monkeypatch):
    monkeypatch.delenv('AUTOMATIONS_SERVICE_KEY')

    assert not automations_service_key_matches('')
    assert not automations_service_key_matches(SERVICE_KEY)


# ---------------------------------------------------------------------------
# Redemption: the agent server of one sandbox
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'target', [GITLAB_PROVIDER, {'oauth_provider_id': 7}], ids=['provider', 'oauth']
)
async def test_direct_sandbox_in_org_b_resolves_despite_brokered_sandbox_in_org_a(
    target, relay_switch, sandbox_rows, session_sandbox, org_user_context, legacy_policy
):
    get_record, has_brokered = sandbox_rows

    response = await webhook_router._get_org_secret(
        _org_ref(**target, **SANDBOX_BINDING),
        USER_ID,
        callback_key=CALLBACK_KEY,
        session_api_key=SESSION_KEY,
    )

    assert response.body == FAKE_TOKEN.encode()
    session_sandbox.assert_awaited_once_with(CALLBACK_KEY, SESSION_KEY)
    get_record.assert_awaited_once_with(SANDBOX_B)
    has_brokered.assert_not_awaited()
    legacy_policy.assert_not_awaited()


@pytest.mark.parametrize(
    ('callback_key', 'session_sandbox_id'),
    [
        pytest.param(None, None, id='no_credential'),
        pytest.param(CALLBACK_KEY, OTHER_SANDBOX, id='another_sandbox'),
        pytest.param(CALLBACK_KEY, None, id='unknown_credential'),
    ],
)
async def test_sandbox_reference_needs_that_sandbox_credential(
    callback_key,
    session_sandbox_id,
    relay_switch,
    sandbox_rows,
    session_sandbox,
    org_user_context,
):
    session_sandbox.return_value = session_sandbox_id

    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(
            _org_ref(**GITLAB_PROVIDER, **SANDBOX_BINDING),
            USER_ID,
            service_api_key=SERVICE_KEY,
            callback_key=callback_key,
        )

    assert exc.value.status_code == 403
    _assert_no_secret_read(org_user_context)
    sandbox_rows[0].assert_not_awaited()


@pytest.mark.parametrize(
    'row',
    [
        pytest.param(None, id='missing_row'),
        pytest.param(
            _record(gitlab_access=SandboxGitLabAccess.BROKERED.value), id='brokered'
        ),
        pytest.param(_record(created_by_user_id=OTHER_USER_ID), id='other_owner'),
        pytest.param(_record(created_by_user_id=None), id='no_owner'),
        pytest.param(_record(credential_org_id=ORG_A), id='other_org'),
        pytest.param(_record(credential_org_id=None), id='no_org'),
    ],
)
async def test_sandbox_reference_with_a_wrong_or_unverified_row_reads_no_secret(
    row, relay_switch, sandbox_rows, session_sandbox, org_user_context
):
    sandbox_rows[0].return_value = row

    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(
            _org_ref(**GITLAB_PROVIDER, **SANDBOX_BINDING),
            USER_ID,
            callback_key=CALLBACK_KEY,
        )

    assert exc.value.status_code == 403
    _assert_no_secret_read(org_user_context)


async def test_sandbox_reference_of_a_broker_only_org_is_refused(
    relay_switch, sandbox_rows, broker_only_orgs, session_sandbox, org_user_context
):
    broker_only_orgs.add(ORG_B)

    with pytest.raises(HTTPException):
        await webhook_router._get_org_secret(
            _org_ref(**GITLAB_PROVIDER, **SANDBOX_BINDING),
            USER_ID,
            callback_key=CALLBACK_KEY,
        )

    _assert_no_secret_read(org_user_context)
    sandbox_rows[0].assert_not_awaited()


async def test_sandbox_row_lookup_failure_refuses(relay_switch, broker_only_orgs):
    with patch.object(
        GitLabRelayLeaseStore,
        'get_sandbox_record',
        new=AsyncMock(side_effect=RuntimeError('fake outage')),
    ):
        assert not await policy.gitlab_bound_sandbox_grant_allowed(
            USER_ID, sandbox_id=SANDBOX_B, org_id=ORG_B
        )


@pytest.mark.parametrize(
    'binding',
    [
        pytest.param({CONSUMER_CLAIM: 'agent'}, id='unknown_consumer'),
        pytest.param({CONSUMER_CLAIM: 'sandbox'}, id='sandbox_without_id'),
    ],
)
async def test_malformed_bindings_are_refused(
    binding, session_sandbox, org_user_context, sandbox_rows
):
    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(
            _org_ref(**GITLAB_PROVIDER, **binding),
            USER_ID,
            service_api_key=SERVICE_KEY,
            callback_key=CALLBACK_KEY,
        )

    assert exc.value.status_code == 403
    _assert_no_secret_read(org_user_context)


async def test_a_bound_custom_secret_is_refused(org_user_context, session_sandbox):
    with pytest.raises(HTTPException) as exc:
        await webhook_router._get_org_secret(
            _org_ref(secret_name='GITLAB_TOKEN', **SERVICE_BINDING),
            USER_ID,
            service_api_key=SERVICE_KEY,
        )

    assert exc.value.status_code == 403
    _assert_no_secret_read(org_user_context)


async def test_unbound_org_reference_keeps_the_existing_policy(
    org_user_context, legacy_policy, session_sandbox
):
    await webhook_router._get_org_secret(
        _org_ref(**GITLAB_PROVIDER),
        USER_ID,
        service_api_key=SERVICE_KEY,
        callback_key=CALLBACK_KEY,
    )

    legacy_policy.assert_awaited_once()
    session_sandbox.assert_not_awaited()


# ---------------------------------------------------------------------------
# The endpoint and the credential resolver
# ---------------------------------------------------------------------------


def _jwt_returning(payload):
    jwt = MagicMock()
    jwt.verify_jws_token.return_value = payload
    return jwt


async def test_endpoint_passes_every_proof_to_org_references():
    payload = _org_ref(
        **GITLAB_PROVIDER,
        **SANDBOX_BINDING,
        aud=JwtAudience.SECRET_LOOKUP.value,
        exp=2_000_000_000,
    )
    with patch.object(
        webhook_router, '_get_org_secret', new=AsyncMock(return_value='fake-response')
    ) as get_org_secret:
        await webhook_router.get_secret(
            access_token='fake-reference',
            jwt_service=_jwt_returning(payload),
            service_api_key='fake-service-header',
            session_api_key='fake-session-header',
            callback_key='fake-callback-header',
        )

    get_org_secret.assert_awaited_once_with(
        payload,
        USER_ID,
        service_api_key='fake-service-header',
        session_api_key='fake-session-header',
        callback_key='fake-callback-header',
    )


async def test_endpoint_refuses_a_binding_without_an_org():
    payload = {'user_id': USER_ID, **GITLAB_PROVIDER, **SERVICE_BINDING}

    with pytest.raises(HTTPException) as exc:
        await webhook_router.get_secret(
            access_token='fake-reference',
            jwt_service=_jwt_returning(payload),
            service_api_key=SERVICE_KEY,
            session_api_key=None,
        )

    assert exc.value.status_code == 401


def _sandbox_service(*, by_session=None, by_callback=None):
    service = MagicMock()
    service.get_sandbox_record_by_session_api_key = by_session or AsyncMock(
        return_value=None
    )
    service.get_sandbox_record_by_callback_key = by_callback or AsyncMock(
        return_value=None
    )
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=service)
    manager.__aexit__ = AsyncMock(return_value=False)
    return manager


def _sandbox_record(*, has_callback_key):
    return MagicMock(id=SANDBOX_B, has_callback_key=has_callback_key)


@pytest.mark.parametrize(
    ('callback_key', 'session_key', 'by_callback', 'by_session', 'expected'),
    [
        pytest.param(
            CALLBACK_KEY,
            None,
            AsyncMock(return_value=_sandbox_record(has_callback_key=True)),
            AsyncMock(return_value=None),
            SANDBOX_B,
            id='callback_key',
        ),
        pytest.param(
            CALLBACK_KEY,
            SESSION_KEY,
            AsyncMock(return_value=None),
            AsyncMock(return_value=_sandbox_record(has_callback_key=False)),
            None,
            id='wrong_callback_key_is_not_rescued_by_the_session_key',
        ),
        pytest.param(
            None,
            SESSION_KEY,
            AsyncMock(return_value=None),
            AsyncMock(return_value=_sandbox_record(has_callback_key=True)),
            None,
            id='session_key_of_a_sandbox_with_a_callback_key',
        ),
        pytest.param(
            None,
            SESSION_KEY,
            AsyncMock(return_value=None),
            AsyncMock(return_value=_sandbox_record(has_callback_key=False)),
            SANDBOX_B,
            id='session_key_of_a_sandbox_without_a_callback_key',
        ),
        pytest.param(
            None,
            SESSION_KEY,
            AsyncMock(return_value=None),
            AsyncMock(return_value=None),
            None,
            id='unknown_session_key',
        ),
        pytest.param(
            CALLBACK_KEY,
            None,
            AsyncMock(side_effect=RuntimeError('fake outage')),
            AsyncMock(return_value=None),
            None,
            id='error',
        ),
        pytest.param(
            None, None, AsyncMock(return_value=None), AsyncMock(), None, id='none'
        ),
    ],
)
async def test_sandbox_credential_resolver(
    callback_key, session_key, by_callback, by_session, expected
):
    manager = _sandbox_service(by_session=by_session, by_callback=by_callback)
    with patch.object(webhook_router, 'get_sandbox_service', return_value=manager):
        result = await webhook_router._sandbox_id_for_credentials(
            callback_key, session_key
        )

    assert result == expected
    if callback_key:
        by_session.assert_not_awaited()
