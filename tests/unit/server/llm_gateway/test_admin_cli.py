"""The operator CLI is a client of the admin service: same commands and output,
nothing on stderr, and the service's refusals, the store's included, as its exit
message."""

import io
import json

import pytest
from sqlalchemy import select

from server.customer_gateway import cli
from storage.customer_gateway import CustomerGatewayMemberCredential
from storage.gateway_config import StoredGatewayConfig
from tests.unit.server.llm_gateway.conftest import GATEWAY_CONFIG


@pytest.fixture
def run(monkeypatch, capsys):
    monkeypatch.setenv('CUSTOMER_GATEWAY_OPERATOR', 'ops-alice')

    async def _run(*argv: str, stdin: str = '') -> dict | list:
        monkeypatch.setattr(cli.sys, 'stdin', io.StringIO(stdin))
        assert await cli.main(list(argv)) == 0
        out, err = capsys.readouterr()
        assert err.strip() == cli.NOTICE
        return json.loads(out)

    return _run


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / 'gateway.json'
    path.write_text(json.dumps(GATEWAY_CONFIG))
    return str(path)


def _credential(session_maker, org_id, user_id):
    table = CustomerGatewayMemberCredential
    with session_maker() as s:
        return s.execute(
            select(table).where(table.org_id == org_id, table.user_id == user_id)
        ).scalar_one_or_none()


async def test_commands_write_through_the_service_as_the_operator(
    run, gateway_org, config_file, session_maker
):
    org, member = str(gateway_org.id), str(gateway_org.member)

    saved = await run('set-org', '--org', org, '--profile-file', config_file)
    assert saved['gateway_id'].startswith('gw-')
    assert saved == {
        'org': org,
        'gateway_id': saved['gateway_id'],
        'enabled': True,
        'member_keys_removed': 0,
    }
    assert await run(
        'set-key',
        '--org',
        org,
        '--user',
        member,
        '--models',
        'alias-a, alias-b',
        stdin='sk-member-0123456789\n',
    ) == {'user': member, 'credential_version': 1}
    assert await run('disable', '--org', org, '--user', member) == {
        'user': member,
        'policy_version': 2,
    }
    # Enabling does not revoke tokens again: the disable already did.
    assert await run('enable', '--org', org, '--user', member) == {
        'user': member,
        'policy_version': 2,
    }
    [status] = await run('status', '--org', org)

    assert (status['user_id'], status['enabled']) == (member, True)
    row = _credential(session_maker, gateway_org.id, gateway_org.member)
    assert row.allowed_models == ['alias-a', 'alias-b']
    assert row.updated_by == 'operator-cli:ops-alice'
    with session_maker() as s:
        config = s.execute(select(StoredGatewayConfig)).scalar_one()
    assert config.updated_by == 'operator-cli:ops-alice'

    assert await run('remove', '--org', org, '--user', member) == {
        'user': member,
        'removed': True,
    }
    assert await run('status', '--org', org) == []
    assert _credential(session_maker, gateway_org.id, gateway_org.member) is None


async def test_disable_flag_saves_the_gateway_off(run, gateway_org, config_file):
    org = str(gateway_org.id)
    saved = await run(
        'set-org', '--org', org, '--profile-file', config_file, '--disable'
    )
    assert (saved['org'], saved['enabled']) == (org, False)


async def test_set_org_keeps_an_existing_gateway_id(
    run, gateway_org, config_file, session_maker
):
    org = str(gateway_org.id)
    first = await run('set-org', '--org', org, '--profile-file', config_file)
    again = await run('set-org', '--org', org, '--profile-file', config_file)
    assert again['gateway_id'] == first['gateway_id']
    with session_maker() as s:
        stored = s.execute(select(StoredGatewayConfig)).scalar_one()
    assert stored.gateway_id == first['gateway_id']


async def test_set_org_still_accepts_a_gateway_id_and_ignores_it(
    gateway_org, config_file, session_maker, capsys
):
    """The published docs, rollback steps included, still pass --gateway-id."""
    argv = ['set-org', '--org', str(gateway_org.id), '--profile-file', config_file]
    assert await cli.main([*argv, '--gateway-id', 'cli-typed-id']) == 0
    out, err = capsys.readouterr()
    assert cli.GATEWAY_ID_IGNORED in err
    saved = json.loads(out)
    assert saved['gateway_id'].startswith('gw-')
    with session_maker() as s:
        stored = s.execute(select(StoredGatewayConfig)).scalar_one()
    assert stored.gateway_id == saved['gateway_id']


async def test_set_org_needs_a_flag_to_move_keys_to_another_host(
    run, gateway_org, config_file, tmp_path, session_maker, capsys
):
    org, member = str(gateway_org.id), str(gateway_org.member)
    await run('set-org', '--org', org, '--profile-file', config_file)
    await run(
        'set-key',
        '--org',
        org,
        '--user',
        member,
        '--models',
        'alias-a',
        stdin='sk-member-0123456789\n',
    )
    moved = tmp_path / 'moved.json'
    moved.write_text(
        json.dumps({**GATEWAY_CONFIG, 'base_url': 'https://other.example/v1'})
    )

    with pytest.raises(SystemExit, match='removes the 1 member keys'):
        await cli.main(['set-org', '--org', org, '--profile-file', str(moved)])
    assert _credential(session_maker, gateway_org.id, gateway_org.member)
    capsys.readouterr()  # the refused run's notice

    await run(
        'set-org', '--org', org, '--profile-file', str(moved), '--remove-member-keys'
    )
    row = _credential(session_maker, gateway_org.id, gateway_org.member)
    assert (row.ciphertext, row.fingerprint) == (None, None)


async def test_refused_key_exits_with_the_reason_and_saves_nothing(
    run, gateway_org, config_file, session_maker, monkeypatch
):
    org, member = str(gateway_org.id), str(gateway_org.member)
    await run('set-org', '--org', org, '--profile-file', config_file)
    monkeypatch.setattr(cli.sys, 'stdin', io.StringIO('sk-member-0123456789\n'))
    with pytest.raises(SystemExit, match='alias-typo'):
        await cli.main(
            [
                'set-key',
                '--org',
                org,
                '--user',
                member,
                '--models',
                'alias-a,alias-typo',
            ]
        )
    assert _credential(session_maker, gateway_org.id, gateway_org.member) is None


@pytest.mark.parametrize(
    'command, problem',
    [
        (['set-key', '--models', 'alias-a'], 'is not a member of org'),
        (['disable'], 'has no key in org'),
        (['remove'], 'has no key in org'),
    ],
    ids=['set-key-for-an-outsider', 'disable-without-a-key', 'remove-without-a-key'],
)
async def test_a_refusal_by_the_store_exits_with_the_reason(
    run, gateway_org, config_file, create_user, monkeypatch, command, problem
):
    org = str(gateway_org.id)
    await run('set-org', '--org', org, '--profile-file', config_file)
    user = str(create_user().id if command[0] == 'set-key' else gateway_org.member)
    monkeypatch.setattr(cli.sys, 'stdin', io.StringIO('sk-member-0123456789\n'))
    with pytest.raises(SystemExit, match=f'^user {user} {problem}'):
        await cli.main([command[0], '--org', org, '--user', user, *command[1:]])


async def test_invalid_config_exits_with_the_reason_and_saves_nothing(
    gateway_org, tmp_path, session_maker
):
    path = tmp_path / 'gateway.json'
    path.write_text(json.dumps({'models': {}}))
    with pytest.raises(SystemExit, match='^invalid gateway configuration: '):
        await cli.main(
            [
                'set-org',
                '--org',
                str(gateway_org.id),
                '--profile-file',
                str(path),
            ]
        )
    with session_maker() as s:
        assert s.execute(select(StoredGatewayConfig)).first() is None
