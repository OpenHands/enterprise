"""The LLM gateway admin API end to end: PostgreSQL, the real auth path, and a local
gateway that accepts one key."""

import socket

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, update

from server.auth.auth_error import AuthError
from server.auth.saas_user_auth import SaasUserAuth
from server.llm_gateway import admin_service
from server.llm_gateway.admin_routes import build_router
from server.llm_gateway.contract import CustomerGatewayDenied
from storage.audit_event import AuditEvent
from storage.customer_gateway import CustomerGatewayMemberCredential
from storage.customer_gateway_store import CustomerGatewayStore, fingerprint
from storage.gateway_config import StoredGatewayConfig
from storage.org_member import OrgMember
from storage.user import User
from tests.unit.server.llm_gateway.conftest import (
    GATEWAY_CONFIG,
    GATEWAY_KEY,
    api_key,
    running_sandbox,
    signed_in,
)

MEMBER_EMAIL = 'member@customer.example'


def _app(preset_auth: SaasUserAuth | None) -> FastAPI:
    app = FastAPI()

    if preset_auth is not None:

        @app.middleware('http')
        async def preset(request: Request, call_next):
            request.state.user_auth = preset_auth
            return await call_next(request)

    app.include_router(build_router())

    @app.exception_handler(AuthError)
    async def unauthenticated(request: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse(status_code=401, content={'detail': str(exc)})

    return app


async def _call(org, method, path='', *, auth=None, headers=None, json=None):
    transport = httpx.ASGITransport(app=_app(auth))
    async with httpx.AsyncClient(transport=transport, base_url='http://t') as client:
        return await client.request(
            method,
            f'/api/organizations/{org.id}/llm-gateway{path}',
            headers=headers or {},
            json=json,
        )


def _config(base_url):
    return {**GATEWAY_CONFIG, 'base_url': base_url}


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def _stored(session_maker, org_id):
    with session_maker() as s:
        return s.execute(
            select(StoredGatewayConfig).where(StoredGatewayConfig.org_id == org_id)
        ).scalar_one_or_none()


def _credentials(session_maker, org_id):
    table = CustomerGatewayMemberCredential
    with session_maker() as s:
        return s.execute(select(table).where(table.org_id == org_id)).scalars().all()


@pytest.fixture
def admin(org):
    return signed_in(org.admin)


@pytest.fixture
async def configured(org, admin, fake_gateway, session_maker):
    """The org's gateway saved through the API, and the member's email set."""
    with session_maker() as s:
        s.execute(update(User).where(User.id == org.member).values(email=MEMBER_EMAIL))
        s.commit()
    response = await _call(
        org, 'PUT', auth=admin, json={'config': _config(fake_gateway), 'enabled': True}
    )
    assert response.status_code == 200, response.text
    return org


async def _set_key(org, auth, key=GATEWAY_KEY, models=('alias-a',), user=None):
    return await _call(
        org,
        'PUT',
        f'/credentials/{user or org.member}',
        auth=auth,
        json={'key': key, 'models': list(models)},
    )


# 2.3: the org's gateway configuration


async def test_an_org_without_a_gateway_reads_as_404(org, admin):
    response = await _call(org, 'GET', auth=admin)
    assert response.status_code == 404


async def test_put_probes_then_saves_and_turning_on_sets_enabled_since(
    org, admin, fake_gateway
):
    response = await _call(
        org, 'PUT', auth=admin, json={'config': _config(fake_gateway), 'enabled': True}
    )
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved['gateway_id'].startswith('gw-')
    assert saved['kind'] == 'openai_compatible'
    assert saved['config']['base_url'] == fake_gateway
    assert saved['config']['models'] == GATEWAY_CONFIG['models']
    assert saved['config_error'] is None
    assert saved['enabled'] is True and saved['enabled_since'] is not None
    assert saved['updated_by'] == f'user:{org.admin} via session'
    assert (await _call(org, 'GET', auth=admin)).json() == saved


async def test_put_refuses_an_unreachable_gateway_and_saves_nothing(
    org, admin, fake_gateway, session_maker
):
    unreachable = f'http://127.0.0.1:{_closed_port()}/v1'
    response = await _call(
        org, 'PUT', auth=admin, json={'config': _config(unreachable), 'enabled': True}
    )
    assert response.status_code == 422
    assert response.json()['detail'] == 'the gateway check failed: unreachable'
    assert _stored(session_maker, org.id) is None


async def test_a_gateway_that_is_down_can_still_be_turned_off(
    configured, admin, fake_gateway, session_maker
):
    org = configured
    down = _config(f'http://127.0.0.1:{_closed_port()}/v1')

    off = await _call(org, 'PUT', auth=admin, json={'config': down, 'enabled': False})
    on = await _call(org, 'PUT', auth=admin, json={'config': down, 'enabled': True})

    assert off.status_code == 200, off.text
    assert off.json()['enabled'] is False and off.json()['enabled_since'] is None
    assert on.status_code == 422
    assert on.json()['detail'] == 'the gateway check failed: unreachable'
    assert _stored(session_maker, org.id).enabled is False


async def test_put_refuses_unknown_config_fields_and_saves_nothing(
    org, admin, fake_gateway, session_maker
):
    config = {**_config(fake_gateway), 'defualt_alias': 'alias-b', 'api_key': 'sk-x1'}
    response = await _call(
        org, 'PUT', auth=admin, json={'config': config, 'enabled': True}
    )
    assert response.status_code == 422
    assert "unknown fields: ['api_key', 'defualt_alias']" in response.json()['detail']
    assert 'sk-x1' not in response.text
    assert _stored(session_maker, org.id) is None


async def _moved(org, admin, base_url, **extra):
    return await _call(
        org,
        'PUT',
        auth=admin,
        json={'config': _config(base_url), 'enabled': True, **extra},
    )


async def test_moving_the_gateway_to_another_host_needs_consent_and_removes_keys(
    configured, admin, open_models_gateway, session_maker
):
    org = configured
    await _set_key(org, admin)

    refused = await _moved(org, admin, open_models_gateway)
    assert refused.status_code == 409
    assert 'removes the 1 member keys' in refused.json()['detail']
    assert len(_credentials(session_maker, org.id)) == 1
    assert _stored(session_maker, org.id).config['base_url'] != open_models_gateway

    moved = await _moved(org, admin, open_models_gateway, remove_member_keys=True)
    assert moved.status_code == 200, moved.text
    assert moved.json()['config']['base_url'] == open_models_gateway
    # The row stays, without its key, so the list shows who needs a new one.
    [row] = _credentials(session_maker, org.id)
    assert (row.ciphertext, row.fingerprint, row.last_validated_at) == (None,) * 3
    [status] = (await _call(org, 'GET', '/credentials', auth=admin)).json()
    assert status['user_id'] == str(org.member)
    assert (status['fingerprint'], status['last_validated_at']) == (None, None)


async def test_a_member_disabled_before_a_host_move_stays_disabled_after_it(
    configured, admin, open_models_gateway, session_maker
):
    """Setting the key again after a move is a rotation: the member's enabled flag
    stays, and no inference token from before the move works again."""
    org = configured
    await _set_key(org, admin)
    [row] = _credentials(session_maker, org.id)
    before_disable = row.policy_version
    await _call(
        org, 'PATCH', f'/credentials/{org.member}', auth=admin, json={'enabled': False}
    )
    [row] = _credentials(session_maker, org.id)
    disabled = row.policy_version

    moved = await _moved(org, admin, open_models_gateway, remove_member_keys=True)
    assert moved.status_code == 200, moved.text
    assert await _denied(org, org.member, disabled) == 'no_credential'
    rekeyed = await _set_key(org, admin, key='sk-any-key-for-the-open-gateway')

    assert rekeyed.status_code == 200, rekeyed.text
    assert rekeyed.json()['enabled'] is False
    assert rekeyed.json()['credential_version'] == 2
    assert await _denied(org, org.member, disabled) == 'credential_disabled'
    await _call(
        org, 'PATCH', f'/credentials/{org.member}', auth=admin, json={'enabled': True}
    )
    [row] = _credentials(session_maker, org.id)
    assert row.policy_version > disabled > before_disable
    assert await _denied(org, org.member, before_disable) == 'token_revoked'
    # Issued before the move, while the member was disabled: still refused.
    assert await _denied(org, org.member, disabled) == 'token_revoked'
    assert await _denied(org, org.member, row.policy_version) == 'allowed'


async def test_a_member_without_a_key_after_a_move_can_be_disabled_or_removed(
    configured, admin, open_models_gateway, session_maker
):
    org = configured
    await _set_key(org, admin)
    await _moved(org, admin, open_models_gateway, remove_member_keys=True)

    off = await _call(
        org, 'PATCH', f'/credentials/{org.member}', auth=admin, json={'enabled': False}
    )
    assert off.status_code == 200, off.text
    assert (off.json()['enabled'], off.json()['fingerprint']) == (False, None)
    removed = await _call(org, 'DELETE', f'/credentials/{org.member}', auth=admin)
    assert removed.status_code == 204, removed.text
    assert _credentials(session_maker, org.id) == []


async def test_a_path_change_on_the_same_host_keeps_the_keys(
    configured, admin, fake_gateway, session_maker
):
    await _set_key(configured, admin)
    new_path = fake_gateway.removesuffix('/v1') + '/api/v1'
    response = await _moved(configured, admin, new_path)
    assert response.status_code == 200, response.text
    assert response.json()['config']['base_url'] == new_path
    assert len(_credentials(session_maker, configured.id)) == 1


async def test_saves_are_in_the_org_audit_log(
    configured, admin, open_models_gateway, fake_gateway, session_maker
):
    org = configured
    await _set_key(org, admin)
    # Consent alone removes nothing: the host is the same.
    await _moved(org, admin, fake_gateway, remove_member_keys=True)
    await _moved(org, admin, open_models_gateway, remove_member_keys=True)

    with session_maker() as s:
        events = s.execute(select(AuditEvent).order_by(AuditEvent.id)).scalars().all()
    created, key_set, same_host, moved = events
    assert [e.action for e in events] == [
        'org.llm_gateway.updated',
        'org.llm_gateway.member_key.set',
        'org.llm_gateway.updated',
        'org.llm_gateway.updated',
    ]
    assert all(e.org_id == org.id for e in events)
    assert all(str(e.actor_user_id) == str(org.admin) for e in events)
    assert {'field': 'base_url', 'old': None, 'new': fake_gateway} in created.changes
    assert {
        'field': 'base_url',
        'old': fake_gateway,
        'new': open_models_gateway,
    } in moved.changes
    for event, removed in ((same_host, 0), (moved, 1)):
        assert event.event_metadata['remove_member_keys'] is True
        assert event.event_metadata['member_keys_removed'] == removed
    assert key_set.target_id == str(org.member)
    assert {'field': 'credential_version', 'old': None, 'new': 1} in key_set.changes
    assert key_set.event_metadata['validated'] is True
    assert all(GATEWAY_KEY not in str(e.changes) for e in events)


async def test_put_refuses_an_invalid_config_and_saves_nothing(
    org, admin, session_maker
):
    response = await _call(
        org,
        'PUT',
        auth=admin,
        json={'config': {**GATEWAY_CONFIG, 'models': {}}, 'enabled': True},
    )
    assert response.status_code == 422
    assert response.json()['detail'].startswith('invalid gateway configuration: ')
    assert _stored(session_maker, org.id) is None


async def test_an_edit_keeps_the_gateway_id_and_only_off_to_on_moves_enabled_since(
    configured, admin, fake_gateway
):
    org = configured
    first = (await _call(org, 'GET', auth=admin)).json()
    edited_config = {**_config(fake_gateway), 'default_alias': 'alias-b'}

    edited = await _call(
        org, 'PUT', auth=admin, json={'config': edited_config, 'enabled': True}
    )
    off = await _call(
        org, 'PUT', auth=admin, json={'config': edited_config, 'enabled': False}
    )
    on = await _call(
        org, 'PUT', auth=admin, json={'config': edited_config, 'enabled': True}
    )

    assert edited.json()['gateway_id'] == first['gateway_id']
    assert edited.json()['enabled_since'] == first['enabled_since']
    assert edited.json()['config']['default_alias'] == 'alias-b'
    assert off.json()['enabled'] is False and off.json()['enabled_since'] is None
    assert on.json()['gateway_id'] == first['gateway_id']
    assert on.json()['enabled_since'] > first['enabled_since']


async def test_probe_checks_a_config_without_saving_it(
    org, admin, fake_gateway, session_maker
):
    reachable = await _call(
        org, 'POST', '/probe', auth=admin, json={'config': _config(fake_gateway)}
    )
    unreachable = await _call(
        org,
        'POST',
        '/probe',
        auth=admin,
        json={'config': _config(f'http://127.0.0.1:{_closed_port()}/v1')},
    )
    invalid = await _call(org, 'POST', '/probe', auth=admin, json={'config': {}})

    # The fake gateway answers 401 without a key, as a real one does.
    assert reachable.json() == {'ok': True, 'detail': 'HTTP 401'}
    assert unreachable.json() == {'ok': False, 'detail': 'unreachable'}
    assert invalid.status_code == 422
    assert _stored(session_maker, org.id) is None


async def test_a_stored_config_that_no_longer_validates_is_reported_not_hidden(
    configured, admin, monkeypatch
):
    monkeypatch.delenv('CUSTOMER_GATEWAY_ALLOW_HTTP_TEST_ONLY')
    response = await _call(configured, 'GET', auth=admin)
    assert response.status_code == 200
    gateway = response.json()
    assert gateway['config'] is None
    assert 'base_url must be https' in gateway['config_error']


# 2.4: set or rotate one member's key


async def test_a_key_the_gateway_accepts_is_saved_and_marked_validated(
    configured, admin, session_maker, gateway_keys_seen
):
    response = await _set_key(configured, admin)
    assert response.status_code == 200, response.text
    status = response.json()
    assert status['user_id'] == str(configured.member)
    assert status['email'] == MEMBER_EMAIL
    assert status['fingerprint'] == fingerprint(GATEWAY_KEY)
    assert status['credential_version'] == 1
    assert status['allowed_models'] == ['alias-a']
    assert status['enabled'] is True
    assert status['last_validated_at'] is not None
    assert GATEWAY_KEY not in response.text
    assert gateway_keys_seen == [GATEWAY_KEY]
    [row] = _credentials(session_maker, configured.id)
    assert row.updated_by == f'user:{configured.admin} via session'


async def test_a_key_the_gateway_refuses_changes_nothing(
    configured, admin, session_maker
):
    await _set_key(configured, admin)
    response = await _set_key(configured, admin, key='sk-wrong-key')
    assert response.status_code == 422
    assert response.json()['detail'] == (
        'the gateway check failed: the gateway refused the key (HTTP 401)'
    )
    [row] = _credentials(session_maker, configured.id)
    assert (row.fingerprint, row.credential_version) == (fingerprint(GATEWAY_KEY), 1)


async def test_a_key_needs_a_gateway_first(org, admin, session_maker):
    response = await _set_key(org, admin)
    assert response.status_code == 422
    assert response.json()['detail'].startswith('no gateway config found')
    assert _credentials(session_maker, org.id) == []


@pytest.mark.parametrize(
    ('key', 'models', 'detail'),
    [
        ('  ', ['alias-a'], 'the key is empty'),
        (GATEWAY_KEY, ['alias-z'], 'models has aliases not in the org catalog'),
        (GATEWAY_KEY, [], 'models is empty'),
        ('sk-line\nbreak', ['alias-a'], 'cannot be sent in an HTTP header'),
        ('sk-zero\u200bwidth', ['alias-a'], 'cannot be sent in an HTTP header'),
        ('sk-accent-\u00e9', ['alias-a'], 'cannot be sent in an HTTP header'),
    ],
    ids=[
        'empty-key',
        'unknown-alias',
        'no-models',
        'line-break',
        'zero-width-space',
        'accented-letter',
    ],
)
async def test_an_invalid_key_request_is_refused_before_the_gateway_is_called(
    configured, admin, session_maker, gateway_keys_seen, key, models, detail
):
    response = await _set_key(configured, admin, key=key, models=models)
    assert response.status_code == 422
    assert detail in response.json()['detail']
    assert gateway_keys_seen == []
    assert _credentials(session_maker, configured.id) == []


@pytest.mark.parametrize('member_status', ['invited', 'inactive'])
async def test_a_key_for_a_member_who_is_not_active_never_reaches_the_gateway(
    configured, admin, session_maker, gateway_keys_seen, member_status
):
    with session_maker() as s:
        s.execute(
            update(OrgMember)
            .where(OrgMember.user_id == configured.member)
            .values(status=member_status)
        )
        s.commit()
    response = await _set_key(configured, admin)
    assert response.status_code == 422
    assert response.json()['detail'] == (
        f'user {configured.member} is not an active member of org {configured.id}'
    )
    assert gateway_keys_seen == []
    assert _credentials(session_maker, configured.id) == []


async def test_a_key_is_saved_unvalidated_when_models_needs_no_key(
    org, admin, open_models_gateway, gateway_keys_seen
):
    saved = await _call(
        org,
        'PUT',
        auth=admin,
        json={'config': _config(open_models_gateway), 'enabled': True},
    )
    assert saved.status_code == 200, saved.text
    response = await _set_key(org, admin, key='total-garbage')
    assert response.status_code == 200, response.text
    assert response.json()['last_validated_at'] is None
    assert gateway_keys_seen == ['total-garbage']


async def test_a_key_for_a_non_member_is_refused_before_it_reaches_the_gateway(
    configured, admin, create_user, session_maker, gateway_keys_seen
):
    outsider = create_user()
    response = await _set_key(
        configured, admin, key='sk-gateway-would-refuse', user=outsider.id
    )
    assert response.status_code == 422
    assert response.json()['detail'] == (
        f'user {outsider.id} is not a member of org {configured.id}'
    )
    assert gateway_keys_seen == []
    assert _credentials(session_maker, configured.id) == []


@pytest.mark.parametrize(
    'body',
    [{'key': GATEWAY_KEY}, {'key': GATEWAY_KEY, 'models': 'alias-a', 'extra': 1}],
    ids=['missing-models', 'bad-types'],
)
async def test_a_malformed_key_request_never_echoes_the_key(configured, admin, body):
    response = await _call(
        configured, 'PUT', f'/credentials/{configured.member}', auth=admin, json=body
    )
    assert response.status_code == 422
    assert GATEWAY_KEY not in response.text


# 2.5: masked status per member


async def test_the_list_shows_masked_status_per_member(configured, admin):
    assert (await _call(configured, 'GET', '/credentials', auth=admin)).json() == []
    saved = (await _set_key(configured, admin)).json()

    response = await _call(configured, 'GET', '/credentials', auth=admin)

    assert response.status_code == 200
    assert response.json() == [saved]
    assert GATEWAY_KEY not in response.text


async def test_a_key_saved_without_a_check_has_no_last_validated_at(configured, admin):
    await _set_key(configured, admin)
    await admin_service.set_member_key(
        configured.id,
        configured.member,
        'sk-rotated-by-the-cli',
        ['alias-a'],
        actor='operator-cli:ops',
        check_with_gateway=False,
    )
    [status] = (await _call(configured, 'GET', '/credentials', auth=admin)).json()
    assert status['credential_version'] == 2
    assert status['last_validated_at'] is None


# 2.6: disable, enable and remove a member's key


def _events(session_maker, action):
    with session_maker() as s:
        return (
            s.execute(
                select(AuditEvent)
                .where(AuditEvent.action == action)
                .order_by(AuditEvent.id)
            )
            .scalars()
            .all()
        )


async def _denied(org, user_id, policy_version) -> str:
    try:
        await CustomerGatewayStore.resolve(org.id, user_id, policy_version)
    except CustomerGatewayDenied as exc:
        return exc.reason
    return 'allowed'


async def test_disabling_a_key_revokes_its_tokens_and_enabling_lets_new_ones_in(
    configured, admin, session_maker
):
    org = configured
    await _set_key(org, admin)
    [row] = _credentials(session_maker, org.id)
    issued = row.policy_version
    assert await _denied(org, org.member, issued) == 'allowed'

    off = await _call(
        org, 'PATCH', f'/credentials/{org.member}', auth=admin, json={'enabled': False}
    )

    assert off.status_code == 200, off.text
    assert off.json()['enabled'] is False
    assert await _denied(org, org.member, issued) == 'credential_disabled'

    on = await _call(
        org, 'PATCH', f'/credentials/{org.member}', auth=admin, json={'enabled': True}
    )

    assert on.status_code == 200, on.text
    assert on.json()['enabled'] is True
    # A token issued before the disable stays dead; a new one works.
    assert await _denied(org, org.member, issued) == 'token_revoked'
    [row] = _credentials(session_maker, org.id)
    assert await _denied(org, org.member, row.policy_version) == 'allowed'
    assert row.updated_by == f'user:{org.admin} via session'
    disabled, enabled = _events(session_maker, 'org.llm_gateway.member_key.updated')
    assert disabled.target_id == str(org.member)
    assert disabled.target_name == MEMBER_EMAIL
    assert disabled.changes == [{'field': 'enabled', 'old': True, 'new': False}]
    assert enabled.changes == [{'field': 'enabled', 'old': False, 'new': True}]


async def test_removing_a_key_cuts_the_member_off_and_is_audited(
    configured, admin, session_maker
):
    org = configured
    await _set_key(org, admin)
    [row] = _credentials(session_maker, org.id)

    response = await _call(org, 'DELETE', f'/credentials/{org.member}', auth=admin)

    assert response.status_code == 204, response.text
    assert _credentials(session_maker, org.id) == []
    assert await _denied(org, org.member, row.policy_version) == 'no_credential'
    assert (await _call(org, 'GET', '/credentials', auth=admin)).json() == []
    [event] = _events(session_maker, 'org.llm_gateway.member_key.removed')
    assert (event.target_id, event.target_name) == (str(org.member), MEMBER_EMAIL)
    assert {'field': 'fingerprint'} in event.changes
    assert GATEWAY_KEY not in str(event.changes)


@pytest.mark.parametrize(
    ('method', 'body'), [('PATCH', {'enabled': False}), ('DELETE', None)]
)
async def test_changing_a_key_the_member_does_not_hold_is_404(
    configured, admin, session_maker, method, body
):
    response = await _call(
        configured, method, f'/credentials/{configured.member}', auth=admin, json=body
    )
    assert response.status_code == 404, response.text
    assert 'has no key in org' in response.json()['detail']
    assert _events(session_maker, 'org.llm_gateway.member_key.updated') == []
    assert _events(session_maker, 'org.llm_gateway.member_key.removed') == []


async def test_patch_takes_only_enabled(configured, admin, session_maker):
    await _set_key(configured, admin)
    response = await _call(
        configured,
        'PATCH',
        f'/credentials/{configured.member}',
        auth=admin,
        json={'enabled': False, 'key': 'sk-sneaky-123'},
    )
    assert response.status_code == 422
    assert 'sk-sneaky-123' not in response.text
    [row] = _credentials(session_maker, configured.id)
    assert row.enabled is True


# 2.7: bulk import


async def _import(org, auth, rows):
    return await _call(
        org, 'POST', '/credentials/import', auth=auth, json={'rows': rows}
    )


async def test_an_import_saves_good_rows_and_lists_the_failures_by_row(
    configured, admin, create_user, session_maker, gateway_keys_seen
):
    org = configured
    outsider = create_user().id
    rows = [
        # Emails match whatever their case.
        {'email': MEMBER_EMAIL.upper(), 'key': GATEWAY_KEY, 'models': ['alias-a']},
        {'user_id': str(org.owner), 'key': 'sk-wrong-key', 'models': ['alias-a']},
        {'email': 'nobody@customer.example', 'key': GATEWAY_KEY, 'models': ['alias-a']},
        {'user_id': str(outsider), 'key': GATEWAY_KEY, 'models': ['alias-a']},
        {'user_id': str(org.admin), 'key': GATEWAY_KEY, 'models': ['alias-typo']},
        {'key': GATEWAY_KEY, 'models': ['alias-a']},
    ]

    response = await _import(org, admin, rows)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body['saved'], body['failed']) == (1, 5)
    results = body['results']
    assert [r['row'] for r in results] == list(range(6))
    assert [r['saved'] for r in results] == [True] + [False] * 5
    saved = results[0]
    assert (saved['user_id'], saved['email']) == (str(org.member), MEMBER_EMAIL)
    assert saved['detail'] is None
    assert saved['status']['fingerprint'] == fingerprint(GATEWAY_KEY)
    assert saved['status']['last_validated_at'] is not None
    details = [r['detail'] for r in results[1:]]
    assert details[0] == (
        'the gateway check failed: the gateway refused the key (HTTP 401)'
    )
    assert details[1] == (
        f'no member of org {org.id} has the email nobody@customer.example'
    )
    assert details[2] == f'user {outsider} is not a member of org {org.id}'
    assert 'not in the org catalog' in details[3]
    assert details[4] == 'give exactly one of user_id and email'
    assert all(r['status'] is None for r in results[1:])
    assert GATEWAY_KEY not in response.text and 'sk-wrong-key' not in response.text
    [row] = _credentials(session_maker, org.id)
    assert row.user_id == org.member
    # Only keys for rows naming a member who may hold one reached the gateway.
    assert sorted(gateway_keys_seen) == sorted([GATEWAY_KEY, 'sk-wrong-key'])
    [event] = _events(session_maker, 'org.llm_gateway.member_key.set')
    assert event.target_id == str(org.member)
    assert event.event_metadata['validated'] is True
    assert event.event_metadata['import'] is True


async def test_an_import_rotates_existing_keys(configured, admin, session_maker):
    org = configured
    await _set_key(org, admin)
    response = await _import(
        org,
        admin,
        [{'user_id': str(org.member), 'key': GATEWAY_KEY, 'models': ['alias-b']}],
    )
    assert response.json()['saved'] == 1, response.text
    [row] = _credentials(session_maker, org.id)
    assert (row.credential_version, row.allowed_models) == (2, ['alias-b'])
    _, rotated = _events(session_maker, 'org.llm_gateway.member_key.set')
    assert {'field': 'credential_version', 'old': 1, 'new': 2} in rotated.changes


async def test_a_member_named_twice_in_an_import_is_refused_in_every_row(
    configured, admin, session_maker, gateway_keys_seen
):
    org = configured
    rows = [
        {'email': MEMBER_EMAIL, 'key': GATEWAY_KEY, 'models': ['alias-a']},
        {'user_id': str(org.member), 'key': GATEWAY_KEY, 'models': ['alias-b']},
    ]
    body = (await _import(org, admin, rows)).json()
    assert body['saved'] == 0
    for result in body['results']:
        assert result['detail'] == (
            f'user {org.member} is in rows [0, 1]; give one key per member'
        )
    assert _credentials(session_maker, org.id) == []
    assert gateway_keys_seen == []


async def test_an_email_shared_by_two_members_needs_a_user_id(
    configured, admin, session_maker
):
    org = configured
    with session_maker() as s:
        s.execute(update(User).where(User.id == org.owner).values(email=MEMBER_EMAIL))
        s.commit()
    body = (
        await _import(
            org,
            admin,
            [{'email': MEMBER_EMAIL, 'key': GATEWAY_KEY, 'models': ['alias-a']}],
        )
    ).json()
    assert body['results'][0]['detail'] == (
        f'2 members of org {org.id} have the email {MEMBER_EMAIL}; '
        'name this member by user_id'
    )
    assert _credentials(session_maker, org.id) == []


@pytest.mark.parametrize(
    'rows',
    [[], [{'email': MEMBER_EMAIL, 'key': GATEWAY_KEY, 'models': ['alias-a']}] * 501],
    ids=['empty', 'too-many'],
)
async def test_an_empty_or_oversized_import_is_refused_whole(
    configured, admin, session_maker, rows
):
    response = await _import(configured, admin, rows)
    assert response.status_code == 422
    assert GATEWAY_KEY not in response.text
    assert _credentials(session_maker, configured.id) == []


async def test_an_import_into_an_org_without_a_gateway_is_refused(org, admin):
    response = await _import(
        org,
        admin,
        [{'user_id': str(org.member), 'key': GATEWAY_KEY, 'models': ['alias-a']}],
    )
    assert response.status_code == 422
    assert response.json()['detail'].startswith('no gateway config found')


# Who may call it


ROUTES = [
    ('GET', '', None),
    ('PUT', '', {'config': GATEWAY_CONFIG, 'enabled': True}),
    ('POST', '/probe', {'config': GATEWAY_CONFIG}),
    ('GET', '/credentials', None),
    ('PUT', '/credentials/{member}', {'key': GATEWAY_KEY, 'models': ['alias-a']}),
    ('PATCH', '/credentials/{member}', {'enabled': False}),
    ('DELETE', '/credentials/{member}', None),
    (
        'POST',
        '/credentials/import',
        {'rows': [{'email': MEMBER_EMAIL, 'key': GATEWAY_KEY, 'models': ['alias-a']}]},
    ),
]


@pytest.mark.parametrize(('method', 'path', 'body'), ROUTES)
@pytest.mark.parametrize(
    'caller',
    ['member', 'outsider', 'admin full-access key', 'admin read_only key'],
)
async def test_every_route_refuses_callers_that_may_not_administer(
    configured, create_user, session_maker, method, path, body, caller
):
    org = configured
    auth, headers = None, {}
    if caller == 'member':
        auth = signed_in(org.member)
    elif caller == 'outsider':
        auth = signed_in(create_user().id)
    else:
        level = None if caller == 'admin full-access key' else 'read_only'
        headers = {'Authorization': f'Bearer {await api_key(org, org.admin, level)}'}
    before = _stored(session_maker, org.id).updated_at

    response = await _call(
        org,
        method,
        path.format(member=org.member),
        auth=auth,
        headers=headers,
        json=body,
    )

    assert response.status_code == 403, response.text
    assert _stored(session_maker, org.id).updated_at == before
    assert _credentials(session_maker, org.id) == []


@pytest.mark.parametrize(('method', 'path', 'body'), ROUTES)
@pytest.mark.parametrize('role', ['owner', 'admin'])
async def test_with_the_flag_off_every_route_is_404_even_for_a_signed_in_admin(
    configured, session_maker, monkeypatch, method, path, body, role
):
    """On SaaS every user is the admin of a personal org."""
    org = configured
    before = _stored(session_maker, org.id).updated_at
    monkeypatch.delenv('CUSTOMER_GATEWAY_ENABLED')

    response = await _call(
        org,
        method,
        path.format(member=org.member),
        auth=signed_in(getattr(org, role)),
        json=body,
    )

    assert response.status_code == 404, response.text
    assert _stored(session_maker, org.id).updated_at == before
    assert _credentials(session_maker, org.id) == []


@pytest.mark.parametrize(('method', 'path', 'body'), ROUTES)
@pytest.mark.parametrize('header', ['Authorization', 'X-Session-API-Key'])
async def test_every_route_refuses_a_sandbox_agent_token_at_org_admin_level(
    configured, session_maker, method, path, body, header
):
    """The OPENHANDS_API_KEY of an admin's sandbox started at the org_admin level."""
    org = configured
    before = _stored(session_maker, org.id).updated_at
    with running_sandbox(org, 'org_admin') as token:
        value = f'Bearer {token}' if header == 'Authorization' else token
        response = await _call(
            org,
            method,
            path.format(member=org.member),
            headers={header: value},
            json=body,
        )
    assert response.status_code == 403, response.text
    assert 'sandbox credentials are refused' in response.json()['detail']
    assert _stored(session_maker, org.id).updated_at == before
    assert _credentials(session_maker, org.id) == []


async def test_an_admins_org_admin_key_reaches_every_route(configured):
    """Each route is listed for the org_admin level, so the key gets past the
    access-level check to the handler. PUT and probe of the config are left out:
    they would call the made-up host in GATEWAY_CONFIG."""
    org = configured
    key = await api_key(org, org.admin, 'org_admin')
    expected = {'GET': 200, 'PUT': 200, 'POST': 200, 'PATCH': 200, 'DELETE': 204}
    # Set the key before PATCH, and DELETE it last.
    order = [0, 3, 4, 7, 5, 6]
    for method, path, body in (ROUTES[i] for i in order):
        response = await _call(
            org,
            method,
            path.format(member=org.member),
            headers={'Authorization': f'Bearer {key}'},
            json=body,
        )
        assert response.status_code == expected[method], (method, path, response.text)


async def test_an_admins_org_admin_key_administers(configured):
    key = await api_key(configured, configured.admin, 'org_admin')
    response = await _set_key(configured, None)
    assert response.status_code == 401  # no credential at all
    response = await _call(
        configured,
        'PUT',
        f'/credentials/{configured.member}',
        headers={'Authorization': f'Bearer {key}'},
        json={'key': GATEWAY_KEY, 'models': ['alias-a']},
    )
    assert response.status_code == 200, response.text
