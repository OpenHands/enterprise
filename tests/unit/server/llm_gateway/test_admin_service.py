"""The gateway admin service on PostgreSQL: what it refuses before writing, the
store's refusals as its own, and that every write records who made it."""

import pytest
from sqlalchemy import select, update

from server.llm_gateway import admin_service
from server.llm_gateway.admin_service import (
    GatewayAdminError,
    GatewayMemberKeyNotFound,
    ImportRow,
)
from storage.customer_gateway import CustomerGatewayMemberCredential
from storage.customer_gateway_store import fingerprint
from storage.gateway_config import StoredGatewayConfig
from storage.user import ACCOUNT_TYPE_SERVICE, User
from tests.unit.server.llm_gateway.conftest import GATEWAY_CONFIG

ACTOR = 'user:someone via session'
KEY = 'sk-member-0123456789'


def _config_row(session_maker, org_id):
    with session_maker() as s:
        return s.execute(
            select(StoredGatewayConfig).where(StoredGatewayConfig.org_id == org_id)
        ).scalar_one_or_none()


def _credential_row(session_maker, org_id, user_id):
    table = CustomerGatewayMemberCredential
    with session_maker() as s:
        return s.execute(
            select(table).where(table.org_id == org_id, table.user_id == user_id)
        ).scalar_one_or_none()


@pytest.fixture
async def configured(gateway_org):
    await admin_service.set_org_gateway(
        gateway_org.id,
        GATEWAY_CONFIG,
        enabled=True,
        actor='setup',
        check_with_gateway=False,
        remove_member_keys=False,
    )
    return gateway_org


async def test_saves_a_valid_config_with_its_actor(gateway_org, session_maker):
    saved = await admin_service.set_org_gateway(
        gateway_org.id,
        GATEWAY_CONFIG,
        enabled=True,
        actor=ACTOR,
        check_with_gateway=False,
        remove_member_keys=False,
    )
    row = _config_row(session_maker, gateway_org.id)
    assert saved.gateway_id.startswith('gw-')
    assert (row.gateway_id, row.enabled, row.updated_by) == (
        saved.gateway_id,
        True,
        ACTOR,
    )


async def test_a_later_save_keeps_the_gateway_id(configured, session_maker):
    first = _config_row(session_maker, configured.id).gateway_id
    kept = await admin_service.set_org_gateway(
        configured.id,
        GATEWAY_CONFIG,
        enabled=False,
        actor=ACTOR,
        check_with_gateway=False,
        remove_member_keys=False,
    )
    assert kept.gateway_id == first
    assert first == _config_row(session_maker, configured.id).gateway_id


@pytest.mark.parametrize(
    'config',
    [
        ['not', 'an', 'object'],
        {'models': {'alias-a': 'upstream-a'}},
        {**GATEWAY_CONFIG, 'base_url': 'ftp://gw.customer.example/v1'},
    ],
    ids=['not-an-object', 'no-base-url', 'bad-scheme'],
)
async def test_refuses_an_invalid_config_without_saving(
    gateway_org, session_maker, config
):
    with pytest.raises(GatewayAdminError, match='^invalid gateway configuration: '):
        await admin_service.set_org_gateway(
            gateway_org.id,
            config,
            enabled=True,
            actor=ACTOR,
            check_with_gateway=False,
            remove_member_keys=False,
        )
    assert _config_row(session_maker, gateway_org.id) is None


async def test_sets_a_key_with_stripped_aliases_and_its_actor(
    configured, session_maker
):
    version = await admin_service.set_member_key(
        configured.id,
        configured.member,
        KEY,
        [' alias-a', 'alias-b '],
        actor=ACTOR,
        check_with_gateway=False,
    )
    row = _credential_row(session_maker, configured.id, configured.member)
    assert version == 1
    assert row.allowed_models == ['alias-a', 'alias-b']
    assert row.updated_by == ACTOR


@pytest.mark.parametrize(
    'models, key, problem',
    [
        ([], KEY, 'give at least one catalog alias'),
        (['alias-a', ' '], KEY, 'empty entry'),
        (['alias-a'], '  ', 'the key is empty'),
        (['alias-a', 'alias-typo'], KEY, r"\['alias-typo'\]; known aliases"),
    ],
    ids=['no-models', 'blank-model', 'blank-key', 'unknown-alias'],
)
async def test_refuses_a_key_without_saving(
    configured, session_maker, models, key, problem
):
    with pytest.raises(GatewayAdminError, match=problem):
        await admin_service.set_member_key(
            configured.id,
            configured.member,
            key,
            models,
            actor=ACTOR,
            check_with_gateway=False,
        )
    assert _credential_row(session_maker, configured.id, configured.member) is None


async def test_saves_the_key_without_surrounding_whitespace(configured, session_maker):
    await admin_service.set_member_key(
        configured.id,
        configured.member,
        f' {KEY}\n',
        ['alias-a'],
        actor=ACTOR,
        check_with_gateway=False,
    )
    row = _credential_row(session_maker, configured.id, configured.member)
    assert row.fingerprint == fingerprint(KEY)


def _set_user(session_maker, user_id, **values) -> None:
    with session_maker() as s:
        s.execute(update(User).where(User.id == user_id).values(**values))
        s.commit()


@pytest.mark.parametrize(
    'user, change, problem',
    [
        ('outsider', {}, 'is not a member of org'),
        ('member', {'account_type': ACCOUNT_TYPE_SERVICE}, 'is a service account'),
        ('member', {'is_disabled': True}, 'is disabled or pending deletion'),
    ],
    ids=['not-a-member', 'service-account', 'disabled-user'],
)
async def test_refuses_a_key_the_store_refuses_without_saving(
    configured, session_maker, create_user, user, change, problem
):
    user_id = create_user().id if user == 'outsider' else getattr(configured, user)
    if change:
        _set_user(session_maker, user_id, **change)
    with pytest.raises(GatewayAdminError, match=f'^user {user_id} {problem}'):
        await admin_service.set_member_key(
            configured.id,
            user_id,
            KEY,
            ['alias-a'],
            actor=ACTOR,
            check_with_gateway=False,
        )
    assert _credential_row(session_maker, configured.id, user_id) is None


async def test_refuses_to_disable_a_member_without_a_key(configured, session_maker):
    with pytest.raises(GatewayAdminError, match='has no key in org .*; set one first'):
        await admin_service.set_member_enabled(
            configured.id, configured.member, False, actor=ACTOR
        )
    assert _credential_row(session_maker, configured.id, configured.member) is None


async def test_refuses_a_key_when_the_org_has_no_gateway(gateway_org, session_maker):
    with pytest.raises(GatewayAdminError, match='no gateway config found'):
        await admin_service.set_member_key(
            gateway_org.id,
            gateway_org.member,
            KEY,
            ['alias-a'],
            actor=ACTOR,
            check_with_gateway=False,
        )
    assert _credential_row(session_maker, gateway_org.id, gateway_org.member) is None


async def test_disabling_bumps_the_policy_version_and_records_its_actor(
    configured, session_maker
):
    await admin_service.set_member_key(
        configured.id,
        configured.member,
        KEY,
        ['alias-a'],
        actor='setup',
        check_with_gateway=False,
    )
    before = _credential_row(session_maker, configured.id, configured.member)
    version = await admin_service.set_member_enabled(
        configured.id, configured.member, False, actor=ACTOR
    )
    row = _credential_row(session_maker, configured.id, configured.member)
    assert version == row.policy_version == before.policy_version + 1
    assert (row.enabled, row.updated_by) == (False, ACTOR)


async def test_enabling_keeps_the_policy_version_so_running_sandboxes_keep_access(
    configured, session_maker
):
    await admin_service.set_member_key(
        configured.id,
        configured.member,
        KEY,
        ['alias-a'],
        actor='setup',
        check_with_gateway=False,
    )
    disabled = await admin_service.set_member_enabled(
        configured.id, configured.member, False, actor=ACTOR
    )
    enabled = await admin_service.set_member_enabled(
        configured.id, configured.member, True, actor=ACTOR
    )
    again = await admin_service.set_member_enabled(
        configured.id, configured.member, True, actor=ACTOR
    )
    assert disabled == enabled == again
    row = _credential_row(session_maker, configured.id, configured.member)
    assert (row.enabled, row.policy_version) == (True, disabled)


async def test_removing_a_key_deletes_it_and_a_missing_key_is_not_found(
    configured, session_maker
):
    await admin_service.set_member_key(
        configured.id,
        configured.member,
        KEY,
        ['alias-a'],
        actor='setup',
        check_with_gateway=False,
    )
    await admin_service.remove_member_key(configured.id, configured.member, actor=ACTOR)
    assert _credential_row(session_maker, configured.id, configured.member) is None
    with pytest.raises(GatewayMemberKeyNotFound, match='has no key in org'):
        await admin_service.remove_member_key(
            configured.id, configured.member, actor=ACTOR
        )


@pytest.mark.parametrize(
    'rows, problem',
    [
        ([], 'rows is empty'),
        (
            [ImportRow(key=KEY, models=['alias-a'], email='x@example.com')]
            * (admin_service.MAX_IMPORT_ROWS + 1),
            'at most 500 rows',
        ),
    ],
    ids=['empty', 'too-many'],
)
async def test_an_import_is_refused_whole_when_it_is_empty_or_too_big(
    configured, rows, problem
):
    with pytest.raises(GatewayAdminError, match=problem):
        await admin_service.import_member_keys(configured.id, rows, actor=ACTOR)


async def test_an_import_needs_a_gateway(gateway_org):
    row = ImportRow(key=KEY, models=['alias-a'], user_id=gateway_org.member)
    with pytest.raises(GatewayAdminError, match='no gateway config found'):
        await admin_service.import_member_keys(gateway_org.id, [row], actor=ACTOR)


async def test_status_never_carries_the_key(configured):
    await admin_service.set_member_key(
        configured.id,
        configured.member,
        KEY,
        ['alias-a'],
        actor=ACTOR,
        check_with_gateway=False,
    )
    [status] = await admin_service.member_status(configured.id)
    assert status['user_id'] == configured.member
    assert KEY not in repr(status)
    assert 'ciphertext' not in status
