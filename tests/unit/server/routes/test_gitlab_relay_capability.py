"""Whether the caller may choose brokered GitLab now (OHE-4328)."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from openhands.app_server.integrations.service_types import ProviderType
from server.gitlab_relay.launch import GitLabBrokerError
from server.routes import gitlab_relay_capability as capability

ORG = uuid.uuid4()
USER = str(uuid.uuid4())


def _context(user_id=USER, connected=True, host=('https', 'gitlab.example.com')):
    handler = Mock()
    handler.provider_tokens = {ProviderType.GITLAB: object()} if connected else {}
    handler.auth_provider_ids = {ProviderType.GITLAB: 9}
    handler.get_git_host = Mock(return_value=host)
    return SimpleNamespace(
        get_user_id=AsyncMock(return_value=user_id),
        get_provider_handler=AsyncMock(return_value=handler),
    )


@pytest.fixture
def seams(monkeypatch):
    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    monkeypatch.delenv('GITLAB_RELAY_ENFORCED_ORG_IDS', raising=False)
    seams = SimpleNamespace(
        org=AsyncMock(return_value=ORG),
        gate=AsyncMock(return_value=True),
        launchable=AsyncMock(return_value='https://relay.internal'),
    )
    monkeypatch.setattr(capability, 'get_credential_org_id', seams.org)
    monkeypatch.setattr(capability, 'gitlab_relay_allowed_for_org', seams.gate)
    monkeypatch.setattr(
        capability, 'require_brokered_launch_available', seams.launchable
    )
    with patch(
        'server.services.secret_lookup_service.is_active_org_member',
        new=AsyncMock(return_value=True),
    ) as member:
        seams.member = member
        yield seams


async def _availability(context=None):
    return await capability.get_gitlab_relay_availability(context or _context())


async def test_a_targeted_org_with_linked_gitlab_is_offered_brokered_gitlab(seams):
    context = _context()

    result = await _availability(context)

    assert result.model_dump() == {
        'available': True,
        'broker_required': False,
        'git_provider_id': 9,
    }
    seams.org.assert_awaited_once_with(context)
    seams.member.assert_awaited_once_with(USER, ORG)
    seams.gate.assert_awaited_once_with(ORG)
    context.get_provider_handler.assert_awaited_once_with(None)


async def test_an_org_that_is_not_targeted_is_not_offered(seams):
    seams.gate.return_value = False
    context = _context()

    result = await _availability(context)

    assert result.available is False
    assert result.git_provider_id is None
    seams.launchable.assert_not_awaited()
    context.get_provider_handler.assert_not_awaited()


async def test_nothing_is_offered_when_the_runtime_cannot_run_brokered_sandboxes(
    seams,
):
    seams.launchable.side_effect = GitLabBrokerError(503, 'x', 'unavailable')
    context = _context()

    result = await _availability(context)

    assert result.available is False
    context.get_provider_handler.assert_not_awaited()


@pytest.mark.parametrize(
    'context',
    [_context(connected=False), _context(host=('http', 'gitlab.example.com'))],
)
async def test_nothing_is_offered_without_linked_https_gitlab(seams, context):
    result = await _availability(context)

    assert result.available is False
    assert result.git_provider_id is None


async def test_a_non_member_is_refused(seams):
    seams.member.return_value = False

    with pytest.raises(HTTPException) as err:
        await _availability()

    assert err.value.status_code == 403
    seams.gate.assert_not_awaited()


async def test_no_current_org_offers_nothing(seams):
    seams.org.return_value = None

    result = await _availability()

    assert result.available is False
    seams.member.assert_not_awaited()
    seams.gate.assert_not_awaited()


async def test_a_broker_only_org_is_reported(seams, monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(ORG))
    seams.gate.return_value = False

    result = await _availability()

    assert result.available is False
    assert result.broker_required is True


async def test_an_anonymous_caller_is_refused(seams):
    with pytest.raises(HTTPException) as err:
        await _availability(_context(user_id=None))

    assert err.value.status_code == 401
