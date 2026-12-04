"""CLI `set-key` goes through the admin service: --models is checked against the org's
stored catalog, and the key against the gateway, before anything is written."""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest

from server.customer_gateway import admin, cli
from storage.customer_gateway_store import OrgGateway

ORG = uuid4()
USER = uuid4()
PROFILE = {
    'base_url': 'https://relay.example.com',
    'models': {'alias-a': 'upstream-a', 'alias-b': 'upstream-b'},
}
GW = OrgGateway(ORG, 'gw-1', PROFILE)


def _gateway(status_code=200):
    """The customer's gateway: lists both upstream models for any key."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == '/models'
        return httpx.Response(
            status_code, json={'data': [{'id': 'upstream-a'}, {'id': 'upstream-b'}]}
        )

    return httpx.MockTransport(handler)


def _stdin(monkeypatch, key='secret-key\n'):
    class FakeStdin:
        def readline(self):
            return key

    monkeypatch.setattr(cli.sys, 'stdin', FakeStdin())


async def _run(
    monkeypatch,
    models_arg,
    *,
    key='secret-key\n',
    get_org_gateway=None,
    gateway_status=200,
    set_member_credential=None,
):
    _stdin(monkeypatch, key)
    set_member_credential = set_member_credential or AsyncMock(return_value=1)
    store = admin.CustomerGatewayStore
    with (
        patch.object(
            store, 'get_org_gateway', get_org_gateway or AsyncMock(return_value=GW)
        ),
        patch.object(store, 'get_enabled_org_gateway', AsyncMock(return_value=None)),
        patch.object(store, 'set_member_credential', set_member_credential),
    ):
        rc = await cli.main(
            [
                'set-key',
                '--org',
                str(ORG),
                '--user',
                str(USER),
                '--models',
                models_arg,
            ],
            transport=_gateway(gateway_status),
        )
    return rc, set_member_credential


async def test_set_key_strips_and_accepts_known_aliases(monkeypatch):
    rc, set_member_credential = await _run(monkeypatch, 'alias-a, alias-b')
    assert rc == 0
    set_member_credential.assert_awaited_once_with(
        ORG, USER, 'secret-key', ['alias-a', 'alias-b'], cli._actor()
    )


async def test_set_key_rejects_empty_entry(monkeypatch):
    with pytest.raises(SystemExit):
        await _run(monkeypatch, 'alias-a, ,alias-b')


async def test_set_key_rejects_blank_models(monkeypatch):
    with pytest.raises(SystemExit):
        await _run(monkeypatch, '')


async def test_set_key_rejects_unknown_alias(monkeypatch):
    with pytest.raises(SystemExit, match='alias-typo'):
        await _run(monkeypatch, 'alias-a,alias-typo')


async def test_set_key_rejects_when_no_org_config(monkeypatch):
    with pytest.raises(SystemExit, match='no gateway config'):
        await _run(
            monkeypatch,
            'alias-a',
            get_org_gateway=AsyncMock(return_value=None),
        )


async def test_set_key_refused_by_gateway_is_not_saved(monkeypatch):
    set_member_credential = AsyncMock()
    with pytest.raises(SystemExit, match='gateway check failed: key refused'):
        await _run(
            monkeypatch,
            'alias-a',
            gateway_status=401,
            set_member_credential=set_member_credential,
        )
    set_member_credential.assert_not_awaited()
